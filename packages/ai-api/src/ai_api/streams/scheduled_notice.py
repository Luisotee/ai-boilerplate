"""Telling a task's creator that its agent keeps giving up (``[FAILED]``).

A scheduled agent task whose runs end ``failed/agent_failed`` sends nothing, so
nobody would learn why. The runner counts them in a row
(``consecutive_agent_failures``) and asks for at most two private messages per
streak (``scheduled_runner.apply_outcome`` decides when):

- ``NOTICE_FIRST``: the first failure of a streak of a recurring task, with the
  agent's reason and how to fix it. Skipped when the task is flapping: it failed
  this way in the last ``FIRST_NOTICE_QUIET_DAYS`` days and a ``sent``/``silent``
  run came after (``recent_agent_failure``), so a task that alternates between
  failing and working doesn't warn on every failure. A one-shot with a retry
  armed is told only if it gives up.
- ``NOTICE_DISABLED``: the task was just disabled (``scheduled_task_max_agent_failures``
  in a row, or a one-shot that ended disabled after an ``agent_failed`` attempt,
  whatever the last attempt's own reason).

``build_notice`` runs in the runner's DB step, after the commit, and returns
what to send, or None when nobody can be told (logged, never raised).
``dispatch`` hands it to the worker's event loop from the DB thread (``bind_loop``
is called by the sender at start), where ``send_notice`` runs as a background
task: the agent phase runs inside the chat consumer and so never sends or waits
on pacing itself. A failed send is logged and not retried.

Who is told: the private chat that scheduled the task into a group
(``created_from_user_id``), the chat itself for a task of a private chat, or,
for a task created inside a group, the member who asked (``created_by_jid``, a
phone or LID JID; their chat row is found like any inbound message's, by
``database.find_user``), and only while a live lookup still shows them in the
group. The same reachability rules as a scheduled send apply: the whitelist
(``whitelist.chat_in_scope``), the Cloud 23 h window, and no ``web:``/``cli:``
chats.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

import httpx

from ..config import get_whatsapp_api_key, get_whatsapp_client_url, settings
from ..database import (
    ConversationMessage,
    ScheduledTask,
    SessionLocal,
    TaskRun,
    User,
    find_user,
    is_group_jid,
    log_baileys_sends,
)
from ..locale import t
from ..logger import logger
from ..plugins import region_provider
from ..runtime_config import runtime_config
from ..services.broadcast import in_cloud_window
from ..services.scheduled_tasks import short_id
from ..services.shared_groups import requester_group_status
from ..services.task_creator import CHECK_TIMEOUT_SECONDS
from ..surfaces import delivers_through_chat_client
from ..whatsapp import create_whatsapp_client
from ..whitelist import chat_in_scope, parse_whitelist
from .broadcast_consumer import _deliver

#: ``task_runs.error_code`` / ``disabled_reason`` this module reads and writes.
AGENT_FAILED = "agent_failed"
DISABLED_REASON = "agent_failures"

NOTICE_FIRST = "first"
NOTICE_DISABLED = "disabled"
#: A first notice is skipped when the task already failed this way this recently.
FIRST_NOTICE_QUIET_DAYS = 7
REASON_MAX_CHARS = 200

_FAILED_TOKEN = re.compile(r"\[FAILED\]", re.IGNORECASE)
#: Tokens that can be left in a reason (the model's prose may repeat them).
_ANY_TOKEN = re.compile(r"\[(?:FAILED|SILENT)\]", re.IGNORECASE)
#: Links and @mentions never go into a notice: the reason is the model's text.
_LINKS_AND_MENTIONS = re.compile(r"(?:https?://|www\.)\S+|@\w+", re.IGNORECASE)


@dataclass(frozen=True)
class Notice:
    """One message to the creator: where it goes and what it says."""

    text: str
    client_id: str | None
    address: str
    #: The recipient's private chat row, to save the notice in its history.
    history_user_id: uuid.UUID | None
    #: A task created inside a group tells a member by DM: before sending, check
    #: that they are still in that group (``member_of``, asked of ``group_client_id``).
    member_of: str | None = None
    member: User | None = None
    group_client_id: str | None = None


def reason_after_token(reply: str) -> str:
    """The agent's reason from its ``[FAILED]`` reply, split once at the first token.

    The text after it; when that is empty (``"não consegui os preços. [FAILED]"``),
    the text before it.
    """
    before, *after = _FAILED_TOKEN.split(reply, maxsplit=1)
    return (after[0].strip() if after else "") or before.strip()


def clean_reason(raw: str | None) -> str:
    """A reason as one short line: leftover tokens, links and @mentions removed.

    It doesn't split again: the runner already took the reason out of the reply.
    """
    text = _LINKS_AND_MENTIONS.sub(" ", _ANY_TOKEN.sub(" ", raw or ""))
    text = " ".join(text.split()).lstrip(":-–— ").strip()
    return text[:REASON_MAX_CHARS].rstrip()


def recent_agent_failure(db, task: ScheduledTask, run: TaskRun, now: datetime) -> bool:
    """Whether this failure is the task flapping: it failed this way in the last
    ``FIRST_NOTICE_QUIET_DAYS`` days and a ``sent``/``silent`` run came after.

    A streak that an ``update_task`` or an admin re-enable reset has no working
    run after its last failure, so the first failure after the fix is told again.
    """
    since = now - timedelta(days=FIRST_NOTICE_QUIET_DAYS)
    last = (
        db.query(TaskRun.finished_at)
        .filter(
            TaskRun.task_id == task.id,
            TaskRun.id != run.id,
            TaskRun.status == "failed",
            TaskRun.error_code == AGENT_FAILED,
            TaskRun.finished_at >= since,
        )
        .order_by(TaskRun.finished_at.desc())
        .first()
    )
    if last is None:
        return False
    return (
        db.query(TaskRun.id)
        .filter(
            TaskRun.task_id == task.id,
            TaskRun.status.in_(("sent", "silent")),
            TaskRun.finished_at > last[0],
        )
        .first()
        is not None
    )


def _recipient(db, task: ScheduledTask) -> tuple[str, str | None, User | None] | None:
    """(address, client_id, the recipient's chat row) of who to tell, or None."""
    if task.created_from_user_id is not None:
        row = db.get(User, task.created_from_user_id)
        if row is None:
            logger.info("Task %s: no notice, its creator's chat is gone", task.id)
            return None
        return row.whatsapp_jid, row.last_client_id or row.whatsapp_client_id or task.client_id, row
    if not is_group_jid(task.address):
        return task.address, task.client_id, db.get(User, task.user_id)
    if not task.created_by_jid:
        logger.info("Task %s: no notice, its creator in the group is unknown", task.id)
        return None
    row = find_user(db, task.created_by_jid)
    client = (row.last_client_id or row.whatsapp_client_id) if row is not None else None
    address = row.whatsapp_jid if row is not None else task.created_by_jid
    return address, client or task.client_id, row


def _reachable(
    address: str, client_id: str | None, row: User | None, task: ScheduledTask, now: datetime
) -> bool:
    """The rules a scheduled send follows: surface, whitelist and the Cloud window."""
    if not delivers_through_chat_client(client_id, address) or is_group_jid(address):
        logger.info("Task %s: no notice, %s is not a WhatsApp private chat", task.id, address[:8])
        return False
    raw = runtime_config.get("whitelist_phones") or ""
    wl = parse_whitelist(raw) if raw else frozenset()
    if wl and not chat_in_scope(
        wl, address, row.phone if row else None, row.whatsapp_lid if row else None
    ):
        logger.info("Task %s: no notice, %s is not whitelisted", task.id, address[:8])
        return False
    if (client_id or "baileys") == "cloud" and not in_cloud_window(
        row.cloud_last_inbound_at if row else None, now
    ):
        logger.info("Task %s: no notice, %s is outside the Cloud window", task.id, address[:8])
        return False
    return True


def _limit() -> int:
    """Consecutive agent failures that disable a recurring task (0 = never)."""
    return int(runtime_config.get("scheduled_task_max_agent_failures") or 0)


def notice_text(
    db, task: ScheduledTask, kind: str, reason: str, client_id: str | None = None
) -> str:
    """The message for ``kind``, sent over ``client_id``."""
    where = ""
    group = is_group_jid(task.address)
    if group:
        row = db.get(User, task.user_id)
        where = (
            t("scheduled_notice.where_group", name=row.name)
            if row is not None and row.name
            else t("scheduled_notice.where_group_anon")
        )
    label = t("scheduled_notice.label", id=short_id(task), schedule=task.schedule, where=where)
    why = "" if not reason else t("scheduled_notice.why", reason=reason)
    limit = _limit()
    one_shot = task.run_at is not None
    if kind == NOTICE_DISABLED:
        count = (
            t("scheduled_notice.count_attempts")
            if one_shot
            else t(
                "scheduled_notice.count_recurring",
                count=limit or (task.consecutive_agent_failures or 0),
            )
        )
        return t(
            "scheduled_notice.disabled",
            label=label,
            count=count,
            last="" if not reason else t("scheduled_notice.last", reason=reason),
        )
    provider = region_provider() if group else None
    if (
        provider is not None
        and provider.missing_region_hint
        and provider.group_region(db, task.address) is None
    ):
        hint = provider.missing_region_hint
    elif group and task.created_from_user_id is None:
        # Created inside the group: from this DM the id alone isn't found, the
        # group must be named too (and only a group admin may change it).
        # Naming a group from a DM works on Baileys only (Cloud has no group tools).
        here = (
            t("scheduled_notice.hint_here", id=short_id(task))
            if (client_id or "baileys") == "baileys"
            else ""
        )
        hint = t("scheduled_notice.hint_group", here=here)
    else:
        hint = t("scheduled_notice.hint_dm", id=short_id(task))
    tail = "" if one_shot or not limit else t("scheduled_notice.limit", count=limit)
    return t("scheduled_notice.first", label=label, why=why, hint=hint, limit=tail)


def build_notice(
    db, task: ScheduledTask, kind: str, reason: str | None, now: datetime
) -> Notice | None:
    """What to tell the task's creator, or None when they can't be reached (logged)."""
    target = _recipient(db, task)
    if target is None:
        return None
    address, client_id, row = target
    if not _reachable(address, client_id, row, task, now):
        return None
    in_group = task.created_from_user_id is None and is_group_jid(task.address)
    return Notice(
        text=notice_text(db, task, kind, clean_reason(reason), client_id),
        client_id=client_id,
        address=address,
        history_user_id=row.id if row is not None else None,
        member_of=task.address if in_group else None,
        member=row if in_group else None,
        group_client_id=task.client_id,
    )


def _save_history(notice: Notice) -> None:
    """Keep the notice in the recipient's history, so "what is this?" has context."""
    db = SessionLocal()
    try:
        from ..message_crypto import encrypt_text

        db.add(
            ConversationMessage(
                user_id=notice.history_user_id, role="assistant", content=encrypt_text(notice.text)
            )
        )
        db.commit()
    except Exception:
        logger.warning("Scheduled-task notice could not be saved to history", exc_info=True)
        db.rollback()
    finally:
        db.close()


async def _still_a_member(notice: Notice) -> bool:
    """Whether the member a group task's notice is for is still in that group.

    The notice quotes the group's task and the model's reason, so a member who
    left gets nothing; when it can't be confirmed, it is skipped too.
    """
    if notice.member_of is None:
        return True
    if notice.member is None:
        return False
    platform = notice.group_client_id or "baileys"
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(timeout=settings.whatsapp_client_timeout) as http:
                client = create_whatsapp_client(
                    http_client=http,
                    base_url=get_whatsapp_client_url(notice.group_client_id),
                    api_key=get_whatsapp_api_key(notice.group_client_id),
                )
                is_member, _is_admin = await requester_group_status(
                    client, platform, notice.member, notice.member_of
                )
    except Exception:
        logger.warning("Scheduled-task notice: membership check failed", exc_info=True)
        return False
    if is_member:
        return True
    logger.info("Scheduled-task notice: %s… is no longer in the group", notice.address[:8])
    return False


async def send_notice(notice: Notice) -> None:
    """Send one notice. Never raises: a failure is logged and not retried."""
    try:
        if not await _still_a_member(notice):
            return
        platform = notice.client_id or "baileys"
        async with httpx.AsyncClient(timeout=settings.whatsapp_client_timeout) as http:
            client = create_whatsapp_client(
                http_client=http,
                base_url=get_whatsapp_client_url(notice.client_id),
                api_key=get_whatsapp_api_key(notice.client_id),
            )
            await _deliver(client, platform, notice.address, notice.text)
            if platform == "baileys":
                # The notice is a real send; keep it in the account-wide budget.
                await asyncio.to_thread(log_baileys_sends, "scheduled_notice")
    except Exception:
        logger.warning(
            "Scheduled-task notice to %s… was not delivered", notice.address[:8], exc_info=True
        )
        return
    if notice.history_user_id is not None:
        await asyncio.to_thread(_save_history, notice)


#: Strong references to the notice sends in flight (a bare task can be collected).
_pending: set[asyncio.Task] = set()


_loop: asyncio.AbstractEventLoop | None = None


def bind_loop() -> None:
    """Remember the worker's event loop (call from it), for ``dispatch``."""
    global _loop
    _loop = asyncio.get_running_loop()


def dispatch(notice: Notice | None) -> None:
    """Send ``notice`` from a DB thread: hand it to the worker's loop. Never raises."""
    if notice is None:
        return
    loop = _loop
    if loop is None or loop.is_closed():
        logger.warning("Scheduled-task notice to %s… dropped: no worker loop", notice.address[:8])
        return
    loop.call_soon_threadsafe(start_notice, notice)


def start_notice(notice: Notice | None) -> None:
    """Send ``notice`` in the background. A no-op for None."""
    if notice is None:
        return
    task = asyncio.create_task(send_notice(notice))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
