"""Opt-in Sentry reporting for the AI API and the stream worker.

Enabled only when ``SENTRY_DSN_PYTHON`` is set. Chat text and credentials must
never leave the host, so request bodies are never sent, local variables are not
captured, and the auth headers are filtered out of every error event
(``_scrub_event``); spans are covered by the ``data_collection`` settings.
"""

from __future__ import annotations

from typing import Any

import sentry_sdk

from .config import settings
from .logger import logger

#: Header names whose values are replaced before an event leaves the process.
_SENSITIVE_HEADERS = frozenset(
    ("authorization", "x-api-key", "cookie", "set-cookie", "x-telegram-bot-api-secret-token")
)


def _scrub_event(event: dict[str, Any], _hint: dict[str, Any]) -> dict[str, Any]:
    """Drop the request body and mask auth headers (error events)."""
    request = event.get("request")
    if not isinstance(request, dict):
        return event
    request.pop("data", None)
    headers = request.get("headers")
    if isinstance(headers, dict):
        for name in list(headers):
            if name.lower() in _SENSITIVE_HEADERS:
                headers[name] = "[Filtered]"
    return event


def init_sentry(service: str) -> None:
    """Initialise Sentry for ``service`` (``api`` or ``worker``); no-op without a DSN."""
    if not settings.sentry_dsn_python:
        return
    sentry_sdk.init(
        dsn=settings.sentry_dsn_python,
        environment=settings.sentry_environment,
        release=f"ai-api@{service}",
        traces_sample_rate=settings.sentry_traces_sample_rate,
        # Privacy: never ship request bodies, stack-frame local variables, user
        # info or LLM prompts/replies. sentry-sdk 3 replaced
        # `include_local_variables` with `data_collection` and defaults every
        # one of these to on.
        max_request_body_size="never",
        data_collection={
            "user_info": False,
            "stack_frame_variables": False,
            "http_bodies": [],
            "gen_ai": {"inputs": False, "outputs": False},
            # Spans can't be scrubbed by a hook in sentry-sdk 3 (it dropped
            # `before_send_transaction`), so keep cookies and query strings off
            # at the source.
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "off"},
            # The default header denylist misses `cookie`, and spans skip
            # `_scrub_event`, so add the names it masks to the denylist.
            "http_headers": {
                "request": {
                    "mode": "denylist",
                    "terms": [
                        "cookie",
                        "x-api-key",
                        "authorization",
                        "x-telegram-bot-api-secret-token",
                    ],
                }
            },
        },
        before_send=_scrub_event,
    )
    logger.info(f"Sentry enabled for {service}")


def capture_exception(exc: BaseException) -> None:
    """Report a worker task crash; a no-op when Sentry was not initialised."""
    if settings.sentry_dsn_python:
        sentry_sdk.capture_exception(exc)
