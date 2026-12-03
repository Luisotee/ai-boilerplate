"""The tool calls behind a reply, stored with it and replayed in later history.

Without them the model saw only its own earlier text ("3 results this week")
and could neither tell a stale figure from a fresh one nor show where it came
from, so it re-quoted old numbers or denied having had any. The trace
goes in ``conversation_messages.tool_calls`` and comes back as real
``ToolCallPart`` / ``ToolReturnPart`` messages, so a model imitating it makes
real calls instead of writing "consultei" notes.

Privacy: every call keeps its name. Its result is kept only for
``RESULT_TOOLS`` (non-personal data and arithmetic) and its arguments only for
those and ``READ_TOOLS`` (lookups). A read's result (transcripts, documents, the
web, other people's names) becomes ``RESULT_NOT_KEPT``. A write or send keeps
neither (no memory text, message, phone or bug description) and becomes
``CALL_MADE``, which tells the model not to repeat it: "call it again" there
would send a group message twice. It doesn't say the call worked (it may have
refused or failed): the reply text says that.

Reads can't push writes out: a reply keeps its last ``MAX_CALLS`` reads and
results and, apart, its last ``MAX_WRITES`` writes. A write whose small result
is worth keeping (``WRITE_RESULT_TOOLS``, empty by default, cut at
``MAX_WRITE_RESULT_CHARS``) is never replaced by ``RESULT_OMITTED``, whose "call
it again" would repeat the write.

Cost: a reply's other kept results share ``ROW_RESULT_CHARS`` (newest call
first), and only the newest ``RESULT_ROWS`` tool-backed replies of a history
replay them (``format_message_history``); older ones show ``RESULT_OMITTED``.
"""

import json
import logging
import re
from typing import Any

from pydantic_ai import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    ToolCallPart,
    ToolReturnPart,
)

logger = logging.getLogger(__name__)

# Tools whose result is kept: non-personal data and arithmetic. Keep it short:
# every kept result is replayed to the model. Widen per tool, deliberately (a
# fork adds its own price or catalogue tools here).
RESULT_TOOLS = frozenset({"calculate", "convert_units", "get_weather"})
# Read-only lookups: safe to call again, and their arguments (a query, a group
# name) come from this chat. Anything not listed counts as a write or send.
READ_TOOLS = frozenset(
    {
        "search_knowledge_base",
        "search_conversation_history",
        "get_chat_history",
        "get_group_context",
        "web_search",
        "fetch_website",
        "wikipedia_lookup",
    }
)
# The writes among RESULT_TOOLS whose (small) result is never omitted. None today:
# a fork with a write tool returning a short confirmation lists it here.
WRITE_RESULT_TOOLS: frozenset[str] = frozenset()
RESULT_NOT_KEPT = "(result not kept in the history; call the tool again if you need it)"
CALL_MADE = (
    "(called in this reply; the result was not kept in the history, see the reply. "
    "Do not repeat it without a new request.)"
)
RESULT_OMITTED = "(result omitted: old reply; call the tool again if you need it)"
#: Reads and results kept per reply (the last ones); writes are counted apart.
MAX_CALLS = 6
#: Writes kept per reply (the last ones), so a send's marker isn't pushed out by reads.
MAX_WRITES = 6
#: A kept write result (a short confirmation): never omitted, so cut short.
MAX_WRITE_RESULT_CHARS = 500
MAX_ARG_CHARS = 300
MAX_RESULT_CHARS = 1500
#: Kept results per reply, filled from its last call backward.
ROW_RESULT_CHARS = 3000
#: Tool-backed replies, newest first, whose results a history replays.
RESULT_ROWS = 3
TRUNCATED = "…[truncated]"


_DROP = object()


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _short_arg(value: Any) -> Any:
    """The value, a long string cut with "…", or ``_DROP`` for a long list/object.

    Dropped, not cut: a JSON string in place of a list has the wrong type, and
    a shorter list would read as a narrower query than the one behind the
    result. No RESULT/READ tool takes a list or object argument today.
    """
    if isinstance(value, str):
        return value if len(value) <= MAX_ARG_CHARS else value[:MAX_ARG_CHARS] + "…"
    if value is None or isinstance(value, bool | int | float) or _size(value) <= MAX_ARG_CHARS:
        return value
    return _DROP


def _args_dict(part: ToolCallPart) -> dict:
    if part.tool_name not in RESULT_TOOLS | READ_TOOLS:
        return {}  # a write's arguments: memory text, a message, a phone
    try:
        args = part.args_as_dict()
    except Exception:  # malformed JSON from the model
        return {}
    short = {k: v for k, v in ((k, _short_arg(v)) for k, v in args.items()) if v is not _DROP}
    # Round-trip so the stored value is plain JSON whatever the model sent.
    return json.loads(json.dumps(short, ensure_ascii=False, default=str))


def _is_write(tool: str) -> bool:
    return tool in WRITE_RESULT_TOOLS or tool not in RESULT_TOOLS | READ_TOOLS


def _short_fields_first(text: str) -> str:
    """A long JSON object with its smallest values first, compact.

    The cut then falls in the bulky list rather than on the totals: a plain cut
    of a payload with a long list first would lose the totals that follow it.
    """
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, dict):
        return text

    def size(item):
        return len(json.dumps(item[1], ensure_ascii=False, default=str))

    ordered = dict(sorted(data.items(), key=size))
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"), default=str)


def _result_text(part: ToolReturnPart) -> str:
    if part.tool_name not in RESULT_TOOLS:
        return RESULT_NOT_KEPT if part.tool_name in READ_TOOLS else CALL_MADE
    text = part.model_response_str()
    if part.tool_name in WRITE_RESULT_TOOLS and len(text) > MAX_WRITE_RESULT_CHARS:
        return text[: MAX_WRITE_RESULT_CHARS - len(TRUNCATED)] + TRUNCATED
    if len(text) > MAX_RESULT_CHARS:
        text = _short_fields_first(text)
    if len(text) > MAX_RESULT_CHARS:
        text = text[: MAX_RESULT_CHARS - len(TRUNCATED)] + TRUNCATED
    return text


def extract_tool_trace(messages: list[ModelMessage]) -> list[dict] | None:
    """The run's answered tool calls, in order, as stored JSON (None if none).

    ``messages`` is the run's ``new_messages()``. A call is kept only when a
    ``ToolReturnPart`` answers it: a retry (``RetryPromptPart``) is the model
    fixing its own arguments, not data. The last ``MAX_CALLS`` reads and
    results, and the last ``MAX_WRITES`` writes.
    """
    calls: list[ToolCallPart] = []
    returns: dict[str, ToolReturnPart] = {}
    for message in messages:
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                calls.append(part)
            elif isinstance(part, ToolReturnPart):
                returns[part.tool_call_id] = part
    answered = [call for call in calls if call.tool_call_id in returns]
    writes = [call for call in answered if _is_write(call.tool_name)]
    others = [call for call in answered if not _is_write(call.tool_name)]
    keep = {id(call) for call in others[-MAX_CALLS:] + writes[-MAX_WRITES:]}
    trace = [
        {
            "tool": call.tool_name,
            "args": _args_dict(call),
            "result": _result_text(returns[call.tool_call_id]),
        }
        for call in answered
        if id(call) in keep
    ]
    budget = ROW_RESULT_CHARS
    for entry in reversed(trace):
        if entry["tool"] not in RESULT_TOOLS or entry["tool"] in WRITE_RESULT_TOOLS:
            continue
        if len(entry["result"]) > budget:
            entry["result"] = RESULT_OMITTED
        else:
            budget -= len(entry["result"])
    return trace or None


def _valid_trace(value: Any) -> list[dict] | None:
    if not isinstance(value, list) or not value:
        return None
    for entry in value:
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("tool"), str)
            and entry["tool"]
            and isinstance(entry.get("args", {}), dict)
            and isinstance(entry.get("result"), str)
        ):
            return None
    return value


def history_call_id(row_id: Any, n: int) -> str:
    """Deterministic id for a replayed call: same bytes every run, unique per row.

    The ``h`` prefix marks a call as history (the eval harness filters on it).
    """
    return f"h{str(row_id).replace('-', '')[:8]}_{n}"


_HISTORY_CALL_ID = re.compile(r"h[0-9a-f]{8}_\d+")


def is_history_call_id(tool_call_id: str | None) -> bool:
    return bool(tool_call_id) and _HISTORY_CALL_ID.fullmatch(tool_call_id) is not None


def has_trace(value: Any) -> bool:
    return _valid_trace(value) is not None


def replay_tool_messages(
    row_id: Any, value: Any, *, keep_results: bool = True
) -> list[ModelMessage]:
    """The stored trace as a call message and a return message (``[]`` if unusable).

    A value that isn't a well-formed trace (an old row, a hand-edited one) is
    ignored, so the row replays as text only. ``keep_results=False`` (an older
    reply) shows ``RESULT_OMITTED`` in place of each kept result, except a
    write's (``WRITE_RESULT_TOOLS``).
    """
    trace = _valid_trace(value)
    if trace is None:
        if value is not None:
            logger.warning("Ignoring malformed tool_calls on message %s", row_id)
        return []
    ids = [history_call_id(row_id, n) for n in range(len(trace))]
    return [
        ModelResponse(
            parts=[
                ToolCallPart(tool_name=e["tool"], args=e.get("args") or {}, tool_call_id=i)
                for e, i in zip(trace, ids, strict=True)
            ]
        ),
        ModelRequest(
            parts=[
                ToolReturnPart(
                    tool_name=e["tool"],
                    content=e["result"]
                    if keep_results
                    or e["tool"] not in RESULT_TOOLS
                    or e["tool"] in WRITE_RESULT_TOOLS
                    else RESULT_OMITTED,
                    tool_call_id=i,
                )
                for e, i in zip(trace, ids, strict=True)
            ]
        ),
    ]
