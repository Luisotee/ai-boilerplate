"""
Stream manager functions for Redis Streams operations.

Two kinds of stream:

- ``stream:user:{user_id}`` — chat jobs, one stream per user so each user's
  messages are processed in order (consumer: ``streams/consumer.py``)
- ``stream:pdf_processing`` — PDF parsing/embedding jobs, one shared stream,
  concurrency-limited by the consumer (``streams/pdf_consumer.py``)
"""

import json
import os
import socket
import threading
import uuid
import weakref
from datetime import UTC, datetime

import redis as sync_redis
from redis.asyncio import Redis
from redis.exceptions import WatchError

from ..config import settings
from ..logger import logger

# Constants
GROUP_NAME = "workers"
# Unique per process start. The pid alone repeats (it is 1 in every Docker
# container), and a restarted worker must never look like the one that died
# holding a job: see claim_orphaned_chat_entries.
CONSUMER_ID = f"worker-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"

# Liveness of chat consumers. Each worker refreshes its key while it runs; a
# pending chat entry whose consumer has no key is an orphan of a dead worker.
# The key is refreshed from a thread (start_heartbeat_thread), so an event loop
# blocked by a slow sync DB call doesn't make a live worker look dead.
HEARTBEAT_KEY_PREFIX = "chat_worker:alive:"
HEARTBEAT_TTL_SECONDS = 30
HEARTBEAT_INTERVAL_SECONDS = 10
# Another worker's pending entry is taken over only once it has been idle this
# long AND that worker's heartbeat is gone. It makes XCLAIM race-safe: the
# first claim resets the idle time, so a second worker claiming the same orphan
# gets nothing.
ORPHAN_CLAIM_MIN_IDLE_MS = 10_000

# Streams whose consumer group this process already created (per client), so
# XGROUP CREATE runs once per stream instead of every round.
_known_groups: "weakref.WeakKeyDictionary[Redis, set[str]]" = weakref.WeakKeyDictionary()


#: Redis set of user ids whose stream may hold work. Producers add a member on
#: every write and discovery reads this set (re-validating and pruning it)
#: instead of scanning the keyspace, so the discovery cost tracks current work
#: rather than every identity the bot has ever seen.
ACTIVE_STREAMS_KEY = "streams:active"

#: Remove a member once its stream holds neither new nor pending entries.
#: Atomic with the producers' XADD+SADD transaction, so an activation written
#: while discovery prunes is never lost (either it sees the new entry or the
#: producer re-adds the member afterwards).
#:
#: Entries are acked but never deleted, so ``XLEN`` stays non-zero for any
#: stream that ever had a message: activity comes from the group's pending list
#: and from whether the stream's last entry is past the group's delivered
#: cursor. The ``lag`` field is not used: approximate trimming (``XADD MAXLEN``)
#: can make it negative even while undelivered entries remain.
_PRUNE_STREAM_LUA = """
if redis.call('EXISTS', KEYS[1]) == 0 then
  redis.call('SREM', KEYS[2], ARGV[2])
  return 0
end
local pending = 0
local ok, res = pcall(redis.call, 'XPENDING', KEYS[1], ARGV[1])
if ok and res then pending = res[1] end
if pending and pending > 0 then return 1 end

-- XINFO replies are flat field/value pairs in Lua (RESP2 and RESP3 alike).
local function field(pairs, wanted)
  for i = 1, #pairs, 2 do
    if pairs[i] == wanted then return pairs[i + 1] end
  end
  return nil
end

local gok, groups = pcall(redis.call, 'XINFO', 'GROUPS', KEYS[1])
if not gok or not groups or #groups == 0 then
  return 1
end
local target = nil
for _, candidate in ipairs(groups) do
  if type(candidate) == 'table' and field(candidate, 'name') == ARGV[1] then
    target = candidate
    break
  end
end
if not target then return 1 end
local last_delivered = field(target, 'last-delivered-id')
if not last_delivered then return 1 end

-- Undelivered = the newest entry sits past the group's delivered cursor.
local tail = redis.call('XREVRANGE', KEYS[1], '+', '-', 'COUNT', 1)
if tail[1] and tail[1][1] ~= last_delivered then
  local am, as = string.match(tail[1][1], '^(%d+)%-(%d+)$')
  local bm, bs = string.match(last_delivered, '^(%d+)%-(%d+)$')
  if am and bm then
    am, as, bm, bs = tonumber(am), tonumber(as), tonumber(bm), tonumber(bs)
    if am > bm or (am == bm and as > bs) then return 1 end
  else
    return 1
  end
end
redis.call('SREM', KEYS[2], ARGV[2])
return 0
"""


def stream_key_for(user_id: str) -> str:
    return f"stream:user:{user_id}"


async def add_message_to_stream(redis: Redis, user_id: str, job_data: dict) -> str:
    """
    Add message to user's stream and mark the stream active.

    Args:
        redis: Redis client instance
        user_id: User ID to create stream for
        job_data: Dictionary containing job information

    Returns:
        Message ID from Redis (decoded as string)
    """
    stream_key = stream_key_for(user_id)
    # One transaction: a producer must never leave an entry in a stream the
    # active set doesn't list, or discovery would never look at it.
    async with redis.pipeline(transaction=True) as pipe:
        pipe.xadd(
            stream_key,
            job_data,
            maxlen=1000,  # Keep last 1000 messages
        )
        pipe.sadd(ACTIVE_STREAMS_KEY, user_id)
        message_id, _added = await pipe.execute()
    logger.info(f"Added message {message_id} to {stream_key}")
    return message_id.decode()


async def prune_idle_stream(redis: Redis, user_id: str) -> bool:
    """Keep ``user_id`` in the active set only while its stream holds work.

    Returns True when the stream still has pending or undelivered entries (or
    the check failed, so the caller should keep looking at it); False once the
    member was dropped. Atomic, see ``_PRUNE_STREAM_LUA``.
    """
    try:
        kept = await redis.eval(
            _PRUNE_STREAM_LUA,
            2,
            stream_key_for(user_id),
            ACTIVE_STREAMS_KEY,
            GROUP_NAME,
            user_id,
        )
    except Exception:
        logger.warning(f"Could not prune the active-stream index for {user_id}", exc_info=True)
        return True
    return bool(kept)


async def ensure_consumer_group(redis: Redis, user_id: str):
    """
    Create consumer group if it doesn't exist.

    Args:
        redis: Redis client instance
        user_id: User ID to create consumer group for
    """
    stream_key = f"stream:user:{user_id}"
    known = _known_groups.setdefault(redis, set())
    if stream_key in known:
        return
    try:
        await redis.xgroup_create(stream_key, GROUP_NAME, id="0", mkstream=True)
    except Exception as e:
        if "BUSYGROUP" not in str(e):
            logger.error(f"Error creating group: {e}")
            return
    known.add(stream_key)


def forget_consumer_group(redis: Redis, user_id: str) -> None:
    """Drop the cached "group exists" for a stream (after an error on it, e.g.
    the stream was deleted), so the next round creates the group again."""
    _known_groups.get(redis, set()).discard(f"stream:user:{user_id}")


async def read_stream_messages(
    redis: Redis, user_id: str, count: int = 1, block: int = 5000
) -> list[tuple[bytes, list[tuple[bytes, dict[bytes, bytes]]]]]:
    """
    Read messages from user stream - returns in order.

    Args:
        redis: Redis client instance
        user_id: User ID to read messages for
        count: Number of messages to read (default 1)
        block: Milliseconds to block waiting for messages (default 5000)

    Returns:
        List of (stream_key, [(message_id, data)]) tuples
    """
    stream_key = f"stream:user:{user_id}"

    await ensure_consumer_group(redis, user_id)

    messages = await redis.xreadgroup(
        groupname=GROUP_NAME,
        consumername=CONSUMER_ID,
        streams={stream_key: ">"},
        count=count,
        block=block,
    )
    return messages


async def acknowledge_message(redis: Redis, user_id: str, message_id: str):
    """
    Acknowledge message processed.

    Args:
        redis: Redis client instance
        user_id: User ID the message belongs to
        message_id: Message ID to acknowledge
    """
    stream_key = f"stream:user:{user_id}"
    await redis.xack(stream_key, GROUP_NAME, message_id)


def stream_entry_time_ms(message_id: str) -> int | None:
    """Unix ms at which Redis added a stream entry (the first part of its id)."""
    try:
        return int(str(message_id).split("-", 1)[0])
    except ValueError:
        return None


def start_heartbeat_thread(client: "sync_redis.Redis | None" = None) -> threading.Event:
    """Refresh this worker's heartbeat from a daemon thread, independent of the
    event loop. Set the returned event to stop it; the key is then deleted, so
    other workers take over this worker's leftovers at once."""
    client = client or sync_redis.Redis(
        host=settings.redis_host,
        port=settings.redis_port,
        db=settings.redis_db,
        password=settings.redis_password,
    )
    key = f"{HEARTBEAT_KEY_PREFIX}{CONSUMER_ID}"
    stop = threading.Event()

    def beat() -> None:
        while not stop.is_set():
            try:
                client.set(key, "1", ex=HEARTBEAT_TTL_SECONDS)
            except Exception as e:
                logger.warning(f"Failed to refresh the chat consumer heartbeat: {e}")
            stop.wait(HEARTBEAT_INTERVAL_SECONDS)
        try:
            client.delete(key)
        except Exception:
            pass

    threading.Thread(target=beat, name="chat-consumer-heartbeat", daemon=True).start()
    return stop


async def is_consumer_alive(redis: Redis, consumer: str) -> bool:
    """True if ``consumer`` refreshed its heartbeat within the TTL."""
    return bool(await redis.exists(f"{HEARTBEAT_KEY_PREFIX}{consumer}"))


async def claim_orphaned_chat_entries(
    redis: Redis, user_id: str, count: int = 100
) -> list[tuple[str, dict[bytes, bytes]]] | None:
    """
    Take over a user's chat entries left pending by a dead worker.

    An entry is pending from the moment a worker reads it until it is acked, so
    a worker killed mid-run (deploy, OOM, crash) leaves it pending forever: it
    is never delivered again as a new (``">"``) entry.

    Returns:
        None when another worker holds pending entries of this stream and is
        alive, or its entries were delivered less than ORPHAN_CLAIM_MIN_IDLE_MS
        ago: leave the stream alone (one worker per user keeps the order). Otherwise the entries
        claimed for this worker, oldest first (empty when there were none).
        Entries this worker itself left pending (a failed ack) count as
        orphans too: per-user processing in one worker is sequential, so none
        of them is in flight while this runs.
    """
    stream_key = f"stream:user:{user_id}"
    # XADD creates the stream but not the group; XPENDING on a stream without
    # it fails with NOGROUP (a new user's first message).
    await ensure_consumer_group(redis, user_id)
    pending = await redis.xpending_range(stream_key, GROUP_NAME, "-", "+", count)
    if not pending:
        return []

    owners = {_decode(p["consumer"]) for p in pending}
    for owner in owners - {CONSUMER_ID}:
        if await is_consumer_alive(redis, owner):
            return None
    if any(
        _decode(p["consumer"]) != CONSUMER_ID
        and p.get("time_since_delivered", 0) < ORPHAN_CLAIM_MIN_IDLE_MS
        for p in pending
    ):
        return None  # too recent to be sure its worker is gone; retry later

    # This worker's own leftovers (a failed ack) need no idle floor: per-user
    # processing is sequential here, so none of them is in flight.
    own = [_decode(p["message_id"]) for p in pending if _decode(p["consumer"]) == CONSUMER_ID]
    foreign = [_decode(p["message_id"]) for p in pending if _decode(p["consumer"]) != CONSUMER_ID]
    claimed = []
    if own:
        claimed += await redis.xclaim(stream_key, GROUP_NAME, CONSUMER_ID, 0, own) or []
    if foreign:
        claimed += (
            await redis.xclaim(
                stream_key, GROUP_NAME, CONSUMER_ID, ORPHAN_CLAIM_MIN_IDLE_MS, foreign
            )
            or []
        )
    out: list[tuple[str, dict[bytes, bytes]]] = []
    for message_id, data in claimed:
        mid = _decode(message_id)
        if not data:  # trimmed from the stream (maxlen); nothing left to run
            await redis.xack(stream_key, GROUP_NAME, mid)
            continue
        out.append((mid, data))
    out.sort(key=lambda entry: tuple(int(part) for part in entry[0].split("-")))
    if out:
        logger.warning(
            f"Recovered {len(out)} chat job(s) of user {user_id} left pending by "
            f"{', '.join(sorted(owners))}"
        )
    return out


def _decode(value) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


# ── PDF processing stream ────────────────────────────────────────────────────
#
# One shared stream (not per user) consumed by `streams/pdf_consumer.py` in the
# worker. Delayed retries live in a sorted set scored by due time, so a pending
# retry survives a worker restart; jobs that exhaust their retries (or are
# malformed) are copied to a dead-letter stream for inspection.

PDF_STREAM_KEY = "stream:pdf_processing"
PDF_GROUP_NAME = "pdf_workers"
PDF_RETRY_KEY = "pdf_processing:retry"
PDF_DEAD_LETTER_KEY = "stream:pdf_processing:dead"

# Safety cap only: processed entries are deleted right after XACK, so the stream
# holds just outstanding jobs. Generous so a big batch upload is never trimmed.
PDF_STREAM_MAXLEN = 10_000
PDF_DEAD_LETTER_MAXLEN = 1_000


def _str_fields(fields: dict) -> dict[str, str]:
    """Normalize stream fields to ``str -> str`` (decoding bytes, dropping None)."""
    out: dict[str, str] = {}
    for key, value in fields.items():
        if value is None:
            continue
        k = key.decode() if isinstance(key, bytes) else str(key)
        v = value.decode() if isinstance(value, bytes) else str(value)
        out[k] = v
    return out


async def enqueue_pdf_processing(
    redis: Redis,
    document_id: str,
    file_path: str,
    whatsapp_jid: str | None = None,
    retry_count: int = 0,
    job_id: str | None = None,
    whatsapp_message_id: str | None = None,
    client_id: str | None = None,
) -> str:
    """
    Add a PDF processing job to the shared PDF stream.

    Args:
        redis: Redis client instance
        document_id: UUID of the knowledge_base_documents row
        file_path: Path to the PDF on disk (must be readable by the worker —
            the API and worker share the upload volume)
        whatsapp_jid: Conversation JID for conversation-scoped (chat) PDFs
        retry_count: Attempts already made (0 = first try)
        job_id: Chat job ID the PDF arrived with (logging only)
        whatsapp_message_id: Message to react to with ✅/❌ when done (chat PDFs)
        client_id: Chat client that owns the message (reaction routing)

    Returns:
        Stream message ID
    """
    job_data = _str_fields(
        {
            "document_id": document_id,
            "file_path": file_path,
            "retry_count": str(retry_count),
            "enqueued_at": datetime.now(UTC).isoformat(),
            "whatsapp_jid": whatsapp_jid or None,
            "job_id": job_id or None,
            "whatsapp_message_id": whatsapp_message_id or None,
            "client_id": client_id or None,
        }
    )
    message_id = await redis.xadd(
        PDF_STREAM_KEY, job_data, maxlen=PDF_STREAM_MAXLEN, approximate=True
    )
    mid = message_id.decode() if isinstance(message_id, bytes) else message_id
    logger.info(
        f"Enqueued PDF processing for document {document_id} "
        f"(retry={retry_count}, message_id={mid})"
    )
    return mid


async def ensure_pdf_consumer_group(redis: Redis) -> None:
    """Create the PDF consumer group (and stream) if it doesn't exist."""
    try:
        await redis.xgroup_create(PDF_STREAM_KEY, PDF_GROUP_NAME, id="0", mkstream=True)
    except Exception as e:
        if "BUSYGROUP" not in str(e):
            logger.error(f"Error creating PDF consumer group: {e}")


async def read_pdf_stream_messages(
    redis: Redis, count: int = 1, block: int = 5000
) -> list[tuple[bytes, list[tuple[bytes, dict[bytes, bytes]]]]]:
    """Read NEW messages from the PDF stream for this consumer."""
    return await redis.xreadgroup(
        groupname=PDF_GROUP_NAME,
        consumername=CONSUMER_ID,
        streams={PDF_STREAM_KEY: ">"},
        count=count,
        block=block,
    )


async def acknowledge_pdf_message(redis: Redis, message_id: str) -> None:
    """Acknowledge a PDF job and delete it from the stream (it's done either way)."""
    await redis.xack(PDF_STREAM_KEY, PDF_GROUP_NAME, message_id)
    await redis.xdel(PDF_STREAM_KEY, message_id)


async def claim_stale_pdf_messages(
    redis: Redis, min_idle_ms: int, count: int = 10
) -> list[tuple[str, dict[bytes, bytes]]]:
    """
    Claim PDF jobs delivered to some consumer but never acknowledged.

    That happens when a worker dies mid-parse (restart, deploy, OOM kill —
    Docling is memory hungry). ``min_idle_ms`` must exceed the longest a live
    worker can legitimately hold a job, or a slow parse would be stolen.
    """
    result = await redis.xautoclaim(
        PDF_STREAM_KEY,
        PDF_GROUP_NAME,
        CONSUMER_ID,
        min_idle_time=min_idle_ms,
        start_id="0-0",
        count=count,
    )
    claimed = result[1] if result and len(result) > 1 else []
    out: list[tuple[str, dict[bytes, bytes]]] = []
    for message_id, data in claimed:
        if not data:  # entry was deleted from the stream; nothing to redo
            mid = message_id.decode() if isinstance(message_id, bytes) else message_id
            await redis.xack(PDF_STREAM_KEY, PDF_GROUP_NAME, mid)
            continue
        out.append((message_id.decode() if isinstance(message_id, bytes) else message_id, data))
    return out


async def schedule_pdf_retry(redis: Redis, fields: dict, due_at: float) -> None:
    """Park a PDF job in the retry sorted set until ``due_at`` (unix seconds)."""
    member = json.dumps(_str_fields(fields), sort_keys=True)
    await redis.zadd(PDF_RETRY_KEY, {member: due_at})


async def promote_due_pdf_retries(redis: Redis, now: float, limit: int = 50) -> int:
    """
    Move retries whose due time has passed back onto the PDF stream.

    Each retry is moved in one MULTI/EXEC (ZREM + XADD) under WATCH, so it is
    always either still parked or already on the stream: a connection lost
    mid-promotion can never leave it in neither place. If another worker
    touched the retry set in between, EXEC aborts (WatchError) and the retry is
    left for the next sweep, so each retry is still promoted exactly once.

    Returns:
        Number of jobs re-enqueued
    """
    due = await redis.zrangebyscore(PDF_RETRY_KEY, "-inf", now, start=0, num=limit)
    promoted = 0
    for member in due:
        try:
            fields = json.loads(member)
        except (TypeError, ValueError):
            if await redis.zrem(PDF_RETRY_KEY, member):
                logger.error(f"Dropping malformed PDF retry entry: {member!r}")
            continue
        async with redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(PDF_RETRY_KEY)
                if await pipe.zscore(PDF_RETRY_KEY, member) is None:
                    continue  # another worker got it
                pipe.multi()
                pipe.zrem(PDF_RETRY_KEY, member)
                pipe.xadd(PDF_STREAM_KEY, fields, maxlen=PDF_STREAM_MAXLEN, approximate=True)
                await pipe.execute()
            except WatchError:
                continue  # the retry set changed underneath us; next sweep retries
        promoted += 1
        logger.info(
            f"Re-enqueued PDF document {fields.get('document_id')} "
            f"(retry {fields.get('retry_count')})"
        )
    return promoted


async def dead_letter_pdf_job(redis: Redis, fields: dict, reason: str) -> None:
    """Record a permanently failed PDF job on the dead-letter stream."""
    entry = _str_fields(fields)
    entry["failed_at"] = datetime.now(UTC).isoformat()
    entry["reason"] = reason[:500]
    await redis.xadd(PDF_DEAD_LETTER_KEY, entry, maxlen=PDF_DEAD_LETTER_MAXLEN, approximate=True)
