"""When a past message was sent, as the model reads it.

Every place that shows the model an earlier message (the injected history,
`get_chat_history`, `get_group_context`, `search_conversation_history`, group
topic search) uses `history_stamp`, so they all agree on one format and one
zone: the bot's time zone (`bot_timezone`), the same one the "Current date"
instructions hook (`agent/core.py`) uses. A stamp depends only on the stored
row and the zone setting, so a history renders the same bytes on every run and
the provider's prefix cache keeps serving it.
"""

import re
from datetime import UTC, datetime

# A stamp the model copied to the start of its reply: "[2026-11-23 16:21]".
_LEADING_STAMP = re.compile(r"^\s*(?:\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]\s*)+")


def history_stamp(ts: datetime | None) -> str:
    """``[YYYY-MM-DD HH:MM]`` in the bot's zone, or ``""`` without a timestamp.

    ``conversation_messages.timestamp`` is naive UTC (``datetime.utcnow``); an
    aware value is converted as is.
    """
    if ts is None:
        return ""
    # Late import: services.scheduled_tasks pulls in far more than this module needs.
    from .services.scheduled_tasks import bot_timezone

    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return f"[{ts.astimezone(bot_timezone()):%Y-%m-%d %H:%M}]"


def strip_leading_stamp(text: str) -> str:
    """Drop history stamps the model copied to the start of its reply.

    A reply that is nothing but a stamp is kept as is: an empty reply would be
    worse than a stray date.
    """
    if not isinstance(text, str):
        return text
    stripped = _LEADING_STAMP.sub("", text, count=1)
    return stripped if stripped.strip() else text
