"""Broadcast sender: delivers ``broadcasts`` rows, one platform lane at a time.

Runs as the third task of the stream worker (``scripts/run_stream_worker.py``).
State lives in Postgres (``broadcasts`` / ``broadcast_recipients``), not in a
Redis stream: a broadcast can take days on Baileys, must survive restarts, and
is paused/resumed/cancelled by the admin API simply by changing its status.

- **One sender fleet-wide.** A Redis lease (``broadcast:lock``) makes sure only
  one worker process sends: two senders would double the rate on the single
  WhatsApp account the pacing is protecting. A lane starts a send only while
  the lease has at least ``SEND_BUDGET_SECONDS`` (one worst-case send) left,
  so everything it sends lands before another worker could take over.
- **A send that may have been delivered is never retried.** Each recipient is
  claimed (``attempt_started_at``, committed) before its send and the claim
  is cleared when the outcome is recorded. A claimed row is never picked
  again; one left behind by a crash or a cancelled send is recorded as
  ``unknown`` by the orphan sweep. Outcomes are classified by
  ``classify_outcome``: only errors that prove nothing was sent (a refused
  connection, a 4xx the client rejected before sending) are retried.
- **A supervisor, one lane per platform** (``run_broadcast``). Lanes run
  concurrently, so Telegram finishes in minutes while Baileys crawls. Every
  tick the supervisor stops everything once the broadcast isn't running, and
  (re)starts a lane for each platform that still has pending recipients — so a
  lane that exited during a pause/resume, or crashed, comes back. Lanes also
  re-read the status before each send and while sleeping.
- **Baileys anti-ban pacing** (all hot settings, re-read every message): a
  jittered delay between messages, a longer pause after every batch, a rolling
  24h cap across broadcasts, a daytime send window, and a "typing…" indicator
  before each message. Where the lane is in that schedule is rebuilt from
  ``broadcast_recipients.sent_at`` when it starts (``resume_pacing``), so a
  resume, lease handover or worker restart never skips a gap or a batch pause.
  A run of failures pauses the broadcast (on every lane: on Baileys a failure
  spike is often the first sign of a restriction, on the fast lanes a bad API
  key would otherwise fail the whole audience in seconds). Pauses are
  broadcast-wide: every lane stops, finishing its in-flight send first.
- **Delivery results**: sent → saved to the chat's history as an assistant
  message (so a reply like "what's this?" has context). 400/403/404/422 fail
  for good (403 = Telegram: blocked, deactivated or kicked; the chat is NOT
  opted out, since the same user row may also be reachable elsewhere — a
  /link-merged user — and a group may re-add the bot). A disconnected client
  (503) releases the claim and, after ``DISCONNECT_PAUSE_AFTER`` (tracked per
  broadcast and platform, so a lane restart doesn't reset it), pauses the
  broadcast. A 5xx, a read timeout or a garbled answer is ``unknown``: failed
  for good, since the message may have gone out. Other 4xx (401, 429) and
  connection failures are retried up to ``MAX_ATTEMPTS`` times.
- **Status writes are conditional** (``UPDATE … WHERE status = …``), so a
  cancel from the admin API is never overwritten by the worker.

A crash between a send and recording it no longer re-sends: the claim is
swept to ``unknown`` after ``ORPHAN_AFTER``.
"""

from __future__ import annotations

import asyncio
import random
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import httpx
from redis.asyncio import Redis

from ..broadcast_pacing import (
    PacingSettings,
    batch_pause,
    jittered_delay,
    parse_send_window,
    parse_timezone,
    resume_pacing,
    seconds_until_window,
    typing_seconds,
)
from ..config import get_whatsapp_api_key, get_whatsapp_client_url, settings
from ..database import (
    BaileysSendLog,
    Broadcast,
    BroadcastLaneState,
    BroadcastRecipient,
    BroadcastRecipientText,
    ConversationMessage,
    ScheduledSendOptOut,
    ScheduledSendRun,
    SessionLocal,
    User,
    is_group_jid,
)
from ..logger import logger
from ..plugins import broadcast_observers
from ..runtime_config import runtime_config
from ..services.broadcast import (
    NOT_WHITELISTED,
    SKIP_CLOUD_WINDOW,
    SKIP_DEADLINE,
    SKIP_OPTED_OUT,
    SKIP_UNKNOWN_CLIENT,
    SKIP_USER_DELETED,
    Route,
    cloud_seen,
    in_cloud_window,
    is_ambiguous_whatsapp_row,
    person_rows,
    render_message,
    whitelist_filter,
)
from ..whatsapp import (
    WhatsAppClient,
    WhatsAppClientError,
    WhatsAppNotConnectedError,
    create_whatsapp_client,
)

LOCK_KEY = "broadcast:lock"
LOCK_TTL_SECONDS = 300
HEARTBEAT_SECONDS = 20
#: Longest one lease renewal may take: the worker's shared Redis client has no
#: socket timeout (the stream consumers block in XREADGROUP).
RENEW_TIMEOUT_SECONDS = 10.0
#: HTTP timeout of the Telegram lane. The Telegram client's auto-retry can hold
#: one send for about two minutes (429 waits of up to 30s, 5xx backoff); a
#: shorter timeout here would record a send that is still going to land.
TELEGRAM_SEND_TIMEOUT_SECONDS = 120.0
#: Worst case for ONE send, start to finish: Telegram's 120s timeout, or on
#: Baileys a typing call + up to 8s of typing + send-text at the default 30s
#: client timeout each. A lane only starts a send while the lease has this much
#: left; the heartbeat gives up once it can no longer promise that.
SEND_BUDGET_SECONDS = 130.0
IDLE_POLL_SECONDS = 10
#: Supervisor tick, and the longest single sleep inside a lane, so a
#: pause/cancel is noticed while waiting.
SLEEP_SLICE_SECONDS = 15.0
#: How long the supervisor waits for lanes to finish their in-flight send
#: after asking them to stop. Longer than one worst-case send.
LANE_DRAIN_SECONDS = 150.0
#: A claim older than this belongs to a send that died (worker crash, a lane
#: cancelled mid-send); it is recorded as failed/unknown, never re-sent.
ORPHAN_AFTER = timedelta(minutes=5)
#: Attempts at recording a message that WAS sent before giving up (the claim
#: then ends up swept to 'unknown').
SENT_RECORD_ATTEMPTS = 3

MAX_ATTEMPTS = 3
MAX_CONSECUTIVE_FAILURES = 5
DISCONNECT_RETRY_SECONDS = 30.0
DISCONNECT_PAUSE_AFTER = timedelta(minutes=30)
#: Fast lanes: Telegram allows ~30 msg/s per bot; Cloud API has generous limits.
LANE_DELAY_SECONDS = {"telegram": 0.05, "cloud": 0.2}

#: WhatsApp's reach-out timelock (it restricts messaging new contacts): the
#: Baileys lane waits it out between sends, clamped to this range; an active
#: lock with no end time is re-checked after the "unknown" wait. No new pause
#: reason: the broadcast stays ``running`` (pause reasons are a FleetView enum).
TIMELOCK_MIN_WAIT_SECONDS = 60.0
TIMELOCK_MAX_WAIT_SECONDS = 6 * 3600.0
TIMELOCK_UNKNOWN_END_WAIT_SECONDS = 3600.0

PAUSE_CONSECUTIVE_FAILURES = "consecutive_failures"
PAUSE_CLIENT_DISCONNECTED = "client_disconnected"

#: Why a lane is waiting (``BroadcastWaitReason`` in schemas.py, closed on the
#: bot): recorded in ``broadcast_lane_states`` before each wait.
WAIT_SEND_WINDOW = "send_window"
WAIT_DAILY_CAP = "daily_cap"
WAIT_TIMELOCK = "timelock"
WAIT_BATCH_PAUSE = "batch_pause"
WAIT_DELAY = "delay"
WAIT_DISCONNECTED = "disconnected"
#: Fast lanes record only waits at least this long (backoff, a disconnect), not
#: their sub-second gap between messages.
LANE_STATE_MIN_SECONDS = 5.0

#: error_code for a chat that stopped this one scheduled send (``/broadcast off <n>``).
SKIP_OPTED_OUT_CAMPAIGN = "opted_out_campaign"

UNKNOWN_OUTCOME = "unknown"

#: When each (broadcast, platform) first saw its client disconnected. Module
#: level, so a lane restart or a manual pause/resume doesn't reset the clock.
_disconnected_since: dict[tuple[uuid.UUID, str], datetime] = {}

_EXTEND_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE_LUA = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then "
    "return redis.call('del', KEYS[1]) else return 0 end"
)


def _utcnow() -> datetime:
    """Naive UTC, matching the DB's ``datetime.utcnow`` columns."""
    return datetime.now(UTC).replace(tzinfo=None)


# --- Lease lock -------------------------------------------------------------


async def acquire_lock(redis: Redis, token: str) -> bool:
    """Take the lease, or extend it if this worker already holds it."""
    if await redis.set(LOCK_KEY, token, nx=True, ex=LOCK_TTL_SECONDS):
        return True
    return bool(await redis.eval(_EXTEND_LUA, 1, LOCK_KEY, token, LOCK_TTL_SECONDS))


async def release_lock(redis: Redis, token: str) -> None:
    try:
        await redis.eval(_RELEASE_LUA, 1, LOCK_KEY, token)
    except Exception:
        logger.warning("Broadcast: failed to release the sender lock", exc_info=True)


class _Lease:
    """When the sender lease was last known to be (re)set, in event-loop time.

    ``last_ok`` is stamped with the time a renewal was SENT, not when it
    answered, so ``remaining()`` never overestimates. None = no longer held.
    """

    def __init__(self, last_ok: float | None) -> None:
        self.last_ok = last_ok

    def remaining(self) -> float:
        if self.last_ok is None:
            return 0.0
        return self.last_ok + LOCK_TTL_SECONDS - asyncio.get_running_loop().time()


async def _heartbeat(redis: Redis, token: str, lease: _Lease | None = None) -> None:
    """Keep the lease alive; returns (ending the run) once it may be lost.

    A failed renewal isn't fatal on its own (a Redis blip), but once the lease
    has less than one worst-case send left, stop: a send started after that
    could land after another worker took over.

    - The first renewal is immediate.
    - Each renewal is bounded by ``RENEW_TIMEOUT_SECONDS``: the worker's shared
      Redis client has no socket timeout, so a half-open connection would
      otherwise hang here while the lanes keep sending on an expired lease.
    - Lanes read the same ``lease`` before each send, so they stop in time even
      between two heartbeats.
    """
    loop = asyncio.get_running_loop()
    if lease is None:
        lease = _Lease(loop.time())
    first = True
    while True:
        if not first:
            await asyncio.sleep(HEARTBEAT_SECONDS)
        first = False
        sent_at = loop.time()
        try:
            async with asyncio.timeout(RENEW_TIMEOUT_SECONDS):
                renewed = await acquire_lock(redis, token)
            if not renewed:
                lease.last_ok = None
                logger.error("Broadcast: sender lock taken by another worker")
                return
            lease.last_ok = sent_at
        except Exception:  # includes TimeoutError from a stalled connection
            logger.warning("Broadcast: lock heartbeat failed", exc_info=True)
        if lease.last_ok is None or (
            loop.time() - lease.last_ok >= LOCK_TTL_SECONDS - SEND_BUDGET_SECONDS
        ):
            logger.error("Broadcast: cannot renew the sender lock; stopping sends")
            return


# --- DB helpers (sync; run through asyncio.to_thread) -----------------------


def _next_active_broadcast_id() -> uuid.UUID | None:
    """Running first (a resumed/interrupted one), then the oldest queued."""
    db = SessionLocal()
    try:
        row = (
            db.query(Broadcast)
            .filter(Broadcast.status.in_(("running", "queued")))
            .order_by((Broadcast.status == "running").desc(), Broadcast.created_at)
            .first()
        )
        return row.id if row else None
    finally:
        db.close()


def _set_status_if(broadcast_id: uuid.UUID, expected: str, values: dict) -> bool:
    """``UPDATE broadcasts SET … WHERE id = :id AND status = :expected``."""
    db = SessionLocal()
    try:
        updated = (
            db.query(Broadcast)
            .filter(Broadcast.id == broadcast_id, Broadcast.status == expected)
            .update(values, synchronize_session=False)
        )
        db.commit()
        return bool(updated)
    finally:
        db.close()


def _start_broadcast(broadcast_id: uuid.UUID) -> str | None:
    """queued → running (conditionally); return the text to send, or None."""
    db = SessionLocal()
    try:
        broadcast = db.get(Broadcast, broadcast_id)
        if broadcast is None:
            return None
        text = render_message(broadcast.text, broadcast.footer)
        started_at = broadcast.started_at
        status = broadcast.status
    finally:
        db.close()
    now = _utcnow()
    if status == "queued":
        _set_status_if(broadcast_id, "queued", {"status": "running", "started_at": now})
    elif status == "running" and started_at is None:
        # Paused before it ever started, then resumed straight to running.
        _set_status_if(broadcast_id, "running", {"started_at": now})
    return text if _broadcast_status(broadcast_id) == "running" else None


def _broadcast_status(broadcast_id: uuid.UUID) -> str | None:
    db = SessionLocal()
    try:
        broadcast = db.get(Broadcast, broadcast_id)
        return broadcast.status if broadcast else None
    finally:
        db.close()


def _pending_platforms(broadcast_id: uuid.UUID) -> set[str]:
    """Platforms with an unclaimed pending recipient, i.e. work for a lane."""
    db = SessionLocal()
    try:
        return {
            p
            for (p,) in db.query(BroadcastRecipient.platform)
            .filter(
                BroadcastRecipient.broadcast_id == broadcast_id,
                BroadcastRecipient.status == "pending",
                BroadcastRecipient.attempt_started_at.is_(None),
            )
            .distinct()
            .all()
        }
    finally:
        db.close()


def _has_pending(broadcast_id: uuid.UUID) -> bool:
    """Any pending recipient, claimed or not (the broadcast isn't done yet)."""
    db = SessionLocal()
    try:
        return (
            db.query(BroadcastRecipient.id)
            .filter(
                BroadcastRecipient.broadcast_id == broadcast_id,
                BroadcastRecipient.status == "pending",
            )
            .first()
            is not None
        )
    finally:
        db.close()


def _claim(recipient_id: uuid.UUID) -> bool:
    """Mark a recipient as being sent to; False if it isn't pending and unclaimed.

    Committed BEFORE the send, so a crash mid-send can't put the row back in
    the queue: it stays claimed until the sweep records it as unknown.
    """
    db = SessionLocal()
    try:
        updated = (
            db.query(BroadcastRecipient)
            .filter(
                BroadcastRecipient.id == recipient_id,
                BroadcastRecipient.status == "pending",
                BroadcastRecipient.attempt_started_at.is_(None),
            )
            .update({"attempt_started_at": _utcnow()}, synchronize_session=False)
        )
        db.commit()
        return updated == 1
    finally:
        db.close()


def _release(recipient_id: uuid.UUID) -> None:
    """Drop a claim without counting an attempt: the send provably never happened."""
    db = SessionLocal()
    try:
        db.query(BroadcastRecipient).filter(BroadcastRecipient.id == recipient_id).update(
            {"attempt_started_at": None}, synchronize_session=False
        )
        db.commit()
    finally:
        db.close()


def _sweep_orphaned_claims(broadcast_id: uuid.UUID) -> int:
    """Record claims older than ``ORPHAN_AFTER`` as failed/unknown; returns how many."""
    db = SessionLocal()
    try:
        swept = (
            db.query(BroadcastRecipient)
            .filter(
                BroadcastRecipient.broadcast_id == broadcast_id,
                BroadcastRecipient.status == "pending",
                BroadcastRecipient.attempt_started_at < _utcnow() - ORPHAN_AFTER,
            )
            .update(
                {
                    "status": "failed",
                    "error_code": UNKNOWN_OUTCOME,
                    "attempts": BroadcastRecipient.attempts + 1,
                    "attempt_started_at": None,
                },
                synchronize_session=False,
            )
        )
        db.commit()
    finally:
        db.close()
    if swept:
        logger.warning(
            "Broadcast %s: %d send(s) never finished recording; marked unknown",
            broadcast_id,
            swept,
        )
    return swept


def _pause_broadcast(broadcast_id: uuid.UUID, reason: str) -> None:
    if _set_status_if(broadcast_id, "running", {"status": "paused", "pause_reason": reason}):
        logger.warning("Broadcast %s paused: %s", broadcast_id, reason)


def _finish_if_done(broadcast_id: uuid.UUID) -> None:
    """Complete a still-running broadcast once nothing is pending."""
    if _has_pending(broadcast_id):
        return
    if _set_status_if(broadcast_id, "running", {"status": "completed", "finished_at": _utcnow()}):
        logger.info("Broadcast %s completed", broadcast_id)


@dataclass(frozen=True)
class _Claimed:
    id: uuid.UUID
    user_id: uuid.UUID
    address: str
    attempts: int
    #: This recipient's own rendered text (a prompt send's version for its chat
    #: type), else None: the broadcast's text.
    text: str | None = None


def _lane_has_pending(broadcast_id: uuid.UUID, platform: str) -> bool:
    """Whether this lane still has a recipient to send to (eligibility re-checked)."""
    return _next_recipient(broadcast_id, platform) is not None


def _owning_observer(db, broadcast_id: uuid.UUID):
    """The plugin observer that owns this broadcast, if any."""
    for observer in broadcast_observers():
        if observer.owns(db, broadcast_id):
            return observer
    return None


def _sibling_opt_out(db, user: User, scheduled_send_id) -> str | None:
    """Opt-out recorded on another row of the same person, if any."""
    for row in person_rows(db, user):
        if row.id == user.id:
            continue
        if row.broadcast_opt_out:
            return SKIP_OPTED_OUT
        if (
            scheduled_send_id is not None
            and db.get(ScheduledSendOptOut, (scheduled_send_id, row.id)) is not None
        ):
            return SKIP_OPTED_OUT_CAMPAIGN
    return None


def _next_recipient(broadcast_id: uuid.UUID, platform: str) -> _Claimed | None:
    """Next pending recipient on this lane, re-checking eligibility right before sending.

    Recipients that can no longer be sent to (opted out since the snapshot, of
    everything or of this scheduled send, user row deleted, removed from the whitelist, Cloud window closed, or on Baileys
    a private chat whose client is unknown/Cloud now that Cloud is in use) are
    marked skipped here and passed over. A broadcast runs for days on Baileys,
    so a whitelist removal must stop it, like it stops chat replies at once.
    Claimed rows (a send in flight, or orphaned) are never returned.
    """
    allowed = whitelist_filter(runtime_config.get("whitelist_phones"))
    db = SessionLocal()
    try:
        cloud_in_use = platform == "baileys" and cloud_seen(db)
        observer = _owning_observer(db, broadcast_id)
        deadline = observer.send_deadline(db, broadcast_id) if observer is not None else None
        # A scheduled send's run: its own opt-outs are re-checked per send too.
        scheduled_send_id = (
            db.query(ScheduledSendRun.scheduled_send_id)
            .filter(ScheduledSendRun.broadcast_id == broadcast_id)
            .scalar()
        )
        while True:
            rec = (
                db.query(BroadcastRecipient)
                .filter(
                    BroadcastRecipient.broadcast_id == broadcast_id,
                    BroadcastRecipient.platform == platform,
                    BroadcastRecipient.status == "pending",
                    BroadcastRecipient.attempt_started_at.is_(None),
                )
                .order_by(BroadcastRecipient.attempts, BroadcastRecipient.id)
                .first()
            )
            if rec is None:
                return None
            user = db.get(User, rec.user_id) if rec.user_id else None
            reason = None
            if user is None:
                reason = SKIP_USER_DELETED
            elif observer is not None:
                # An owning plugin replaces core's routing/opt-out rules; it only
                # answers whether this recipient is still wanted, and by when.
                if deadline is not None and _utcnow() >= deadline:
                    reason = SKIP_DEADLINE
                else:
                    reason = observer.still_wanted(db, broadcast_id, rec)
            elif user.broadcast_opt_out:
                reason = SKIP_OPTED_OUT
            elif (
                scheduled_send_id is not None
                and db.get(ScheduledSendOptOut, (scheduled_send_id, user.id)) is not None
            ):
                reason = SKIP_OPTED_OUT_CAMPAIGN
            elif (sibling_reason := _sibling_opt_out(db, user, scheduled_send_id)) is not None:
                # plan_broadcast() ORs opt-outs over every row of one person; the
                # send-time recheck must too, or a /broadcast off sent from the
                # person's other identity never stops this row.
                reason = sibling_reason
            elif not allowed(user, Route(platform, rec.address)):
                reason = NOT_WHITELISTED
            elif platform == "cloud" and not in_cloud_window(user.cloud_last_inbound_at, _utcnow()):
                reason = SKIP_CLOUD_WINDOW
            elif platform == "baileys" and (
                (cloud_in_use and is_ambiguous_whatsapp_row(user))
                or (user.whatsapp_client_id == "cloud" and not is_group_jid(rec.address))
            ):
                reason = SKIP_UNKNOWN_CLIENT
            if reason is None:
                own = db.get(BroadcastRecipientText, rec.id)
                text = None
                if own is not None:
                    broadcast = db.get(Broadcast, broadcast_id)
                    text = render_message(own.text, broadcast.footer if broadcast else None)
                return _Claimed(rec.id, rec.user_id, rec.address, rec.attempts, text)
            rec.status = "skipped"
            rec.error_code = reason
            db.commit()
    finally:
        db.close()


def _record(
    recipient_id: uuid.UUID,
    *,
    status: str | None,
    error_code: str | None = None,
    history_text: str | None = None,
) -> int:
    """Store a delivery outcome; returns the recipient's attempt count."""
    db = SessionLocal()
    try:
        rec = db.get(BroadcastRecipient, recipient_id)
        if rec is None:
            return 0
        observer = _owning_observer(db, rec.broadcast_id)
        rec.attempts += 1
        rec.attempt_started_at = None
        if status:
            rec.status = status
        rec.error_code = error_code
        if status == "sent":
            rec.sent_at = _utcnow()
        if rec.user_id and history_text is not None:
            from ..message_crypto import encrypt_text

            db.add(
                ConversationMessage(
                    user_id=rec.user_id, role="assistant", content=encrypt_text(history_text)
                )
            )
        if observer is not None:
            user = db.get(User, rec.user_id) if rec.user_id else None
            observer.record_outcome(
                db,
                rec.broadcast_id,
                user,
                rec.address,
                rec.status,
                error_code,
                history_text if status == "sent" else None,
            )
        db.commit()
        return rec.attempts
    finally:
        db.close()


def _recent_baileys_sends(limit: int) -> list[datetime]:
    """Latest Baileys ``sent_at`` values, newest first, across all broadcasts."""
    db = SessionLocal()
    try:
        rows = (
            db.query(BroadcastRecipient.sent_at)
            .filter(
                BroadcastRecipient.platform == "baileys",
                BroadcastRecipient.sent_at.isnot(None),
            )
            .order_by(BroadcastRecipient.sent_at.desc())
            .limit(max(1, limit))
            .all()
        )
        return [sent_at for (sent_at,) in rows]
    finally:
        db.close()


def _pacing_settings() -> PacingSettings:
    """Current pacing settings (may refresh runtime_config from the DB)."""
    return PacingSettings(
        min_delay_seconds=runtime_config.get("broadcast_min_delay_seconds"),
        max_delay_seconds=runtime_config.get("broadcast_max_delay_seconds"),
        batch_size=runtime_config.get("broadcast_batch_size"),
        batch_pause_seconds=runtime_config.get("broadcast_batch_pause_seconds"),
    )


#: BaileysSendLog rows are pruned after 48h; the cap only looks back 24h.
SEND_LOG_RETENTION = timedelta(hours=48)


def _baileys_cap_wait_seconds() -> float:
    """Seconds until the rolling 24h Baileys cap frees a slot (0 = send now).

    The cap is a budget for the whole WhatsApp account: broadcast sends AND the
    alerts, summaries and scheduled tasks in ``baileys_send_log`` count. Alerts
    are never held back, so the count can exceed the limit; the lane then waits
    until enough sends age out of the window, not just the oldest one.
    """
    limit = runtime_config.get("broadcast_daily_limit")
    if not limit or limit <= 0:
        return 0.0
    now = _utcnow()
    since = now - timedelta(days=1)
    db = SessionLocal()
    try:
        db.query(BaileysSendLog).filter(BaileysSendLog.sent_at < now - SEND_LOG_RETENTION).delete(
            synchronize_session=False
        )
        db.commit()
        broadcast_sends = (
            db.query(BroadcastRecipient.sent_at)
            .filter(
                BroadcastRecipient.platform == "baileys",
                BroadcastRecipient.sent_at >= since,
            )
            .all()
        )
        other_sends = db.query(BaileysSendLog.sent_at).filter(BaileysSendLog.sent_at >= since).all()
    finally:
        db.close()
    sends = sorted(sent_at for (sent_at,) in [*broadcast_sends, *other_sends])
    if len(sends) < limit:
        return 0.0
    # A slot frees once all but (limit - 1) of the window's sends have aged out.
    return max(1.0, (sends[len(sends) - limit] - since).total_seconds())


def _set_lane_state(
    broadcast_id: uuid.UUID, platform: str, next_send_at: datetime, reason: str
) -> None:
    """Record what this lane waits for, and until when (one row per lane)."""
    db = SessionLocal()
    try:
        db.merge(
            BroadcastLaneState(
                broadcast_id=broadcast_id,
                platform=platform,
                next_send_at=next_send_at,
                waiting_for=reason,
                updated_at=_utcnow(),
            )
        )
        db.commit()
    finally:
        db.close()


def _clear_lane_state(broadcast_id: uuid.UUID, platform: str) -> None:
    """No row: the lane is sending, finished or gone."""
    db = SessionLocal()
    try:
        db.query(BroadcastLaneState).filter(
            BroadcastLaneState.broadcast_id == broadcast_id,
            BroadcastLaneState.platform == platform,
        ).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def _window_wait_seconds() -> float:
    # config.py and PATCH /admin/settings both reject bad values, so these
    # fallbacks only guard against a value corrupted in the DB by hand.
    try:
        window = parse_send_window(runtime_config.get("broadcast_send_window"))
    except ValueError:
        logger.error("Broadcast: invalid broadcast_send_window; sending at any time")
        window = None
    try:
        tz = parse_timezone(runtime_config.get("broadcast_timezone"))
    except ValueError:
        logger.error("Broadcast: invalid broadcast_timezone; using UTC")
        tz = UTC
    return seconds_until_window(window, datetime.now(tz))


def _baileys_wait() -> tuple[float, str]:
    """How long the Baileys lane must wait before it may send, and why (window or daily cap)."""
    window = _window_wait_seconds()
    cap = _baileys_cap_wait_seconds()
    if cap > window:
        return cap, WAIT_DAILY_CAP
    return window, WAIT_SEND_WINDOW


async def _timelock_wait_seconds(client: WhatsAppClient) -> float:
    """How long to wait out WhatsApp's reach-out timelock (0 = send now).

    Fails open: an older client without the route (404), a disconnected one or
    a failed query must not stall the broadcast, since the check is advisory.
    """
    try:
        lock = await client.get_reachout_timelock()
    except Exception as e:
        logger.debug("Broadcast: reach-out timelock check failed (%s); sending", type(e).__name__)
        return 0.0
    if not lock.active:
        return 0.0
    if lock.ends_at is None:
        return TIMELOCK_UNKNOWN_END_WAIT_SECONDS
    seconds = (lock.ends_at - _utcnow()).total_seconds()
    if seconds <= 0:
        # Already over: send now. The client re-queries a lock past its ends_at,
        # so a renewed lock comes back with a new end.
        return 0.0
    return min(max(seconds, TIMELOCK_MIN_WAIT_SECONDS), TIMELOCK_MAX_WAIT_SECONDS)


# --- Lanes ------------------------------------------------------------------


async def _sleep_while_running(
    broadcast_id: uuid.UUID, seconds: float, stop: asyncio.Event | None = None
) -> bool:
    """Sleep in slices; False as soon as the broadcast stops running.

    ``stop`` (set by the supervisor) wakes the sleep immediately; the DB status
    is also re-read every slice in case the lane runs without a supervisor.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return True
        if stop is not None:
            try:
                await asyncio.wait_for(stop.wait(), timeout=min(remaining, SLEEP_SLICE_SECONDS))
                return False
            except TimeoutError:
                pass
        else:
            await asyncio.sleep(min(remaining, SLEEP_SLICE_SECONDS))
        if await asyncio.to_thread(_broadcast_status, broadcast_id) != "running":
            return False


class SendNotConfirmedError(Exception):
    """The client answered 2xx without ``success: true``; the message may be out."""


async def _deliver(client: WhatsAppClient, platform: str, address: str, text: str) -> None:
    """Send one message; on Baileys, show "typing…" first like a person would."""
    if platform == "baileys":
        try:
            await client.send_typing(address, "composing")
        except WhatsAppNotConnectedError:
            raise
        except Exception as e:  # cosmetic; never block the send on it
            logger.debug("Broadcast: typing indicator failed for %s: %s", address, e)
        await asyncio.sleep(typing_seconds(text))
    result = await client.send_text(address, text)
    if not result.success:
        raise SendNotConfirmedError(f"send-text to {address[:8]}… answered success=false")


# What to do with a failed send (see classify_outcome).
RELEASE = "release"  # provably not sent: drop the claim, keep it pending
FINAL = "final"  # the client refused it: failed for good, not a system failure
UNKNOWN = "unknown"  # may have been delivered: failed for good, never retried
RETRY = "retry"  # provably not sent: retried up to MAX_ATTEMPTS

_FINAL_CODES = {400: "invalid_address", 403: "blocked", 404: "not_on_whatsapp", 422: "rejected"}
#: The request may have reached the client (and the message the user).
_MAYBE_SENT_ERRORS = (
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)
#: No connection was ever made, so nothing was sent.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def classify_outcome(exc: Exception) -> tuple[str, str]:
    """``(kind, error_code)`` for an exception raised by ``_deliver``.

    The rule: anything that may have been delivered is never retried, since a
    retry is how one person gets the same broadcast three times. 5xx counts as
    "may have been delivered": Baileys can deliver and still time out waiting
    for the ack, and the Cloud and Telegram clients answer 502 for exactly that.
    """
    if isinstance(exc, WhatsAppNotConnectedError):
        return RELEASE, PAUSE_CLIENT_DISCONNECTED
    if isinstance(exc, WhatsAppClientError):
        code = exc.status_code
        if code in _FINAL_CODES:
            return FINAL, _FINAL_CODES[code]
        if code is None or code >= 500:
            return UNKNOWN, UNKNOWN_OUTCOME
        return RETRY, f"http_{code}"
    if isinstance(exc, _NOT_SENT_ERRORS):
        return RETRY, "transport_error"
    # _MAYBE_SENT_ERRORS, a non-JSON body, success=false, anything unexpected.
    return UNKNOWN, UNKNOWN_OUTCOME


async def run_lane(
    broadcast_id: uuid.UUID,
    platform: str,
    text: str,
    http_client: httpx.AsyncClient,
    rng: random.Random | None = None,
    stop: asyncio.Event | None = None,
    lease: _Lease | None = None,
) -> None:
    """Send every pending recipient of one platform, until done or stopped.

    Stopping (``stop`` set, the status no longer ``running``, or the lease too
    short for another send) is only ever checked BETWEEN messages: a send that
    has started is always finished and recorded.
    """
    rng = rng or random.Random()
    client = create_whatsapp_client(
        http_client=http_client,
        base_url=get_whatsapp_client_url(platform),
        api_key=get_whatsapp_api_key(platform),
    )
    disconnect_key = (broadcast_id, platform)
    logger.info("Broadcast %s: %s lane started", broadcast_id, platform)
    noted = False

    async def note(seconds: float, reason: str) -> None:
        # Best-effort: FleetView's "next message ~09:00" must never stop a send.
        nonlocal noted
        if platform != "baileys" and seconds < LANE_STATE_MIN_SECONDS:
            return
        try:
            when = _utcnow() + timedelta(seconds=seconds)
            await asyncio.to_thread(_set_lane_state, broadcast_id, platform, when, reason)
            noted = True
        except Exception:
            logger.warning("Broadcast %s: could not record the lane state", broadcast_id)

    async def clear() -> None:
        nonlocal noted
        if not noted:
            return
        try:
            await asyncio.to_thread(_clear_lane_state, broadcast_id, platform)
            noted = False
        except Exception:
            logger.warning("Broadcast %s: could not clear the lane state", broadcast_id)

    async def wait(seconds: float, reason: str) -> bool:
        await note(seconds, reason)
        return await _sleep_while_running(broadcast_id, seconds, stop)

    try:
        await _run_lane_loop(
            broadcast_id, platform, text, client, rng, stop, lease, disconnect_key, wait, clear
        )
    finally:
        noted = True  # a row a failed write may have left behind
        await clear()


async def _run_lane_loop(
    broadcast_id, platform, text, client, rng, stop, lease, disconnect_key, wait, clear
) -> None:
    """``run_lane``'s body; ``wait`` records the lane state before sleeping."""
    sent_in_batch = 0
    consecutive_failures = 0

    async def nothing_left() -> bool:
        # Checked before any Baileys wait: a lane with no pending recipient must
        # finish now, not sleep out a gap or a timelock (up to 6 h) first while
        # the broadcast stays `running` and its heartbeat holds the sender lock.
        if not await asyncio.to_thread(_lane_has_pending, broadcast_id, platform):
            logger.info("Broadcast %s: %s lane finished", broadcast_id, platform)
            return True
        return False

    if platform == "baileys":
        if await nothing_left():
            return
        # Pick up the schedule where the last Baileys lane left it.
        pacing = await asyncio.to_thread(_pacing_settings)
        recent = await asyncio.to_thread(_recent_baileys_sends, pacing.batch_size)
        sent_in_batch, first_wait = resume_pacing(recent, _utcnow(), rng, pacing)
        if first_wait > 0:
            logger.info("Broadcast %s: baileys lane resuming in %.0fs", broadcast_id, first_wait)
            # resume_pacing restarts the count after a full batch (0 = batch pause).
            reason = WAIT_BATCH_PAUSE if sent_in_batch == 0 else WAIT_DELAY
            if not await wait(first_wait, reason):
                return

    while True:
        if stop is not None and stop.is_set():
            return
        if await asyncio.to_thread(_broadcast_status, broadcast_id) != "running":
            return

        if platform == "baileys":
            if await nothing_left():
                return
            gate_wait, reason = await asyncio.to_thread(_baileys_wait)
            if gate_wait > 0:
                logger.info(
                    "Broadcast %s: baileys lane waiting %.0fs (%s)", broadcast_id, gate_wait, reason
                )
                if not await wait(gate_wait, reason):
                    return
                continue
            lock_wait = await _timelock_wait_seconds(client)
            if lock_wait > 0:
                logger.warning(
                    "Broadcast %s: WhatsApp reach-out timelock active; baileys lane waiting %.0fs",
                    broadcast_id,
                    lock_wait,
                )
                if not await wait(lock_wait, WAIT_TIMELOCK):
                    return
                continue

        rec = await asyncio.to_thread(_next_recipient, broadcast_id, platform)
        if rec is None:
            logger.info("Broadcast %s: %s lane finished", broadcast_id, platform)
            return
        if stop is not None and stop.is_set():
            return
        if lease is not None and lease.remaining() < SEND_BUDGET_SECONDS:
            logger.warning(
                "Broadcast %s: %s lane stopping; the sender lock may expire mid-send",
                broadcast_id,
                platform,
            )
            return
        if not await asyncio.to_thread(_claim, rec.id):
            continue  # taken since we read it
        await clear()  # sending now: no "next message at" to show

        message = rec.text or text
        try:
            await _deliver(client, platform, rec.address, message)
        except Exception as e:  # not BaseException: a cancel leaves the claim to the sweep
            kind, error_code = classify_outcome(e)
            if kind == RELEASE:
                await asyncio.to_thread(_release, rec.id)
                now = _utcnow()
                since = _disconnected_since.setdefault(disconnect_key, now)
                if now - since >= DISCONNECT_PAUSE_AFTER:
                    _disconnected_since.pop(disconnect_key, None)
                    await asyncio.to_thread(
                        _pause_broadcast, broadcast_id, PAUSE_CLIENT_DISCONNECTED
                    )
                    return
                logger.warning("Broadcast %s: %s client not connected", broadcast_id, platform)
                if not await wait(DISCONNECT_RETRY_SECONDS, WAIT_DISCONNECTED):
                    return
                continue
            _disconnected_since.pop(disconnect_key, None)
            if kind == FINAL:
                # Per-recipient (a number that left WhatsApp, a blocked bot):
                # expected in a long-lived user base, so not a breaker failure.
                await asyncio.to_thread(_record, rec.id, status="failed", error_code=error_code)
                continue
            consecutive_failures += 1
            if kind == UNKNOWN:
                logger.error(
                    "Broadcast %s: send to %s on %s may have been delivered; not retrying",
                    broadcast_id,
                    rec.address,
                    platform,
                    exc_info=True,
                )
                await asyncio.to_thread(_record, rec.id, status="failed", error_code=error_code)
            else:
                logger.warning(
                    "Broadcast %s: send on %s failed before delivery",
                    broadcast_id,
                    platform,
                    exc_info=True,
                )
                await _record_transient(broadcast_id, rec, error_code)
        else:
            _disconnected_since.pop(disconnect_key, None)
            consecutive_failures = 0
            await _record_sent(rec, message)
            sent_in_batch += 1

        # Every lane has the breaker: on the fast lanes a wrong API key (401)
        # or an outage would otherwise fail the whole audience in seconds.
        if consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
            await asyncio.to_thread(_pause_broadcast, broadcast_id, PAUSE_CONSECUTIVE_FAILURES)
            return

        reason = WAIT_DELAY
        if platform == "baileys":
            pacing = await asyncio.to_thread(_pacing_settings)
            if sent_in_batch >= max(1, pacing.batch_size):
                sent_in_batch = 0
                pause = batch_pause(rng, pacing.batch_pause_seconds)
                reason = WAIT_BATCH_PAUSE
            else:
                pause = jittered_delay(rng, pacing.min_delay_seconds, pacing.max_delay_seconds)
            if consecutive_failures:
                pause += 30.0 * 2 ** (consecutive_failures - 1)
        else:
            pause = LANE_DELAY_SECONDS.get(platform, 0.2)
            if consecutive_failures:
                pause += min(60.0, 5.0 * 2 ** (consecutive_failures - 1))
        if not await wait(pause, reason):
            return


async def _record_sent(rec: _Claimed, text: str) -> None:
    """Record a message that WAS delivered, retrying a failed write.

    If the DB stays down the error propagates: the lane crashes, the supervisor
    restarts it a tick later, and the still-claimed row is swept to 'unknown'
    (never sent again).
    """
    for attempt in range(1, SENT_RECORD_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(_record, rec.id, status="sent", history_text=text)
            return
        except Exception:
            if attempt == SENT_RECORD_ATTEMPTS:
                logger.error(
                    "Broadcast: message to %s was sent but could not be recorded; it will "
                    "be marked unknown",
                    rec.address,
                    exc_info=True,
                )
                raise
            logger.warning("Broadcast: recording a sent message failed; retrying", exc_info=True)
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))


async def _record_transient(broadcast_id: uuid.UUID, rec: _Claimed, error_code: str) -> None:
    """Count a failure that provably sent nothing; give up after MAX_ATTEMPTS."""
    final = rec.attempts + 1 >= MAX_ATTEMPTS
    await asyncio.to_thread(
        _record, rec.id, status="failed" if final else None, error_code=error_code
    )
    logger.warning(
        "Broadcast %s: send to %s failed (%s, attempt %d/%d)",
        broadcast_id,
        rec.address,
        error_code,
        rec.attempts + 1,
        MAX_ATTEMPTS,
    )


# --- Orchestration ----------------------------------------------------------


async def run_broadcast(
    redis: Redis,
    token: str,
    broadcast_id: uuid.UUID,
    *,
    tick: float = SLEEP_SLICE_SECONDS,
    lease: _Lease | None = None,
) -> None:
    """Supervise one broadcast's lanes while holding the lease.

    Each tick: stop if the broadcast isn't running or the lease is lost; sweep
    orphaned claims; make sure every platform with unclaimed pending
    recipients has a live lane. That (re)starts lanes that exited during a
    pause/resume or crashed — a crashed lane waits one tick before its restart
    so a persistent bug can't spin. A DB error in a tick is logged and retried
    next tick; it never tears the lanes down.

    Stopping never cancels a lane mid-send: the supervisor sets ``stop``, which
    lanes check between messages and which wakes them from any sleep, then
    waits up to ``LANE_DRAIN_SECONDS`` for them to finish. Every exit drains
    that way; only a lane still running after it, or a worker shutdown, is
    cancelled (its claim is then swept to 'unknown').
    """
    text = await asyncio.to_thread(_start_broadcast, broadcast_id)
    if text is None:
        return
    logger.info("Broadcast %s running", broadcast_id)

    loop = asyncio.get_running_loop()
    if lease is None:
        lease = _Lease(loop.time())
    stop = asyncio.Event()
    lanes: dict[str, asyncio.Task] = {}
    retry_after: dict[str, float] = {}
    async with (
        httpx.AsyncClient(timeout=settings.whatsapp_client_timeout) as http,
        httpx.AsyncClient(
            timeout=max(settings.whatsapp_client_timeout, TELEGRAM_SEND_TIMEOUT_SECONDS)
        ) as telegram_http,
    ):
        heartbeat = asyncio.create_task(_heartbeat(redis, token, lease), name="broadcast-heartbeat")
        try:
            try:
                while True:
                    if heartbeat.done():
                        logger.error("Broadcast %s: lost the sender lock; stopping", broadcast_id)
                        break

                    for platform, task in list(lanes.items()):
                        if not task.done():
                            continue
                        del lanes[platform]
                        if not task.cancelled() and task.exception() is not None:
                            logger.error(
                                "Broadcast %s: %s lane crashed; restarting",
                                broadcast_id,
                                platform,
                                exc_info=task.exception(),
                            )
                            retry_after[platform] = loop.time() + tick

                    try:
                        if await asyncio.to_thread(_broadcast_status, broadcast_id) != "running":
                            break
                        await asyncio.to_thread(_sweep_orphaned_claims, broadcast_id)
                        pending = await asyncio.to_thread(_pending_platforms, broadcast_id)
                        unfinished = bool(pending) or await asyncio.to_thread(
                            _has_pending, broadcast_id
                        )
                    except Exception:
                        logger.error(
                            "Broadcast %s: supervisor tick failed; retrying",
                            broadcast_id,
                            exc_info=True,
                        )
                        await asyncio.wait(
                            {heartbeat, *lanes.values()},
                            timeout=tick,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        continue

                    if not unfinished and not lanes:
                        break
                    for platform in sorted(pending - lanes.keys()):
                        if loop.time() < retry_after.get(platform, 0.0):
                            continue
                        lanes[platform] = asyncio.create_task(
                            run_lane(
                                broadcast_id,
                                platform,
                                text,
                                telegram_http if platform == "telegram" else http,
                                stop=stop,
                                lease=lease,
                            ),
                            name=f"broadcast-{platform}",
                        )

                    await asyncio.wait(
                        {heartbeat, *lanes.values()},
                        timeout=tick,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error(
                    "Broadcast %s: supervisor failed; draining lanes", broadcast_id, exc_info=True
                )

            # Every stop but a worker shutdown: let in-flight sends finish and be recorded.
            stop.set()
            if lanes:
                _done, stuck = await asyncio.wait(lanes.values(), timeout=LANE_DRAIN_SECONDS)
                for task in stuck:
                    logger.error(
                        "Broadcast %s: %s did not stop within %.0fs; cancelling",
                        broadcast_id,
                        task.get_name(),
                        LANE_DRAIN_SECONDS,
                    )
        finally:
            # Only stragglers (or everything, on a worker shutdown) get here unfinished.
            stop.set()
            for task in (*lanes.values(), heartbeat):
                task.cancel()
            await asyncio.gather(*lanes.values(), heartbeat, return_exceptions=True)

    try:
        await asyncio.to_thread(_finish_if_done, broadcast_id)
        if await asyncio.to_thread(_broadcast_status, broadcast_id) in ("completed", "cancelled"):
            for key in [k for k in _disconnected_since if k[0] == broadcast_id]:
                del _disconnected_since[key]
    except Exception:
        logger.error("Broadcast %s: could not finish up", broadcast_id, exc_info=True)


async def run_broadcast_consumer(redis: Redis) -> None:
    """Worker loop: pick up queued/running broadcasts and send them."""
    token = uuid.uuid4().hex
    loop = asyncio.get_running_loop()
    logger.info("📣 Starting broadcast consumer")
    try:
        while True:
            try:
                # Stamped BEFORE the request: the lease may have been set any
                # time after this, so remaining() never overestimates.
                requested_at = loop.time()
                if await acquire_lock(redis, token):
                    broadcast_id = await asyncio.to_thread(_next_active_broadcast_id)
                    if broadcast_id is not None:
                        await run_broadcast(redis, token, broadcast_id, lease=_Lease(requested_at))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.error("Error in broadcast consumer loop", exc_info=True)
            await asyncio.sleep(IDLE_POLL_SECONDS)
    finally:
        await release_lock(redis, token)
