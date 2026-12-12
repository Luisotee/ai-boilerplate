import logging
import os
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .broadcast_pacing import (
    MAX_BATCH_PAUSE_SECONDS,
    MAX_BATCH_SIZE,
    MAX_DAILY_LIMIT,
    MAX_DELAY_SECONDS,
    parse_send_window,
    parse_timezone,
)


def get_env_files() -> tuple[Path, ...]:
    """Return env files: root .env first, then local .env.local for overrides."""
    current = Path(__file__).resolve()
    for parent in current.parents:
        if (parent / "docker-compose.yml").exists():
            root_env = parent / ".env"
            break
    else:
        root_env = Path.cwd() / ".env"

    local_env = Path(__file__).resolve().parent.parent.parent.parent / ".env.local"

    files = [f for f in [root_env, local_env] if f.exists()]
    return tuple(files) if files else (".env",)


class Settings(BaseSettings):
    # Required
    database_url: str
    gemini_api_key: str
    # Gemini: the fallback when DEEPSEEK_API_KEY is set, otherwise the only model.
    # Overridable at runtime via /admin.
    gemini_model: str = "gemini-3.1-flash-lite"

    # DeepSeek primary model (optional — when set, the agent runs DeepSeek first and
    # falls back to Gemini via FallbackModel; when unset, it runs on Gemini alone)
    deepseek_api_key: str | None = None
    deepseek_model: str = "deepseek-flash"
    # httpx read timeout (max gap between bytes) AND the wall-clock limit on
    # receiving the first chunk (agent/model_chain.py GuardedModel) — NOT a cap on
    # the whole reply. Short so a hung DeepSeek rolls over to Gemini.
    deepseek_timeout_seconds: float = Field(30, gt=0)

    # API Authentication
    ai_api_key: str  # Required — app fails to start if not set
    whatsapp_api_key: str  # Required — used to authenticate calls to WhatsApp client
    whatsapp_cloud_api_key: str | None = None  # Falls back to whatsapp_api_key
    telegram_api_key: str | None = None  # Falls back to whatsapp_api_key

    # Optional with defaults
    groq_api_key: str | None = None
    log_level: str = "INFO"

    # User Whitelist
    # Comma-separated entries, each matched as either a phone number or a
    # verbatim chat id (group JID, @lid, tg:<chat_id>). Empty = all allowed.
    whitelist_phones: str = ""
    # How a GROUP gets in scope when the whitelist is set (shared with the TS
    # clients via the root .env):
    #   jid        - the group's own chat id must be listed (historical behaviour)
    #   membership - the chat client decides (Baileys: the group has a
    #                whitelisted member; Telegram: any group), and replies only
    #                to whitelisted senders. This API then admits every group
    #                JID, because it cannot see group membership.
    group_gating: Literal["jid", "membership"] = "jid"

    # At-rest encryption for chat text (conversation_messages.content plus the
    # verbatim chat copies in bug_reports). Comma-separated ``kid:base64`` list
    # (each base64 is a 32-byte Fernet key); the first encrypts new rows.
    # Empty = store plaintext (first write logs a warning). Changing needs a restart.
    message_encryption_keys: str = ""

    # CORS
    cors_origins: str = ""  # Comma-separated allowed origins
    # Swagger UI, ReDoc and openapi.json answer without a key, so they are opt-in.
    api_docs_enabled: bool = False

    # Rate Limiting
    rate_limit_global: int = 30  # requests per minute
    rate_limit_expensive: int = 5  # requests per minute for expensive ops

    # OpenAI-compatible /v1 API (routes/openai_compat.py): the model id
    # GET /v1/models lists and every completion echoes back.
    openai_api_model_id: str = "ai-agent"

    # Redis
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: str | None = None

    # Instance name (the root .env's SERVICE_NAME, also used by Compose). It
    # prefixes Redis keys that must not clash when several bots share a Redis.
    service_name: str = "aiagent"

    # Plugin selector: "" keeps this repo standalone (the shared core only). A
    # name N loads the package `bot_N` (bots/N/src/bot_N in a checkout), whose
    # plugin.py fills the hooks in ai_api.plugins. See docs/plugins.md.
    bot: str = ""

    # Language of the bot's own user-facing strings: "en" or "pt-BR". Chosen
    # once at import; see ai_api/locale.py. Unknown values fall back to "en".
    bot_locale: str = "en"

    # Queue
    # TTL (seconds) of job metadata in Redis. Keeps its legacy ARQ_KEEP_RESULT
    # env name from the retired arq worker so existing overrides still apply.
    arq_keep_result: int = 3600
    queue_chunk_ttl: int = 3600
    queue_per_user_max_jobs: int = 1
    # The clients' polling budget for one reply (root .env POLL_MAX_DURATION_MS,
    # shared with them). A job that finishes after it is delivered by push.
    poll_max_duration_ms: int = 120000
    # A chat job older than this when the worker gets to it is not run; the
    # user gets a short "send it again" notice instead (an outage backlog).
    chat_job_max_age_seconds: int = 3600
    # Burst merging: after a user's first pending message the worker waits for
    # this much quiet (ms) and answers everything that arrived in one run.
    # 0 disables it. The Telegram client uses the same value for albums.
    chat_burst_quiet_ms: int = 2000
    # ...but never waits longer than this in total (ms) for a burst to end.
    chat_burst_max_wait_ms: int = 8000

    # Agent loop cap: model requests in one run (tool round-trips + the answer).
    # Pydantic AI's own default is 50, each request carrying every tool schema.
    agent_request_limit: int = 10

    # History
    history_limit_private: int = 20
    history_limit_group: int = 30
    # The injected history starts at a fixed message and moves forward in
    # steps of this many messages (database.stepped_window_start), so its
    # prefix repeats across runs and the provider's prompt cache can serve it.
    # 1 (or 0) = the plain sliding window of exactly the limit. Off by default:
    # on Gemini (implicit cache) a 10-step window measured no cache gain and
    # ~6% more input tokens; it targets DeepSeek's prefix cache.
    history_window_step: int = 1
    # Replay the tool calls behind earlier replies in the history, and store
    # them with new ones (agent/tool_trace.py). Hot: runtime_config REGISTRY.
    history_tool_results: bool = True
    # How the bot's own lines are labelled in transcripts the agent reads back
    # (get_chat_history). Overridable at runtime via /admin.
    bot_name: str = "Assistant"

    # Shared-group tools (get_group_context / send_group_message): let a user,
    # in a PRIVATE chat, read and post into groups they share with the bot.
    # Off by default: it moves group transcripts into private-chat model
    # context (and so to the LLM provider in a new context) and lets the bot
    # post into groups on a member's behalf. Overridable at runtime via /admin.
    shared_group_tools_enabled: bool = False

    # Group topics (rag/group_topics.py, run by the stream worker): summarise each
    # group's finished stretches of chat into {subject, summary} topics that
    # search_conversation_history searches first in that group. Off by default:
    # it sends every group message, mentioned or not, to the chat model
    # (DeepSeek too when DEEPSEEK_API_KEY is set). Enabled is hot via /admin;
    # the interval is read once at worker start.
    group_topics_enabled: bool = False
    group_topics_interval_minutes: int = Field(60, ge=5)

    # Bug reports (services/bug_reports.py, /admin/bug-reports): the report_bug
    # agent tool plus automatic reports from model errors, crashed chat jobs and
    # failed PDFs. Each report copies the chat's last messages for the operator.
    # Both overridable at runtime via /admin.
    bug_reports_enabled: bool = True
    bug_reports_per_user_per_hour: int = 5

    # Broadcasts (POST /admin/broadcasts, sent by the stream worker). All hot via
    # /admin. The Baileys pacing is the anti-ban layer: a bulk send to every chat
    # the account ever talked to is exactly what WhatsApp's spam detection looks
    # for, so it is deliberately slow, jittered, capped and confined to daytime.
    broadcast_footer: str = (
        "_Don't want these updates? Just ask me to stop them, or send /broadcast off._"
    )
    # Extra footer line on scheduled sends (Envios programados); {number} (or the
    # pt-BR {numero}) is replaced by the send's number.
    scheduled_send_footer: str = "_To stop only this message, send /broadcast off {number}._"
    broadcast_min_delay_seconds: int = Field(20, ge=0, le=MAX_DELAY_SECONDS)
    broadcast_max_delay_seconds: int = Field(60, ge=0, le=MAX_DELAY_SECONDS)
    broadcast_batch_size: int = Field(15, ge=1, le=MAX_BATCH_SIZE)
    broadcast_batch_pause_seconds: int = Field(600, ge=0, le=MAX_BATCH_PAUSE_SECONDS)
    # Baileys messages per rolling 24h, across all broadcasts. 0 = no cap.
    broadcast_daily_limit: int = Field(150, ge=0, le=MAX_DAILY_LIMIT)
    # "HH:MM-HH:MM" in broadcast_timezone (may wrap midnight); empty = any time.
    broadcast_send_window: str = "09:00-21:00"
    broadcast_timezone: str = "UTC"

    # Bot time zone: what "every day at 9:00" means for scheduled tasks
    # (services/schedule.py). Empty = broadcast_timezone. Never the server's.
    bot_timezone: str = ""

    # Scheduled tasks and reminders (manage_scheduled_tasks tool, fired by the
    # stream worker's scheduler). All hot via /admin.
    scheduled_tasks_enabled: bool = True
    scheduled_tasks_max_per_chat: int = Field(10, ge=1, le=1000)
    scheduled_tasks_min_interval_minutes: int = Field(60, ge=1, le=10080)
    scheduled_tasks_max_runs_per_day: int = Field(24, ge=1, le=1000)
    # 0 disables the check.
    scheduled_task_max_agent_failures: int = Field(0, ge=0, le=100)

    # Token Management
    max_context_tokens: int = 50000
    min_recent_messages: int = 5

    # Semantic Search
    semantic_search_limit: int = 5
    semantic_similarity_threshold: float = 0.7
    semantic_context_window: int = 3

    # Knowledge Base
    kb_upload_dir: str = "/tmp/knowledge_base"
    kb_max_file_size_mb: int = 50
    kb_max_batch_size_mb: int = 500
    # Largest request body accepted before parsing, in MB. Sits above a full
    # Telegram album (10 images capped at 10 MB, base64) and a chat PDF, and
    # keeps the JSON/multipart parsers from buffering an unbounded body.
    # Knowledge-base uploads use KB_MAX_BATCH_SIZE_MB instead (body_limit.py).
    request_body_limit_mb: int = Field(192, ge=1)
    # Chat PDFs (conversation-scoped only; the KB never uses these). Largest PDF
    # a chat may send, in MB: the chat clients read it too (CHAT_PDF_MAX_MB) and
    # refuse a bigger file before sending it, the AI API refuses it again. Lower
    # than KB_MAX_FILE_SIZE_MB because the file travels as base64 JSON.
    chat_pdf_max_mb: int = Field(20, ge=1)
    # Stand-in parser (pdftotext, no credits) for chat PDFs LlamaParse cannot or
    # should not read; the five below are hot (runtime_config REGISTRY).
    chat_pdf_standin_enabled: bool = True
    chat_pdf_llamaparse_max_pages: int = Field(30, ge=1)
    chat_pdf_llamaparse_max_mb: int = Field(20, ge=1)
    chat_pdf_standin_max_pages: int = Field(100, ge=1)
    chat_pdf_standin_max_chars: int = Field(400_000, ge=1000)
    kb_search_limit: int = 5
    kb_similarity_threshold: float = 0.7
    kb_max_chunk_tokens: int = 512
    # Postgres text-search language for the KB keyword search (a built-in config
    # such as portuguese, english, spanish, or simple). Baked into the stored
    # knowledge_base_chunks.content_tsv column through the `kb_stem` / `kb_fold`
    # configs when they are first created, so it is env-only: switching later is
    # a manual step (packages/ai-api/docs/media-and-kb.md).
    kb_text_search_language: str = Field("portuguese", pattern=r"^[a-z_]+$")

    # PDF Processing Queue (stream:pdf_processing, consumed by the stream worker)
    # Max PDFs parsed at once PER WORKER PROCESS. Each Docling parse can take
    # 1-2 GB of RAM, so keep this low on small hosts (the worker container is
    # capped at 2G by default). LlamaParse runs in the cloud and is cheap locally.
    kb_max_concurrent_processing: int = Field(2, ge=1)
    # Retries after a retriable failure (timeouts, network, HTTP 429/5xx), and
    # re-deliveries of a job whose worker died mid-parse. 0 disables retrying.
    kb_max_pdf_retries: int = Field(3, ge=0)
    # Exponential backoff base: delay = base * 4**attempt (30s, 120s, 480s).
    kb_retry_base_delay_seconds: int = Field(30, ge=0)

    # PDF Processing Timeouts
    # Outer wrapper for the entire pipeline. Must be > llamaparse_timeout_seconds
    # so the inner parser timeout produces its user-friendly error first.
    kb_processing_timeout_seconds: int = 360
    # Local Docling parsing timeout. Accepts the legacy KB_DOCLING_TIMEOUT_SECONDS
    # env name with a one-time deprecation warning.
    kb_parse_timeout_seconds: int = Field(
        default=180,
        validation_alias=AliasChoices("kb_parse_timeout_seconds", "kb_docling_timeout_seconds"),
    )
    kb_embedding_timeout_seconds: int = 10  # Max time per embedding API call (10 seconds)
    kb_embedding_batch_timeout_seconds: int = 240  # Max time for all embeddings (4 minutes)

    # PDF Parser Selection
    # auto: prefer LlamaParse when LLAMA_CLOUD_API_KEY is set, fall back to Docling
    # llamaparse: always use LlamaParse (no fallback)
    # docling: always use Docling (requires `uv sync --extra docling`)
    pdf_parser: Literal["auto", "llamaparse", "docling"] = "auto"

    # LlamaParse (hosted PDF parser — https://cloud.llamaindex.ai)
    llama_cloud_api_key: str | None = None
    # Custom LlamaCloud base URL (e.g. https://api.cloud.eu.llamaindex.ai for an EU
    # account). Empty uses the SDK's default (US) endpoint.
    llama_cloud_base_url: str | None = None
    llamaparse_tier: Literal["fast", "cost_effective", "agentic", "agentic_plus"] = "cost_effective"
    llamaparse_timeout_seconds: int = 240
    # Credits KB uploads may not take the LlamaCloud balance below (0 = only refuse a PDF
    # that does not fit). Applies only when LlamaParse is the parser that will run.
    llama_credits_reserve: int = Field(0, ge=0)
    # Minutes a KB PDF waits, unparsed, for LlamaParse credits before the worker re-checks
    kb_credit_hold_minutes: int = Field(30, ge=1)

    # Conversation-scoped documents
    conversation_pdf_ttl_hours: int = 24
    cleanup_interval_minutes: int = 15

    # Core Memory
    core_memory_max_length: int = 2000  # Max characters for the entire core memory document

    # Speech-to-Text
    # Provider selection: auto | groq | whisper
    #   auto    - prefer Groq when GROQ_API_KEY is set; fall back to self-hosted
    #             Whisper (WHISPER_BASE_URL) on recoverable errors. Also uses
    #             self-hosted alone when only WHISPER_BASE_URL is set.
    #   groq    - always use Groq (no fallback)
    #   whisper - always use self-hosted Whisper (no fallback)
    stt_provider: Literal["auto", "groq", "whisper"] = "auto"
    # Groq-specific Whisper model. Paired with `whisper_model` (self-hosted) for symmetry.
    groq_stt_model: str = "whisper-large-v3"
    stt_max_file_size_mb: int = 25
    stt_supported_formats: str = "mp3,mp4,mpeg,mpga,m4a,wav,webm,ogg,flac"

    # Self-hosted Whisper (optional; opt-in via `docker compose --profile whisper up -d`)
    # Any server exposing OpenAI-compatible POST /v1/audio/transcriptions works.
    # Default container: ghcr.io/speaches-ai/speaches:latest-cpu
    whisper_base_url: str | None = None
    whisper_model: str = "Systran/faster-distil-whisper-large-v3"
    whisper_timeout_seconds: int = 120

    # Text-to-Speech
    tts_model: str = "gemini-2.5-flash-preview-tts"
    tts_default_voice: str = "Kore"
    # Default for a chat created from now on; existing chats keep their choice.
    tts_default_enabled: bool = False
    tts_max_text_length: int = 5000

    # Chat Clients
    whatsapp_client_url: str = "http://localhost:3001"
    whatsapp_cloud_client_url: str = "http://localhost:3002"
    telegram_client_url: str = "http://localhost:3003"
    whatsapp_client_timeout: int = 30

    # External APIs
    jina_api_key: str | None = None  # Optional, for higher rate limits (500 vs 20 RPM)

    # Database Connection Pooling
    db_pool_size: int = 20
    db_max_overflow: int = 10
    db_pool_timeout: int = 30
    db_pool_recycle: int = 3600
    db_pool_pre_ping: bool = True
    db_echo_pool: bool = False

    # Observability — Logfire is disabled entirely unless a write token is set.
    # Read once at startup by instrument.py; changing them needs a restart.
    logfire_token: str | None = None
    logfire_environment: str = "development"

    # Observability — Sentry is opt-in via its DSN; Prometheus /metrics is off by
    # default. Both are read once at startup, so changing them needs a restart.
    sentry_dsn_python: str | None = None
    sentry_environment: str = "production"
    sentry_traces_sample_rate: float = Field(0.0, ge=0.0, le=1.0)
    metrics_enabled: bool = False

    model_config = SettingsConfigDict(
        env_file=get_env_files(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    @model_validator(mode="after")
    def _check_timeout_ordering(self) -> "Settings":
        if self.llamaparse_timeout_seconds >= self.kb_processing_timeout_seconds:
            raise ValueError(
                "LLAMAPARSE_TIMEOUT_SECONDS must be strictly less than "
                "KB_PROCESSING_TIMEOUT_SECONDS so the inner parser timeout fires "
                "before the outer wrapper. Got "
                f"llamaparse={self.llamaparse_timeout_seconds}, "
                f"processing={self.kb_processing_timeout_seconds}."
            )
        if "KB_DOCLING_TIMEOUT_SECONDS" in os.environ:
            logging.getLogger("ai-api").warning(
                "KB_DOCLING_TIMEOUT_SECONDS is deprecated; rename to "
                "KB_PARSE_TIMEOUT_SECONDS. The legacy name still works for now."
            )
        return self

    @model_validator(mode="after")
    def _check_stt_provider_config(self) -> "Settings":
        if self.stt_provider == "groq" and not self.groq_api_key:
            raise ValueError(
                "STT_PROVIDER=groq but GROQ_API_KEY is not set. Set the key or "
                "use STT_PROVIDER=auto (falls back) or STT_PROVIDER=whisper."
            )
        if self.stt_provider == "whisper" and not self.whisper_base_url:
            raise ValueError(
                "STT_PROVIDER=whisper but WHISPER_BASE_URL is not set. Start the "
                "self-hosted container (`docker compose --profile whisper up -d`) "
                "and set WHISPER_BASE_URL."
            )
        return self

    @model_validator(mode="after")
    def _check_broadcast_pacing(self) -> "Settings":
        # The worker would otherwise meet a typo only at send time, log it and
        # send at ANY hour — silently weakening the Baileys anti-ban pacing.
        # PATCH /admin/settings validates overrides the same way.
        parse_send_window(self.broadcast_send_window)
        parse_timezone(self.broadcast_timezone)
        if self.bot_timezone:
            parse_timezone(self.bot_timezone)
        if len(self.broadcast_footer) > 500:
            raise ValueError("BROADCAST_FOOTER is too long (max 500 characters)")
        if len(self.scheduled_send_footer) > 500:
            raise ValueError("SCHEDULED_SEND_FOOTER is too long (max 500 characters)")
        if self.broadcast_min_delay_seconds > self.broadcast_max_delay_seconds:
            raise ValueError(
                "BROADCAST_MIN_DELAY_SECONDS must not exceed BROADCAST_MAX_DELAY_SECONDS"
            )
        return self

    @model_validator(mode="after")
    def _check_message_encryption_keys(self) -> "Settings":
        # A typo'd key must fail fast at startup, not silently store plaintext
        # (every write would skip encryption while the operator believes it is on).
        raw = (self.message_encryption_keys or "").strip()
        if not raw:
            return self
        from .message_crypto import parse_entry_strict

        seen: set[str] = set()
        for entry in raw.split(","):
            if not entry.strip():
                continue
            try:
                kid, _ = parse_entry_strict(entry)
            except ValueError as exc:
                raise ValueError(f"MESSAGE_ENCRYPTION_KEYS: {exc}") from exc
            if kid in seen:
                raise ValueError(
                    f"MESSAGE_ENCRYPTION_KEYS reuses kid {kid!r}: give the new key "
                    "a new kid, otherwise new rows decrypt with the wrong key."
                )
            seen.add(kid)
        # All-blank (e.g. " , ") counts as unset, like elsewhere in this file.
        return self


settings = Settings()


def get_whatsapp_client_url(client_id: str | None) -> str:
    """Resolve client_id to a pre-configured chat client URL."""
    if client_id == "cloud":
        return settings.whatsapp_cloud_client_url
    if client_id == "telegram":
        return settings.telegram_client_url
    return settings.whatsapp_client_url


def get_whatsapp_api_key(client_id: str | None) -> str:
    """Resolve client_id to the appropriate chat client API key."""
    if client_id == "cloud" and settings.whatsapp_cloud_api_key:
        return settings.whatsapp_cloud_api_key
    if client_id == "telegram" and settings.telegram_api_key:
        return settings.telegram_api_key
    return settings.whatsapp_api_key
