"""Write a prompt send's text with the chat agent, unattended.

The same isolation as a scheduled task's agent run (``streams/scheduled_runner.py``),
through the same flag: ``AgentDeps(scheduled_run=True)`` keeps only the
read-only ``SCHEDULED_RUN_TOOLS`` (``agent/core.py``), and the run has no
history, no core memory (a placeholder ``user_id``) and a synthetic JID, so a
preview or a run never creates a ``users`` row nor sends anything itself. The
operator's prompt is wrapped in ``FIXED_RULES`` (code, not editable), and
``[SILENT]`` as the whole answer means "send nothing". An over-long text gets
one rewrite.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

import httpx

from ..config import settings
from ..database import SessionLocal
from ..formatting import markdown_to_whatsapp
from ..locale import t
from ..logger import logger
from ..streams.scheduled_runner import SILENT_TOKEN, join_bursts

MAX_PROMPT_CHARS = 2000
MAX_TEXT_CHARS = 3000
#: Bound on one generation (both attempts): no user waits, but a run holds a slot.
RUN_TIMEOUT_SECONDS = 180.0
# The WHOLE stripped output, optionally bracketed or bolded: "silent" inside a
# sentence is ordinary text, not the sentinel.
_SENTINEL_RE = re.compile(r"[\[*_\s]*SILENT[\]*_\s.]*", re.IGNORECASE)
_NO_USER_ID = "00000000-0000-0000-0000-000000000000"

FIXED_RULES = t("sched_agent.rules", silent=SILENT_TOKEN)

_AUDIENCE_RULES = {
    "group": t("sched_agent.audience_group"),
    "private": t("sched_agent.audience_private"),
}


@dataclass
class GeneratedText:
    text: str | None = None
    error: str | None = None
    prompt: str = ""


def is_no_send(text: str) -> bool:
    return bool(_SENTINEL_RE.fullmatch((text or "").strip()))


def build_prompt(*, content: str, chat_type: str, region: str | None = None) -> str:
    """FIXED_RULES + the audience rule + the operator's prompt.

    ``{region}`` and the region provider's placeholder become ``region`` when a
    region is known; without a provider (or region) they are left as written.
    """
    body = content.strip()[:MAX_PROMPT_CHARS]
    if region is not None:
        from ..plugins import region_provider

        provider = region_provider()
        body = body.replace("{region}", region)
        alias = getattr(provider, "placeholder", None) if provider is not None else None
        if alias:
            body = body.replace(alias, region)
    return "\n\n".join(
        [FIXED_RULES, _AUDIENCE_RULES.get(chat_type, _AUDIENCE_RULES["group"]), body]
    )


def problems(text: str, *, deps=None) -> list[str]:
    from ..plugins import TextCheck, run_generated_text_checks, scheduled_send_text_checks
    from .guardrails import find_disallowed_content

    if len(text) > MAX_TEXT_CHARS:
        found = [f"too long ({len(text)} characters, at most {MAX_TEXT_CHARS})"]
    else:
        found = []
    # Core check, always on: a link, e-mail or phone/document number copied from
    # fetched web content is rejected and rewritten, like an over-long text.
    # Plugin checks are additional, never a replacement for this one.
    found.extend(find_disallowed_content(text))
    for check in scheduled_send_text_checks():
        found.extend(check(text))
    # Same contract as a reply's checks, plus this run's real tool returns, so a
    # plugin can reject a figure, date or fact that no tool produced. A problem
    # drives the rewrite loop below; there is no reply post-processor on this
    # path to fix the text after the fact.
    found.extend(
        run_generated_text_checks(
            TextCheck(
                text=text,
                surface="scheduled_send",
                tool_returns=list(deps.tool_returns) if deps is not None else [],
                deps=deps,
            )
        )
    )
    return found


async def _answer(prompt: str, deps) -> str:
    from ..agent import get_ai_response

    reply = ""
    async for token in get_ai_response(prompt, None, agent_deps=deps):
        reply += token
    return join_bursts(markdown_to_whatsapp(reply)).strip()


async def generate_text(
    *,
    content: str,
    chat_type: str,
    http_client: httpx.AsyncClient,
    run_id: str | None = None,
    region: str | None = None,
) -> GeneratedText:
    """One unattended agent run. Never raises: a failure is ``GeneratedText.error``."""
    # Lazy: the tool modules must be imported for their @agent.tool decorators.
    from ..agent import tools as _tools  # noqa: F401
    from ..agent.core import AgentDeps
    from ..embeddings import create_embedding_service
    from ..plugins import run_deps_extenders

    prompt = build_prompt(content=content, chat_type=chat_type, region=region)
    result = GeneratedText(prompt=prompt)
    db = SessionLocal()  # its own Session: runs execute concurrently
    try:
        deps = AgentDeps(
            db=db,
            user_id=_NO_USER_ID,
            whatsapp_jid=f"scheduled-send:{chat_type}",
            recent_message_ids=[],
            embedding_service=create_embedding_service(settings.gemini_api_key),
            http_client=http_client,
            is_group_admin=None,  # no sender: group-changing tools fail closed
            scheduled_run=True,
            scheduled_send_run=True,
        )
        job_ext: dict[str, str] = {}
        if run_id is not None:
            job_ext["scheduled_send_run_id"] = str(run_id)
        if region is not None:
            job_ext["region"] = region
        await run_deps_extenders(job_ext, deps)

        async def attempts() -> None:
            attempt_prompt = prompt
            for attempt in (1, 2):
                text = await _answer(attempt_prompt, deps)
                if not text:
                    result.error = "empty_output"
                    return
                if is_no_send(text):
                    result.error = "no_send"
                    return
                found = problems(text, deps=deps)
                if not found:
                    result.text = text
                    return
                logger.warning("Scheduled send text rejected (attempt %d): %s", attempt, found)
                attempt_prompt = prompt + t("sched_agent.rewrite", found="; ".join(found))
            result.error = "guardrails"

        await asyncio.wait_for(attempts(), timeout=RUN_TIMEOUT_SECONDS)
        return result
    except TimeoutError:
        result.text, result.error = None, "timeout"
        logger.warning("Scheduled send agent run timed out after %.0fs", RUN_TIMEOUT_SECONDS)
        return result
    except Exception as exc:
        result.text, result.error = None, f"agent_error:{type(exc).__name__}"[:64]
        logger.error("Scheduled send agent run failed", exc_info=True)
        return result
    finally:
        db.close()
