import base64

from pydantic_ai import (
    AgentRunResultEvent,
    BinaryContent,
    FunctionToolResultEvent,
    RunUsage,
    UsageLimits,
)
from pydantic_ai.messages import ToolReturnPart

from ..config import settings
from ..history_format import history_stamp, strip_leading_stamp
from ..logger import logger
from ..runtime_config import runtime_config
from .core import AgentDeps, agent, build_runtime_model
from .tool_trace import RESULT_ROWS, extract_tool_trace, has_trace, replay_tool_messages


async def get_ai_response(
    user_message: str,
    message_history=None,
    agent_deps: AgentDeps = None,
    image_data: str | None = None,
    image_mimetype: str | None = None,
    images: list[tuple[str, str]] | None = None,
):
    """
    Run the agent for a user message (with optional history) and yield its reply

    Args:
        user_message: The user's message
        message_history: Optional list of previous messages
        agent_deps: Optional dependencies for agent tools (enables semantic search)
        image_data: Optional base64-encoded image data for vision
        image_mimetype: Optional image MIME type (e.g., 'image/jpeg')
        images: Optional (base64, mimetype) pairs, after image_data (an album or
            a merged burst sends several)

    Yields:
        str: The final reply text, once the run (including every tool call) finishes

    The run's tool calls land on ``agent_deps.tool_trace`` (``tool_trace.py``)
    for the caller to save with the reply, unless ``history_tool_results`` is off.
    """
    # Guard: a caller that did not boot through main.py/run_stream_worker (a
    # script, a direct import) still gets the plugin's tools and hook helpers.
    # Idempotent and a no-op after the first load.
    from ..plugins import load_plugin

    load_plugin()

    all_images = []
    if image_data is not None and image_mimetype is not None:
        all_images.append((image_data, image_mimetype))
    all_images.extend(images or [])
    has_image = bool(all_images)

    logger.info("=" * 80)
    logger.info("🤖 AGENT STARTING")
    logger.info(f"   User message: {len(user_message or '')} chars")
    logger.info(f"   History messages: {len(message_history) if message_history else 0}")
    logger.info(f"   Images: {len(all_images)}")
    logger.info(f"   Has dependencies: {agent_deps is not None}")
    if agent_deps:
        logger.info(f"   - Embedding service: {agent_deps.embedding_service is not None}")
    logger.info("=" * 80)

    # Construct the prompt - either text only or text + image(s)
    if has_image:
        prompt = [user_message]
        for data, mimetype in all_images:
            image_bytes = base64.b64decode(data)
            prompt.append(BinaryContent(data=image_bytes, media_type=mimetype))
            logger.info(f"   Image size: {len(image_bytes)} bytes, type: {mimetype}")
    else:
        prompt = user_message

    # Track full response for logging
    full_response = ""
    usage: RunUsage | None = None

    # NOT agent.run_stream: it treats the first text as the final output and skips any
    # tool call made after it in the same response. DeepSeek often writes a preamble
    # ("Let me check...") and then calls a tool, so the user got only the
    # preamble. run_stream_events runs every tool call; only the final output is sent.
    # Model requests are still streamed, so GuardedModel's first-chunk timeout holds.
    async with agent.run_stream_events(
        prompt,
        message_history=message_history,
        deps=agent_deps,
        model=build_runtime_model(),  # honor /admin model overrides per-run
        # A model stuck calling tools stops here (UsageLimitExceeded) instead of
        # at Pydantic AI's default of 50 requests.
        usage_limits=UsageLimits(request_limit=settings.agent_request_limit),
    ) as events:
        async for event in events:
            # Capture the real tool output here, before tool_trace applies its
            # privacy filtering (write results become CALL_MADE). A plugin checks
            # the reply against this list, since models invent tool results.
            if (
                agent_deps is not None
                and isinstance(event, FunctionToolResultEvent)
                and isinstance(event.part, ToolReturnPart)
            ):
                agent_deps.tool_returns.append(
                    (event.part.tool_name, event.part.model_response_str())
                )
            if isinstance(event, AgentRunResultEvent):
                # History lines start with a stamp; a model that copies one must
                # not show it. Here, not in the sanitiser: the web surface (/v1)
                # skips that, and this covers every caller.
                full_response = strip_leading_stamp(event.result.output)
                usage = event.result.usage
                if agent_deps is not None:
                    agent_deps.tool_trace = _tool_trace(event.result)
                yield full_response

    if isinstance(usage, RunUsage):
        try:
            log_usage(usage)
        except Exception:  # accounting must never cost the user their reply
            logger.warning("Could not log agent usage", exc_info=True)

    logger.info("=" * 80)
    logger.info("✅ AGENT COMPLETED")
    logger.info(f"   Final response length: {len(full_response)} characters")
    logger.info(f"   Full response:\n{full_response}")
    logger.info("=" * 80)


def _tool_trace(result) -> list[dict] | None:
    """The run's tool trace to store, or None (switched off, or unreadable)."""
    try:
        if not runtime_config.get("history_tool_results"):
            return None
        return extract_tool_trace(result.new_messages())
    except Exception:  # the trace is a hint for later turns, never worth the reply
        logger.warning("Could not extract the tool trace", exc_info=True)
        return None


def cached_input_tokens(usage: RunUsage) -> int:
    """Input tokens the provider served from its prompt cache in this run.

    Checked against pydantic-ai 1.61, per provider, summed over the run's
    requests by ``RunUsage.incr``:
      - DeepSeek (``models/openai.py`` ``_map_usage``): ``prompt_cache_hit_tokens``
        always lands in ``details``; ``cache_read_tokens`` only gets the same
        count when the reply also has ``prompt_tokens_details.cached_tokens``.
      - Gemini (``models/google.py`` ``_metadata_as_usage``): ``details``
        ``cached_content_tokens``, which genai-prices also maps to
        ``cache_read_tokens``.
    The two ``details`` fields never describe the same request, so their sum
    counts a run that fell back from DeepSeek to Gemini midway; each overlaps
    ``cache_read_tokens``, so that one is only a floor (other providers). A
    None value (a provider sending null) counts as 0.
    """
    details = usage.details or {}
    per_provider = (details.get("prompt_cache_hit_tokens") or 0) + (
        details.get("cached_content_tokens") or 0
    )
    return max(usage.cache_read_tokens or 0, per_provider)


def log_usage(usage: RunUsage) -> None:
    """One line per run with token counts only (never content), for cache tuning.

    Logfire, when on, records the same per model request as
    ``gen_ai.usage.*`` span attributes; this line also works without it.
    """
    cached = cached_input_tokens(usage)
    share = cached / usage.input_tokens if usage.input_tokens else 0.0
    logger.info(
        f"📊 Agent usage: requests={usage.requests} input_tokens={usage.input_tokens} "
        f"cached_input_tokens={cached} ({share:.0%}) output_tokens={usage.output_tokens}"
    )


def format_message_history(db_messages):
    """Stored messages as the Pydantic AI history of the next run.

    Every message starts with when it was sent (``history_stamp``, the bot's
    zone), so the model can tell an old figure from a current one. An assistant
    row with a stored ``tool_calls`` trace replays it first, as real tool call
    and return messages (``tool_trace.replay_tool_messages``), unless
    ``history_tool_results`` is off. Both depend only on the row, so the
    history is byte-stable across runs (the provider's prefix cache).

    Args:
        db_messages: ConversationMessage rows, oldest first

    Returns:
        List of messages in Pydantic AI format
    """
    from pydantic_ai import (
        ModelRequest,
        ModelResponse,
        TextPart,
        UserPromptPart,
    )

    replay_tools = bool(runtime_config.get("history_tool_results"))
    # Only the newest RESULT_ROWS tool-backed replies replay their results
    # (a 30-message group window can hold 14 bot replies); older ones keep the
    # calls. A row changes once, when it ages out.
    traced = [
        id(m) for m in db_messages if m.role != "user" and has_trace(getattr(m, "tool_calls", None))
    ]
    with_results = set(traced[-RESULT_ROWS:])
    formatted = []
    for msg in db_messages:
        stamp = history_stamp(getattr(msg, "timestamp", None))
        content = f"{stamp} {msg.content}" if stamp else msg.content
        if msg.role == "user":
            formatted.append(ModelRequest(parts=[UserPromptPart(content=content)]))
            continue
        if replay_tools:
            formatted.extend(
                replay_tool_messages(
                    getattr(msg, "id", None),
                    getattr(msg, "tool_calls", None),
                    keep_results=id(msg) in with_results,
                )
            )
        formatted.append(ModelResponse(parts=[TextPart(content=content)]))

    return formatted
