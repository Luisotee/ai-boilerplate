import json
import uuid
from datetime import UTC, datetime
from enum import Enum

from pgvector.sqlalchemy import HALFVEC, Vector
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    func,
    or_,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import relationship, sessionmaker

from .config import settings
from .logger import logger
from .surfaces import is_app_jid


class ConversationType(str, Enum):
    PRIVATE = "private"
    GROUP = "group"


engine = create_engine(
    settings.database_url,
    pool_size=settings.db_pool_size,
    max_overflow=settings.db_max_overflow,
    pool_timeout=settings.db_pool_timeout,
    pool_recycle=settings.db_pool_recycle,
    pool_pre_ping=settings.db_pool_pre_ping,
    echo_pool=settings.db_echo_pool,
)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    whatsapp_jid = Column(String, unique=True, index=True, nullable=False)
    whatsapp_lid = Column(String, unique=True, index=True, nullable=True)
    telegram_jid = Column(String, unique=True, index=True, nullable=True)
    phone = Column(String, index=True, nullable=True)
    name = Column(String, nullable=True)
    conversation_type = Column(String, nullable=False, index=True)  # 'private' or 'group'
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    # Broadcasts (services/broadcast.py). Opted in by default; on a group row this
    # is the group's own flag. Lives here rather than on conversation_preferences
    # so `/clean all` (which resets preferences) never silently re-subscribes.
    broadcast_opt_out = Column(Boolean, default=False, server_default=text("false"), nullable=False)
    # Chat client the user last wrote through ('baileys' | 'cloud' | 'telegram').
    # Set on every enqueue; NULL on rows from before it existed. Decides which
    # platform a broadcast tries first for a /link-merged user.
    last_client_id = Column(String(16), nullable=True)
    # WhatsApp client the user last wrote through ('baileys' | 'cloud'); kept
    # separately so a merged Cloud user who last wrote on Telegram is still
    # reached through Cloud. NULL = Baileys.
    whatsapp_client_id = Column(String(16), nullable=True)
    # Last inbound Cloud API message (naive UTC): the exact input for Meta's
    # 24h free-form window. NULL = never wrote via Cloud since this existed.
    cloud_last_inbound_at = Column(DateTime, nullable=True)

    # Relationships
    messages = relationship(
        "ConversationMessage",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    preferences = relationship(
        "ConversationPreferences",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )
    core_memory = relationship(
        "CoreMemory",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )


class ConversationMessage(Base):
    __tablename__ = "conversation_messages"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False, index=True)
    role = Column(String, nullable=False)  # 'user' or 'assistant'
    content = Column(Text, nullable=False)

    # Group context (nullable for backward compatibility)
    sender_jid = Column(String, nullable=True, index=True)  # Participant JID in groups
    sender_name = Column(String, nullable=True)  # Participant name in groups

    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False)

    # The platform's own message id (WhatsApp key.id / wamid, Telegram
    # message_id), so a later revoke or edit of that message can find the row.
    # Null for assistant replies and for rows saved before this column existed.
    whatsapp_message_id = Column(String, nullable=True, index=True)

    # Embeddings for semantic search (nullable)
    embedding = Column(Vector(3072), nullable=True)  # Google gemini-embedding-001
    embedding_generated_at = Column(DateTime, nullable=True)

    # The tool calls behind an assistant reply (agent/tool_trace.py), replayed in
    # later history. Null for user rows, old rows and replies without tools.
    # docs/migrations/2026-12-03-message-tool-calls.sql
    tool_calls = Column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)

    # Relationship
    user = relationship("User", back_populates="messages")

    # HNSW index on the halfvec cast (pgvector can't index vector(3072)); see
    # rag/vector.py and docs/migrations/2026-11-09-vector-hnsw-indexes.sql.
    __table_args__ = (
        Index(
            "idx_conversation_messages_embedding_hnsw",
            func.cast(embedding, HALFVEC(3072)).label("embedding"),
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
        ),
        # One chat's messages in (timestamp, id) order: the group-topics job's
        # cursor reads (rag/group_topics.py); docs/migrations/2026-11-09-group-topics.sql.
        Index("idx_conversation_messages_user_ts_id", "user_id", "timestamp", "id"),
    )


class ConversationPreferences(Base):
    """Per-conversation preferences for TTS and STT settings."""

    __tablename__ = "conversation_preferences"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id"), unique=True, nullable=False, index=True
    )

    # TTS Settings
    tts_enabled = Column(Boolean, default=False, nullable=False)
    tts_language = Column(String, default="en", nullable=False)

    # STT Settings
    stt_language = Column(String, nullable=True)  # null = auto-detect

    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    # Relationship
    user = relationship("User", back_populates="preferences")


class CoreMemory(Base):
    """Persistent markdown document with AI's notes about a user."""

    __tablename__ = "core_memories"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id"), unique=True, nullable=False, index=True
    )
    content = Column(Text, nullable=False, default="")
    # The backup `/memories undo` restores (agent/tools/memory.py backup_after_save).
    previous_content = Column(Text, nullable=True)
    # Whether `content` was last written by a trusted source (a private chat, a
    # confirmed group admin, /memories clear or undo). An untrusted group save
    # backs up only trusted content, so undo returns the last admin-era state.
    content_trusted = Column(Boolean, default=True, server_default=text("true"), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    # Relationship
    user = relationship("User", back_populates="core_memory")


class BotPrompt(Base):
    """Legacy whole-prompt override, no longer read by anything.

    It replaced the code default wholesale, so a saved copy of the default hid
    every later change to it. Kept as an archive (the API warns at startup when
    it holds text); overrides now live in ``bot_prompt_overrides``
    (``agent/prompt.py``).
    """

    __tablename__ = "bot_prompt"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    content = Column(Text, nullable=False, default="")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class BotPromptOverride(Base):
    """An operator's override of one base-prompt section (``agent/prompt.py``).

    ``key`` is a section key, or ``"all"`` for a whole-prompt override (the legacy
    ``PUT /admin/prompt``). ``base_hash`` is the sha256 of the code default the
    operator edited; once the code default changes the override is stale and the
    code text applies again, so a code change can never be hidden by a DB copy.
    A new table, so ``create_all()`` creates it.
    """

    __tablename__ = "bot_prompt_overrides"

    key = Column(String, primary_key=True)
    content = Column(Text, nullable=False, default="")
    base_hash = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class RuntimeSetting(Base):
    """Key/value overlay for runtime-overridable settings.

    One row per overridden setting. ``value`` is JSON-encoded to preserve type.
    Read through ``runtime_config.get()``, never directly by behavioural code.
    """

    __tablename__ = "runtime_settings"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)  # JSON-encoded scalar
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class Broadcast(Base):
    """One operator broadcast (changelog/announcement) sent to many chats.

    Created by ``POST /admin/broadcasts`` and sent by the stream worker
    (``streams/broadcast_consumer.py``). ``status`` and ``audience`` are closed
    enums mirrored by FleetView's Zod schemas: adding a value breaks it.
    """

    __tablename__ = "broadcasts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    text = Column(Text, nullable=False)
    footer = Column(Text, nullable=False, default="")  # snapshot at creation
    audience = Column(String(16), nullable=False)  # 'private' | 'groups' | 'all'
    platforms = Column(JSONB, nullable=False)  # ["baileys", "cloud", "telegram"] subset
    # 'queued' | 'running' | 'paused' | 'completed' | 'cancelled'
    status = Column(String(16), nullable=False, index=True, default="queued")
    pause_reason = Column(String(64), nullable=True)
    idempotency_key = Column(String(128), unique=True, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    recipients = relationship(
        "BroadcastRecipient",
        back_populates="broadcast",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class BroadcastRecipient(Base):
    """One chat a broadcast is delivered to, snapshotted when it is created."""

    __tablename__ = "broadcast_recipients"
    __table_args__ = (
        UniqueConstraint("broadcast_id", "user_id", name="uq_broadcast_recipient_user"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    broadcast_id = Column(
        UUID(as_uuid=True),
        ForeignKey("broadcasts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # SET NULL: a user deleted later (e.g. a /link orphan) must not break history.
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    platform = Column(String(16), nullable=False)  # 'baileys' | 'cloud' | 'telegram'
    address = Column(String, nullable=False)  # JID handed to the client's send-text
    # 'pending' | 'sent' | 'failed' | 'skipped'
    status = Column(String(16), nullable=False, index=True, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    error_code = Column(String(64), nullable=True)
    sent_at = Column(DateTime, nullable=True, index=True)
    # Set (and committed) right before a send, cleared when its outcome is
    # recorded. A claimed row is never picked again: if the worker dies
    # mid-send the orphan sweep records it as 'unknown' instead of re-sending.
    attempt_started_at = Column(DateTime, nullable=True)

    broadcast = relationship("Broadcast", back_populates="recipients")


class BroadcastLaneState(Base):
    """What one platform lane of a running broadcast is waiting for, and until when.

    Written by ``streams/broadcast_consumer.py`` ``run_lane`` right before each
    wait and deleted when it starts a send or exits, so FleetView can show
    "next message ~09:00 · waiting for the send window" (``waiting_for`` is the
    closed ``BroadcastWaitReason`` enum in ``schemas.py``). No row = sending,
    finished, or not started. A new table, so ``create_all()`` creates it.
    """

    __tablename__ = "broadcast_lane_states"

    broadcast_id = Column(
        UUID(as_uuid=True), ForeignKey("broadcasts.id", ondelete="CASCADE"), primary_key=True
    )
    platform = Column(String(16), primary_key=True)
    next_send_at = Column(DateTime, nullable=False)
    waiting_for = Column(String(16), nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


#: JSONB on Postgres, plain JSON elsewhere (the SQLite-backed tests create these tables).
_JSON = JSON().with_variant(JSONB(), "postgresql")


class ScheduledSend(Base):
    """An operator's scheduled send ("Envio programado"): a fixed text or an agent prompt.

    Managed through ``/admin/scheduled-sends`` (``routes/scheduled_sends.py``),
    fired by the stream worker (``streams/scheduled_send_scheduler.py``). Each
    run becomes an ordinary ``broadcasts`` row, so delivery, pacing, the shared
    daily cap and the never-send-twice rules are the broadcast pipeline's.
    ``status``, ``content_type``, ``audience`` and the schedule ``kind`` are
    closed enums in FleetView. ``number`` is the stable code people use in
    ``/broadcast off <number>``; rows are cancelled, never deleted, so it is
    never reused. Not the chat-created ``scheduled_tasks``.
    """

    __tablename__ = "scheduled_sends"
    __table_args__ = (
        Index(
            "ix_scheduled_sends_due",
            "next_run_at",
            postgresql_where=text("status = 'active'"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    number = Column(Integer, unique=True, nullable=False)
    name = Column(String(120), nullable=False)
    content_type = Column(String(16), nullable=False)  # 'text' | 'prompt'
    content = Column(Text, nullable=False)
    audience = Column(String(16), nullable=False)  # 'private' | 'groups' | 'all' | 'chats'
    chat_jids = Column(_JSON, nullable=True)  # audience 'chats' only
    # Always NULL here: the template has no region concept (FleetView's field).
    regions = Column(_JSON, nullable=True)
    platforms = Column(_JSON, nullable=True)  # NULL = every client reachable at run time
    schedule = Column(_JSON, nullable=False)  # as sent: {kind, run_at | time, weekdays, …}
    run_at = Column(DateTime, nullable=True)  # compiled one-shot (naive UTC)
    cron_expr = Column(String(100), nullable=True)  # compiled recurring, in ``timezone``
    timezone = Column(String(64), nullable=False)
    # 'active' | 'paused' | 'finished' | 'cancelled'
    status = Column(String(16), nullable=False, index=True, default="active")
    next_run_at = Column(DateTime, nullable=True)  # naive UTC; NULL = nothing armed
    created_by = Column(String(120), nullable=True)
    idempotency_key = Column(String(128), unique=True, nullable=True)
    # A plugin's transactional send (a weekly recap): hidden from the admin list
    # and never armed by fire_due; the plugin owns its slot and hands it over.
    system_key = Column(String(32), unique=True, index=True, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class ScheduledSendRun(Base):
    """One firing of a scheduled send. Its delivery is the linked broadcast.

    UNIQUE(scheduled_send_id, scheduled_for): one run per slot (a manual
    "send now" uses the current minute), so two schedulers or a double click
    can't fire it twice. ``broadcast_id`` is set in the same transaction that
    creates the broadcast, by a conditional UPDATE on ``status = 'preparing'``
    and this worker's ``claimed_at``: a run makes one broadcast at most.
    """

    __tablename__ = "scheduled_send_runs"
    __table_args__ = (
        UniqueConstraint("scheduled_send_id", "scheduled_for", name="uq_scheduled_send_runs_slot"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    scheduled_send_id = Column(
        UUID(as_uuid=True),
        ForeignKey("scheduled_sends.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    scheduled_for = Column(DateTime, nullable=False)  # the slot (naive UTC)
    trigger = Column(String(16), nullable=False, default="schedule")  # 'schedule' | 'manual'
    # Stored: 'preparing' | 'delivering' | 'completed' | 'failed' | 'missed' | 'cancelled'.
    # A 'delivering' run's reported status follows its broadcast (routes/scheduled_sends.py).
    status = Column(String(16), nullable=False, index=True, default="preparing")
    error = Column(String(64), nullable=True)
    claimed_at = Column(DateTime, nullable=True)  # the preparing worker's claim
    broadcast_id = Column(
        UUID(as_uuid=True),
        ForeignKey("broadcasts.id", ondelete="SET NULL"),
        unique=True,
        nullable=True,
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)


class ScheduledSendRunText(Base):
    """What one agent run of a prompt send produced (or why it failed), per chat type."""

    __tablename__ = "scheduled_send_run_texts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id = Column(
        UUID(as_uuid=True),
        ForeignKey("scheduled_send_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    region = Column(String, nullable=True)  # always NULL here (no regions)
    chat_type = Column(String(16), nullable=False)  # 'group' | 'private'
    text = Column(Text, nullable=True)
    error = Column(String(200), nullable=True)


class BroadcastRecipientText(Base):
    """A recipient's own text (a prompt send's version for its chat type), instead of the broadcast's."""

    __tablename__ = "broadcast_recipient_texts"

    recipient_id = Column(
        UUID(as_uuid=True),
        ForeignKey("broadcast_recipients.id", ondelete="CASCADE"),
        primary_key=True,
    )
    text = Column(Text, nullable=False)


class ScheduledSendOptOut(Base):
    """A chat that stopped one scheduled send (``/broadcast off <number>``).

    Keyed on ``users.id``, which ``/clean`` keeps, so a clean never re-subscribes.
    The global ``users.broadcast_opt_out`` still stops every send.
    """

    __tablename__ = "scheduled_send_opt_outs"

    scheduled_send_id = Column(
        UUID(as_uuid=True), ForeignKey("scheduled_sends.id", ondelete="CASCADE"), primary_key=True
    )
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class BugReport(Base):
    """One bug report: filed by the agent (asked by a user, or on its own
    judgement) or captured automatically from a failure.

    Written by ``services/bug_reports.py``, read and triaged through
    ``/admin/bug-reports``. ``source`` and ``status`` are closed enums mirrored
    by FleetView's Zod schemas: adding a value breaks it. ``category`` is open.
    Automatic reports carry a ``fingerprint``: a repeat of an OPEN report bumps
    its ``occurrences`` instead of adding a row.
    """

    __tablename__ = "bug_reports"
    # At most one OPEN report per fingerprint: record_auto_report upserts on it,
    # so concurrent identical failures bump one row instead of adding two.
    __table_args__ = (
        Index(
            "uq_bug_reports_open_fingerprint",
            "fingerprint",
            unique=True,
            postgresql_where=text("status = 'open'"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    # 'user' | 'agent' | 'model_error' | 'job_crash' | 'pdf_failure'
    source = Column(String(16), nullable=False, index=True)
    # 'open' | 'resolved' | 'ignored'
    status = Column(String(16), nullable=False, index=True, default="open")
    category = Column(String(32), nullable=True)
    # Text, not String(200): the stored value is an encryption envelope, longer
    # than the plaintext it wraps (see message_crypto). The plaintext cap is
    # applied by services/bug_reports.py TITLE_MAX.
    title = Column(Text, nullable=False)
    description = Column(Text, nullable=False, default="")
    # SET NULL: the report outlives a deleted user row (e.g. a /link orphan).
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    whatsapp_jid = Column(String, nullable=True)
    client_id = Column(String(16), nullable=True)
    conversation_type = Column(String(16), nullable=True)
    job_id = Column(String(64), nullable=True)
    document_id = Column(String(64), nullable=True)
    models = Column(String(255), nullable=True)  # model chain configured when filed
    error_type = Column(String(255), nullable=True)
    error_detail = Column(Text, nullable=True)
    # Last messages of the chat when filed; set to NULL by /clean.
    context = Column(JSONB(none_as_null=True), nullable=True)
    fingerprint = Column(String(64), nullable=True, index=True)
    occurrences = Column(Integer, nullable=False, default=1)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    last_seen_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    resolved_at = Column(DateTime, nullable=True)
    resolution_note = Column(Text, nullable=True)


class GroupTopic(Base):
    """An LLM-written {subject, summary} of a stretch of one group's chat.

    Written by the group-topics job in the stream worker (rag/group_topics.py),
    searched by search_conversation_history in that group only. ``user_id`` is
    the GROUP's users row, so a private chat never reads it. The id is derived
    from the block's message ids (never from the generated subject), so a
    re-run of the same block can't duplicate topics. New table: create_all()
    builds it and its HNSW index, no migration file needed.
    """

    __tablename__ = "group_topics"

    id = Column(UUID(as_uuid=True), primary_key=True)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    block_key = Column(String(64), nullable=False, index=True)
    # Text, not String(200): stored as an encryption envelope, longer than the
    # 200-character plaintext cap in rag/group_topics.py.
    subject = Column(Text, nullable=False)
    summary = Column(Text, nullable=False)
    start_at = Column(DateTime, nullable=False)
    end_at = Column(DateTime, nullable=False)
    message_count = Column(Integer, nullable=False)
    embedding = Column(Vector(3072), nullable=True)  # gemini-embedding-001
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    __table_args__ = (
        Index(
            "idx_group_topics_embedding_hnsw",
            func.cast(embedding, HALFVEC(3072)).label("embedding"),
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "halfvec_cosine_ops"},
        ),
    )


class GroupTopicCursor(Base):
    """How far the group-topics job has read one group's messages.

    The watermark is the (timestamp, id) of the last message of the last
    ingested block, never the time the job ran: a message saved while the
    model was working would otherwise fall behind it and be skipped forever.
    """

    __tablename__ = "group_topic_cursors"

    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    last_message_at = Column(DateTime, nullable=False)
    last_message_id = Column(UUID(as_uuid=True), nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)


class ApiKey(Base):
    """A per-user key for the OpenAI-compatible ``/v1`` API (``services/api_keys.py``).

    Only the sha256 of the key is stored. The key belongs to a ``users`` row: a
    ``web:<id>`` row of its own, or a WhatsApp/Telegram row it was attached to
    (``--jid``) or linked to with ``/link``. Never the internal ``AI_API_KEY``.
    """

    __tablename__ = "api_keys"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    # CASCADE: a deleted user row takes its keys with it. /link merges move the
    # keys to the kept row first (services/api_keys.move_api_keys).
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name = Column(String(100), nullable=False)
    key_prefix = Column(String(16), nullable=False)  # shown in listings, never enough to use
    key_hash = Column(String(64), nullable=False, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    last_used_at = Column(DateTime, nullable=True)
    revoked_at = Column(DateTime, nullable=True)


class BaileysSendLog(Base):
    """One message sent from the Baileys number outside a broadcast (alert, summary, task).

    Only read by the broadcast sender: ``broadcast_daily_limit`` is a budget for
    the whole WhatsApp account, and those sends use it up too. They are never
    delayed by it -- only a broadcast waits. Rows older than 48h are pruned by
    the broadcast sender; the cap looks back 24h.
    """

    __tablename__ = "baileys_send_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    sent_at = Column(DateTime, nullable=False, index=True, default=datetime.utcnow)
    source = Column(
        String(32), nullable=False
    )  # 'fire_alert' | 'weekly_summary' | 'platform_event' | 'scheduled_task'


def log_baileys_sends(source: str, count: int = 1) -> None:
    """Record ``count`` messages just sent from the Baileys number (own session).

    Best effort: a failure is logged and swallowed, since the message is already
    out and the only effect of a missing row is a slightly looser broadcast cap.
    Synchronous -- call it through ``asyncio.to_thread`` from async code.
    """
    if count <= 0:
        return
    db = None
    try:
        db = SessionLocal()
        now = datetime.utcnow()
        db.add_all(BaileysSendLog(sent_at=now, source=source) for _ in range(count))
        db.commit()
    except Exception:
        logger.warning("Failed to log %d Baileys %s send(s)", count, source, exc_info=True)
        if db is not None:
            db.rollback()
    finally:
        if db is not None:
            db.close()


def delivery_targets(user: User) -> list[tuple[str | None, str]]:
    """Every (client_id, jid) pair this user can be reached on.

    Used by server-initiated pushes, which have no inbound request and therefore
    no `client_id` in scope. A user linked across both platforms gets the push
    on both; the history row is still written only once (one `users` row means
    one conversation history).

    `client_id` is None for the WhatsApp target so it resolves through
    `get_whatsapp_client_url`'s default (the Baileys client).
    """
    if is_app_jid(user.whatsapp_jid):
        # A web-only / terminal-chat row (surfaces.py) has no chat client to push
        # through; sending its JID to Baileys would fail on every cycle.
        return []
    targets: list[tuple[str | None, str]] = []
    if not is_telegram_jid(user.whatsapp_jid):
        targets.append((None, user.whatsapp_jid))
    else:
        # An unlinked Telegram user keeps its tg: JID in the primary column.
        targets.append(("telegram", user.whatsapp_jid))
    if user.telegram_jid and not is_telegram_jid(user.whatsapp_jid):
        targets.append(("telegram", user.telegram_jid))
    return targets


class ScheduledTask(Base):
    """A reminder or scheduled agent run, created by a user in one chat.

    Created by the ``manage_scheduled_tasks`` agent tool, fired by the stream
    worker's scheduler (``streams/scheduler.py``) and delivered by
    ``streams/scheduled_runner.py``; listed and managed through
    ``/admin/scheduled-tasks``. A task always delivers to the chat it was
    created in (``user_id`` / ``address``): a group's task only to that group.
    ``status`` and ``kind`` are closed enums once FleetView mirrors them.
    """

    __tablename__ = "scheduled_tasks"
    __table_args__ = (
        Index(
            "ix_scheduled_tasks_due",
            "next_run_at",
            postgresql_where=text("status = 'active'"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    # The chat the task belongs to and delivers to (a group's row in a group).
    # CASCADE: deleting a chat row (e.g. a /link orphan) drops its tasks.
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_id = Column(String(16), nullable=True)  # 'baileys' (NULL) | 'cloud' | 'telegram'
    address = Column(String, nullable=False)  # chat JID handed to the client's send-text
    created_by_name = Column(String, nullable=True)  # the asking sender's name, display only
    # The asking sender's id in a group (sender_jid: phone JID on Baileys, tg:<id>
    # on Telegram). Under GROUP_GATING=membership a group task sends only while
    # this sender is still whitelisted.
    created_by_jid = Column(String, nullable=True)
    # Set only for a task scheduled into a GROUP from a private chat: the private
    # requester's row. Before every run the scheduler re-checks live that this
    # person is still a member and an admin of the group (else the task is
    # disabled). SET NULL keeps the task when a row is deleted, so every path
    # that deletes a users row must first re-point (merges) or disable these
    # tasks; a NULL here on a group-from-private task is never "unrestricted".
    created_from_user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    kind = Column(String(16), nullable=False)  # 'reminder' | 'agent'
    text = Column(Text, nullable=False)  # reminder text, or the agent run's prompt
    schedule = Column(String(200), nullable=False)  # normalised human description
    run_at = Column(DateTime, nullable=True)  # one-shot (naive UTC)
    cron_expr = Column(String(100), nullable=True)  # recurring, in ``timezone``
    interval_seconds = Column(Integer, nullable=True)  # recurring, every N seconds
    timezone = Column(String(64), nullable=False)
    # 'active' | 'completed' | 'cancelled' | 'disabled'
    status = Column(String(16), nullable=False, index=True, default="active")
    disabled_reason = Column(String(64), nullable=True)
    next_run_at = Column(DateTime, nullable=True)  # naive UTC; NULL = nothing armed
    last_run_at = Column(DateTime, nullable=True)
    last_status = Column(String(16), nullable=True)
    last_error = Column(String(64), nullable=True)
    consecutive_failures = Column(Integer, nullable=False, default=0)
    # Consecutive runs that failed IN THE AGENT (status FAILED, error AGENT_FAILED).
    # A separate counter: one broken prompt should not disable a task whose
    # deliveries are fine, and a delivery outage should not count as agent failure.
    consecutive_agent_failures = Column(Integer, nullable=False, default=0, server_default="0")
    run_count = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    runs = relationship(
        "TaskRun", back_populates="task", cascade="all, delete-orphan", passive_deletes=True
    )


class TaskRun(Base):
    """One firing of a scheduled task: the slot it was for and what happened.

    UNIQUE(task_id, scheduled_for): one run per slot, so even two schedulers
    racing over the same row can't fire it twice.
    """

    __tablename__ = "task_runs"
    __table_args__ = (
        UniqueConstraint("task_id", "scheduled_for", name="uq_task_runs_slot"),
        # The send lanes poll 'ready' every couple of seconds and the sweep
        # scans the unfinished states: keep both off the (growing) history.
        Index(
            "ix_task_runs_open",
            "status",
            "created_at",
            postgresql_where=text("status IN ('dispatched', 'running', 'ready', 'sending')"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, index=True)
    task_id = Column(
        UUID(as_uuid=True),
        ForeignKey("scheduled_tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(UUID(as_uuid=True), nullable=True, index=True)  # the task's chat row
    scheduled_for = Column(DateTime, nullable=False)  # the slot (naive UTC)
    # 'dispatched' (agent run, on the chat stream) | 'running' (agent deciding the
    # text) | 'ready' (text decided, waiting for a send lane) | 'sending' |
    # 'sent' | 'silent' | 'skipped' | 'failed' | 'unknown'
    status = Column(String(16), nullable=False, index=True, default="ready")
    message = Column(Text, nullable=True)  # the text to send, once decided
    # The agent's tool calls behind it (agent/tool_trace.py), saved with the
    # delivered text as conversation_messages.tool_calls.
    tool_calls = Column(_JSON, nullable=True)
    error_code = Column(String(64), nullable=True)
    late_seconds = Column(Integer, nullable=False, default=0)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False, index=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    task = relationship("ScheduledTask", back_populates="runs")


def init_db():
    """Initialize database tables"""
    logger.info("Initializing database...")

    # Load the bot plugin first, so its models are on Base.metadata before
    # create_all() and its settings/keys exist. No-op when BOT is empty.
    from .plugins import load_plugin

    load_plugin()

    # Enable pgvector extension (required for VECTOR column type)
    with engine.connect() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        conn.commit()
    logger.info("pgvector extension enabled")

    # The KB keyword-search column is generated through the `kb_stem` and
    # `kb_fold` configs, so they must exist before create_all() creates
    # knowledge_base_chunks.
    ensure_kb_text_search_config()

    # Create all tables
    Base.metadata.create_all(bind=engine)
    logger.info("Database initialized successfully")


KB_TEXT_SEARCH_MIGRATION = "packages/ai-api/docs/migrations/2026-11-09-kb-hybrid-search.sql"

_WORD_DICTS_SQL = text("""
    SELECT d.dictname
    FROM pg_ts_config_map m
    JOIN pg_ts_config c ON c.oid = m.mapcfg
    JOIN pg_ts_dict d ON d.oid = m.mapdict
    WHERE c.cfgname = :cfg
      AND m.maptokentype = (SELECT tokid FROM ts_token_type('default') WHERE alias = 'word')
    ORDER BY m.mapseqno
""")

_STOP_WORDS_SQL = text(
    "SELECT substring(dictinitoption FROM 'stopwords = ''([a-z_]+)''') "
    "FROM pg_ts_dict WHERE dictname = :d"
)


def _stemmer(language: str) -> str:
    return "simple" if language == "simple" else f"{language}_stem"


def _kb_fold_dicts(language: str, has_stop_words: bool) -> list[str]:
    """Dictionaries `kb_fold` maps words through: stop words, unaccent, the stemmer."""
    return (["kb_stop"] if has_stop_words else []) + ["unaccent", _stemmer(language)]


def _ts_exists(conn, catalog: str, name: str) -> bool:
    column = {"pg_ts_config": "cfgname", "pg_ts_dict": "dictname"}[catalog]
    sql = text(f"SELECT 1 FROM {catalog} WHERE {column} = :n")
    return bool(conn.execute(sql, {"n": name}).scalar())


def _kb_configs_exist(conn) -> bool:
    return _ts_exists(conn, "pg_ts_config", "kb_stem") and _ts_exists(
        conn, "pg_ts_config", "kb_fold"
    )


def _create_kb_text_search_configs(conn, language: str) -> None:
    """The steps of KB_TEXT_SEARCH_MIGRATION. language matches ^[a-z_]+$ (config.py)."""
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS unaccent"))
    if not _ts_exists(conn, "pg_ts_config", "kb_stem"):
        conn.execute(text(f"CREATE TEXT SEARCH CONFIGURATION kb_stem (COPY = {language})"))
    if not _ts_exists(conn, "pg_ts_config", "kb_fold"):
        stop_words = conn.execute(_STOP_WORDS_SQL, {"d": f"{language}_stem"}).scalar()
        has_stop = _ts_exists(conn, "pg_ts_dict", "kb_stop")
        if stop_words and not has_stop:
            conn.execute(
                text(
                    "CREATE TEXT SEARCH DICTIONARY kb_stop "
                    f"(TEMPLATE = simple, STOPWORDS = {stop_words}, ACCEPT = false)"
                )
            )
            has_stop = True
        conn.execute(text(f"CREATE TEXT SEARCH CONFIGURATION kb_fold (COPY = {language})"))
        dicts = _kb_fold_dicts(language, has_stop)
        conn.execute(
            text(
                "ALTER TEXT SEARCH CONFIGURATION kb_fold "
                f"ALTER MAPPING FOR hword, hword_part, word WITH {', '.join(dicts)}"
            )
        )
    conn.commit()


def ensure_kb_text_search_config() -> None:
    """Create the `unaccent` extension and the `kb_stem` / `kb_fold` text-search configs.

    Both copy KB_TEXT_SEARCH_LANGUAGE's config. `kb_stem` stays as it is, so the
    Snowball stemmer sees the accents it needs (licitação and licitações both
    stem to `licit`). `kb_fold` sends words through the language's stop words
    (`kb_stop`, checked while still accented), then unaccent, then the stemmer,
    so a query typed without accents matches too. A generated column can't call
    `unaccent()` (not immutable), but two-argument to_tsvector over a config is
    fine. Idempotent and safe when the API and the worker start at once.
    Existing configs are never changed: a different language only logs a
    warning, because switching means rewriting the stored column
    (docs/media-and-kb.md).
    """
    language = settings.kb_text_search_language
    try:
        with engine.connect() as conn:
            if not _kb_configs_exist(conn):
                _create_kb_text_search_configs(conn, language)
                logger.info(f"Created text-search configs kb_stem / kb_fold ({language})")
    except Exception as e:
        # Another process may have created them at the same moment; re-check.
        with engine.connect() as conn:
            exists = _kb_configs_exist(conn)
        if not exists:
            logger.error("kb_stem / kb_fold text-search config setup failed", exc_info=True)
            raise RuntimeError(
                "Could not create the `unaccent` extension or the `kb_stem` / `kb_fold` "
                f"text-search configs (KB_TEXT_SEARCH_LANGUAGE={language!r}): "
                f"{type(e).__name__}. Check that the language is a Postgres text-search "
                "config and that the database role may create extensions, or apply "
                f"{KB_TEXT_SEARCH_MIGRATION} as a privileged user."
            ) from e

    wanted = [_stemmer(language)]
    with engine.connect() as conn:
        current = [row[0] for row in conn.execute(_WORD_DICTS_SQL, {"cfg": "kb_stem"})]
    if current != wanted:
        logger.warning(
            f"Text-search config kb_stem maps words through {current}, but "
            f"KB_TEXT_SEARCH_LANGUAGE={language!r} expects {wanted}. Keyword search keeps "
            "the existing configs; to switch, follow packages/ai-api/docs/media-and-kb.md."
        )


def get_db():
    """Get database session"""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def phone_from_jid(jid: str) -> str | None:
    """Extract E.164 phone number from a phone-based JID."""
    if jid.endswith("@s.whatsapp.net"):
        return f"+{jid.split('@')[0]}"
    return None


def is_telegram_jid(jid: str) -> bool:
    """Telegram synthetic JIDs use the `tg:<chat_id>` prefix."""
    return jid.startswith("tg:")


def is_group_jid(jid: str) -> bool:
    """True for a group conversation on either platform.

    WhatsApp groups end in `@g.us`. Telegram group/supergroup/channel chat ids
    are always negative, so their synthetic JID starts with `tg:-` — a private
    Telegram chat id is positive and never matches.
    """
    return jid.endswith("@g.us") or jid.startswith("tg:-")


def _clean_profile_name(name: str | None, whatsapp_jid: str, phone: str | None) -> str | None:
    """Return the stripped name, or None if it is empty or looks like an identifier.

    *Older* clients fall back to the JID/LID local part (or the phone) when a
    contact publishes no pushName, and `_display_name` still passes a legacy
    `sender_name` through for private chats. Storing that would render a bare
    LID as if it were a person's name. Bots deploy on their own schedule, so
    this stays a server-side guard even once every client has stopped doing it.

    Known and accepted false negative: a genuinely all-digit business pushName
    ("1688", "360") is rejected and the row falls back to showing its number.
    That is the price of the rule that makes a bare LID unstorable, and the
    safer direction to err in.
    """
    cleaned = (name or "").strip()
    if not cleaned:
        return None
    local_part = whatsapp_jid.split("@")[0]
    rejects = {local_part, f"+{local_part}"}
    if phone:
        rejects.update({phone, phone.lstrip("+")})
    if cleaned in rejects or cleaned.lstrip("+").isdigit():
        # Logged so a client regression that starts sending identifiers for
        # every chat is greppable, instead of names just quietly vanishing.
        logger.debug("Rejected identifier-shaped profile name for %s", whatsapp_jid)
        return None
    return cleaned


def _lid_key(lid: str | None) -> str | None:
    """Comparable form of a WhatsApp LID JID, or None if it is not a LID.

    Device suffixes (`123:4@lid`) are dropped so a stored value and a wire
    value for the same account compare equal.
    """
    if not lid or not lid.endswith("@lid"):
        return None
    return lid.split("@")[0].split(":")[0] + "@lid"


def _phone_taken_over(user: User, incoming_lid: str | None) -> bool:
    """True when a phone-addressed row belongs to a DIFFERENT WhatsApp account.

    WhatsApp derives the phone JID from the number, so when a carrier recycles a
    number the new holder's messages arrive under the previous owner's JID. The
    account identity (LID) is what tells them apart; an unknown LID on either
    side means "cannot tell", never "different".
    """
    stored = _lid_key(user.whatsapp_lid)
    incoming = _lid_key(incoming_lid)
    return bool(stored and incoming and stored != incoming)


def _release_phone_identity(db, user: User) -> None:
    """Move a row off a phone JID that now belongs to someone else.

    The row keeps its history, core memory and Telegram link (those belong to
    the person, not the number) under its LID when one was recorded; without a
    LID there is no identity left to reach it by, so it goes to an inert
    `detached:<uuid>` JID. It must not keep the phone JID: Step 1 would hand the
    new holder the previous owner's row. A fresh row is created for the new
    account by the caller, with no link, API keys or opt-outs inherited.
    """
    target = _lid_key(user.whatsapp_lid)
    if target and db.query(User).filter(User.whatsapp_jid == target, User.id != user.id).first():
        # Another row already owns this LID (an older duplicate); keep both by
        # parking this one out of reach instead of colliding on the unique index.
        target = None
    user.whatsapp_jid = target or f"detached:{user.id}"
    user.phone = None
    db.commit()
    logger.warning(
        "Recycled WhatsApp number: moved user %s off its phone JID (incoming account differs)",
        user.id,
    )


def get_or_create_user(
    db,
    whatsapp_jid: str,
    conversation_type: str,
    name: str = None,
    phone: str = None,
    whatsapp_lid: str = None,
):
    """Get existing user or create new one, resolving JID/LID/phone identity.

    For Telegram JIDs (`tg:<chat_id>`) we first check the dedicated
    `telegram_jid` column (populated after a `/link` merge). If absent we fall
    back to `whatsapp_jid` so unlinked Telegram users still resolve to their
    own row. The phone-based merge (Step 3) is intentionally skipped for
    Telegram — that path is for collapsing WhatsApp JID/LID variants of the
    same person, not for cross-platform identity bridging (which goes through
    the explicit `/link` flow).

    A WhatsApp phone JID is derived from the number, and numbers are recycled.
    When the row found by phone JID (or by phone) holds a LID and the incoming
    message carries a DIFFERENT one, the number now belongs to another account:
    the old row is moved off the phone JID (`_release_phone_identity`) and a
    fresh row is created, so the new holder inherits no history, core memory,
    Telegram link, API key or opt-out.
    """
    is_telegram = is_telegram_jid(whatsapp_jid)

    # Auto-extract phone from phone-based JID if not provided
    if not phone:
        phone = phone_from_jid(whatsapp_jid)

    name = _clean_profile_name(name, whatsapp_jid, phone)

    # Step 1: Direct lookup by primary identity column
    if is_telegram:
        user = db.query(User).filter(User.telegram_jid == whatsapp_jid).first()
        if not user:
            # Pre-link Telegram orphans store their tg: JID in whatsapp_jid.
            user = db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
    else:
        user = db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
        if user and _phone_taken_over(user, whatsapp_lid):
            _release_phone_identity(db, user)
            user = None

    # Step 2: Check if this JID matches a known LID (WhatsApp only). The passed
    # LID covers a phone-addressed chat (the client sends the sender's alternate
    # LID), which also finds a row Step 1 just moved onto that LID.
    if not user and not is_telegram:
        user = db.query(User).filter(User.whatsapp_lid == whatsapp_jid).first()
        incoming_key = _lid_key(whatsapp_lid)
        if not user and incoming_key and incoming_key != whatsapp_jid:
            user = db.query(User).filter(User.whatsapp_lid == incoming_key).first()

    # Step 3: Check if we know this phone number under a different JID
    # (WhatsApp variants only; Telegram uses /link to bridge identities).
    if not user and not is_telegram and phone:
        user = db.query(User).filter(User.phone == phone).first()
        if user and _phone_taken_over(user, whatsapp_lid):
            _release_phone_identity(db, user)
            user = None
        if user and user.whatsapp_jid != whatsapp_jid:
            old_jid = user.whatsapp_jid
            # Preserve the old JID as LID if it was a LID, or store it if no LID exists
            if old_jid.endswith("@lid"):
                user.whatsapp_lid = old_jid
            elif not user.whatsapp_lid:
                user.whatsapp_lid = old_jid
            user.whatsapp_jid = whatsapp_jid
            logger.info(f"Merged user identity: {old_jid} -> {whatsapp_jid} (phone: {phone})")

    # Step 4: Create new user if not found
    if not user:
        user = User(
            whatsapp_jid=whatsapp_jid,
            whatsapp_lid=whatsapp_lid,
            phone=phone,
            name=name,
            conversation_type=conversation_type,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info(f"Created new user: {whatsapp_jid} (phone: {phone}, type: {conversation_type})")
        return user

    # Enrich existing user with new info
    changed = False
    if name and user.name != name:
        user.name = name
        changed = True
    if phone and not user.phone:
        user.phone = phone
        changed = True
    if whatsapp_lid and not user.whatsapp_lid:
        user.whatsapp_lid = whatsapp_lid
        changed = True
    if changed:
        db.commit()

    return user


def find_user(db, whatsapp_jid: str, phone: str | None = None) -> User | None:
    """Look up a conversation's user row WITHOUT creating or merging anything.

    Same resolution order as `get_or_create_user` (primary column, then LID,
    then phone for WhatsApp), read-only, for callers that must act only on a
    conversation that already exists (revoke/edit of a saved message).
    """
    if is_telegram_jid(whatsapp_jid):
        return (
            db.query(User).filter(User.telegram_jid == whatsapp_jid).first()
            or db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
        )
    user = db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
    if not user:
        user = db.query(User).filter(User.whatsapp_lid == whatsapp_jid).first()
    if not user and not is_group_jid(whatsapp_jid):
        phone = phone or phone_from_jid(whatsapp_jid)
        if phone:
            user = db.query(User).filter(User.phone == phone).first()
    return user


def get_conversation_history(
    db,
    whatsapp_jid: str,
    conversation_type: str,
    limit: int = None,
    *,
    before_message_id: str | None = None,
    exclude_ids: list[str] | None = None,
):
    """Retrieve recent conversation history for a user by WhatsApp JID.

    A chat job passes the message(s) it is answering: ``before_message_id``
    (the earliest of them) drops every user row saved after it, such as later
    messages of the same burst (assistant rows stay: a reply to an earlier
    message may be saved after this one), and ``exclude_ids`` drops the messages
    themselves, which the job sends as the prompt instead.
    """
    user = get_or_create_user(db, whatsapp_jid, conversation_type)

    # Load limit from runtime config (env default, overridable via /admin)
    if limit is None:
        # Lazy import: runtime_config imports SessionLocal from this module
        # at refresh time, so a top-level import here would create a cycle.
        # Don't hoist this back to the top.
        from .runtime_config import runtime_config

        if user.conversation_type == ConversationType.GROUP:
            limit = runtime_config.get("history_limit_group")
        else:  # private
            limit = runtime_config.get("history_limit_private")

        logger.info(f"Using history limit {limit} for {user.conversation_type} conversation")

    query = db.query(ConversationMessage).filter(ConversationMessage.user_id == user.id)
    anchor_id = _as_uuid(before_message_id)
    if anchor_id is not None:
        anchor = (
            db.query(ConversationMessage.timestamp)
            .filter(ConversationMessage.id == anchor_id)
            .scalar()
        )
        if anchor is not None:
            # User rows only: the bot's reply to an earlier message is often
            # saved after this one arrived (the user wrote again while that
            # job still ran), and the model must still see it.
            query = query.filter(
                or_(
                    ConversationMessage.timestamp <= anchor,
                    ConversationMessage.role == "assistant",
                )
            )
    excluded = [u for u in (_as_uuid(i) for i in exclude_ids or []) if u is not None]
    if excluded:
        query = query.filter(ConversationMessage.id.notin_(excluded))

    # Stepped window (see stepped_window_start): a start that only moves every
    # `history_window_step` messages, so the history prefix is identical across
    # runs and the provider's prompt cache can serve it. Either way the fetch is
    # newest-first with a LIMIT (a bounded top-N sort), reversed to oldest first;
    # a message saved after count() only shifts the window by one.
    step = settings.history_window_step
    size = limit
    if step > 1:
        total = query.count()
        size = total - stepped_window_start(total, limit, step)
    messages = (
        query.order_by(ConversationMessage.timestamp.desc(), ConversationMessage.id.desc())
        .limit(size)
        .all()
    )
    from sqlalchemy.orm.attributes import set_committed_value

    from .message_crypto import decrypt_text

    for m in messages:
        # Plain attribute assignment would mark the row dirty and a later
        # commit on this session would write plaintext back to the database.
        set_committed_value(m, "content", decrypt_text(m.content))
    return list(reversed(messages))


def stepped_window_start(total: int, limit: int, step: int) -> int:
    """Index of the first history message to send, out of ``total``.

    A plain last-``limit`` window starts one message later on every turn, so
    the history the model sees never repeats and the provider's prompt cache
    can only reuse the instructions. Here the start moves in jumps of ``step``:
    the window holds ``limit`` to ``limit + step - 1`` messages and keeps the
    same first message for ``step`` new messages (about step/2 private turns).
    Never fewer messages than ``limit``. ``step`` <= 1 is the plain window.
    """
    if total <= limit:
        return 0
    step = max(step, 1)
    return ((total - limit) // step) * step


def _as_uuid(value) -> uuid.UUID | None:
    """Message ids travel as strings (stream fields); the column is a UUID.

    None (or a malformed id) means "no such row", never an error.
    """
    if value is None or isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


# Hard cap on get_conversation_messages, whatever the caller asks for: the result
# is rendered into a tool reply that lands in the model's context window.
MAX_FLAT_MESSAGES = 200


def get_conversation_messages(
    db,
    user_id: str,
    *,
    limit: int | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
):
    """On-demand chronological retrieval: a flat last-N count and/or a time window.

    Distinct from get_conversation_history (the config-limited auto-injection
    path that runs on every message): this one is driven by agent tools
    (`get_chat_history`). Keyed by the conversation's `users.id` — the row the
    current run already resolved — so it never creates a user as a side effect.

    `since`/`until` compare against the naive-UTC `timestamp` column: pass naive
    UTC datetimes (e.g. ``datetime.now(UTC).replace(tzinfo=None) - timedelta(...)``).
    Returns messages oldest-to-newest, capped at MAX_FLAT_MESSAGES.
    """
    query = db.query(ConversationMessage).filter(ConversationMessage.user_id == user_id)
    if since is not None:
        query = query.filter(ConversationMessage.timestamp >= since)
    if until is not None:
        query = query.filter(ConversationMessage.timestamp <= until)

    # Clamp to [1, MAX_FLAT_MESSAGES]: a falsy/None limit means "no explicit cap"
    # (use the safety cap); a negative limit would make Postgres reject the query.
    effective_limit = max(1, min(limit or MAX_FLAT_MESSAGES, MAX_FLAT_MESSAGES))
    messages = query.order_by(ConversationMessage.timestamp.desc()).limit(effective_limit).all()

    from sqlalchemy.orm.attributes import set_committed_value

    from .message_crypto import decrypt_text

    for m in messages:
        # Plain attribute assignment would mark the row dirty and a later
        # commit on this session would write plaintext back to the database.
        set_committed_value(m, "content", decrypt_text(m.content))
    return list(reversed(messages))


def save_message(
    db,
    whatsapp_jid: str,
    role: str,
    content: str,
    conversation_type: str,
    sender_jid: str = None,
    sender_name: str = None,
    embedding: list = None,
    phone: str = None,
    whatsapp_lid: str = None,
    name: str = None,
    whatsapp_message_id: str = None,
    tool_calls: list | None = None,
):
    """Save a message to the database with optional group context and embedding

    `name` is the *conversation's* display name (contact pushName or group
    subject) — not `sender_name`, which in a group is the individual participant.
    """
    user = get_or_create_user(
        db, whatsapp_jid, conversation_type, name=name, phone=phone, whatsapp_lid=whatsapp_lid
    )
    from .message_crypto import encrypt_text

    message = ConversationMessage(
        user_id=user.id,
        role=role,
        content=encrypt_text(content),
        sender_jid=sender_jid,
        sender_name=sender_name,
        embedding=embedding,
        embedding_generated_at=datetime.now(UTC) if embedding else None,
        whatsapp_message_id=whatsapp_message_id,
        tool_calls=tool_calls,
    )
    db.add(message)
    db.commit()
    db.refresh(message)
    logger.info(
        f"Saved {role} message for user {whatsapp_jid} (embedding: {embedding is not None})"
    )
    return message


def get_or_create_preferences(db, user_id: str) -> ConversationPreferences:
    """Get existing preferences or create with defaults."""
    prefs = (
        db.query(ConversationPreferences).filter(ConversationPreferences.user_id == user_id).first()
    )

    if not prefs:
        # Lazy import: runtime_config imports SessionLocal from this module.
        from .runtime_config import runtime_config

        # The model default stays False; an operator can make new chats start with
        # TTS on via the hot setting. Existing chats keep their own choice.
        prefs = ConversationPreferences(
            user_id=user_id, tts_enabled=runtime_config.get("tts_default_enabled")
        )
        db.add(prefs)
        db.commit()
        db.refresh(prefs)
        logger.info(f"Created default preferences for user {user_id}")

    return prefs


def get_user_preferences(db, whatsapp_jid: str) -> ConversationPreferences | None:
    """Get preferences by JID (handles WhatsApp and Telegram identifiers)."""
    if is_telegram_jid(whatsapp_jid):
        user = db.query(User).filter(User.telegram_jid == whatsapp_jid).first()
        if not user:
            user = db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
    else:
        user = db.query(User).filter(User.whatsapp_jid == whatsapp_jid).first()
    if not user:
        return None
    return get_or_create_preferences(db, str(user.id))


def get_or_create_core_memory(db, user_id: str) -> CoreMemory:
    """Get existing core memory or create empty one."""
    mem = db.query(CoreMemory).filter(CoreMemory.user_id == user_id).first()
    if not mem:
        mem = CoreMemory(user_id=user_id, content="")
        db.add(mem)
        db.commit()
        db.refresh(mem)
        logger.info(f"Created empty core memory for user {user_id}")
    return mem


# --- Legacy bot_prompt (unread; see BotPrompt) ---


def custom_legacy_prompt_rows(db) -> list[BotPrompt]:
    """``bot_prompt`` rows holding text: text nothing applies any more."""
    return [row for row in db.query(BotPrompt).all() if (row.content or "").strip()]


# --- Prompt section overrides (agent/prompt.py) ---


def get_prompt_overrides(db) -> dict[str, BotPromptOverride]:
    """Every stored prompt override, by key."""
    return {row.key: row for row in db.query(BotPromptOverride).all()}


def set_prompt_override(db, key: str, content: str, base_hash: str) -> BotPromptOverride:
    """Upsert the override of ``key``, based on the code default hashed as ``base_hash``."""
    now = datetime.utcnow()
    stmt = pg_insert(BotPromptOverride).values(
        key=key, content=content, base_hash=base_hash, created_at=now, updated_at=now
    )
    # One statement, so two first saves of the same key can't race into an IntegrityError.
    stmt = stmt.on_conflict_do_update(
        index_elements=[BotPromptOverride.key],
        set_={"content": content, "base_hash": base_hash, "updated_at": now},
    )
    db.execute(stmt)
    db.commit()
    return db.get(BotPromptOverride, key, populate_existing=True)


def delete_prompt_override(db, key: str) -> bool:
    """Delete the override of ``key``; True when one existed."""
    deleted = db.query(BotPromptOverride).filter(BotPromptOverride.key == key).delete()
    db.commit()
    return bool(deleted)


def get_core_memory(db, user_id: str) -> CoreMemory | None:
    """The chat's core memory, without creating one (instructions and previews read only)."""
    return db.query(CoreMemory).filter(CoreMemory.user_id == user_id).first()


# --- Runtime settings overlay ---


def get_setting_overrides(db) -> dict[str, str]:
    """Return all runtime-setting overrides as {key: json_value_string}."""
    return {row.key: row.value for row in db.query(RuntimeSetting).all()}


def set_setting_overrides_batch(db, mapping: dict[str, str]) -> None:
    """Upsert several runtime-setting overrides without committing.

    The caller commits once after the loop, so a mid-batch failure rolls back
    the whole transaction (not just the failing row). Use this for /admin
    multi-key PATCH writes.
    """
    for key, value in mapping.items():
        row = db.query(RuntimeSetting).filter(RuntimeSetting.key == key).first()
        if row is None:
            row = RuntimeSetting(key=key, value=value)
            db.add(row)
        else:
            row.value = value


def set_setting_override(db, key: str, value) -> None:
    """Upsert one runtime-setting override without committing.

    ``value`` is stored as JSON text (also a string, quoted); the reader always
    ``json.loads`` it. The caller commits, as with ``set_setting_overrides_batch``.
    """
    raw = json.dumps(value)
    row = db.query(RuntimeSetting).filter(RuntimeSetting.key == key).first()
    if row is None:
        db.add(RuntimeSetting(key=key, value=raw))
    else:
        row.value = raw


def delete_setting_override(db, key: str) -> bool:
    """Delete an override. Returns True if a row was removed."""
    deleted = db.query(RuntimeSetting).filter(RuntimeSetting.key == key).delete()
    db.commit()
    return bool(deleted)
