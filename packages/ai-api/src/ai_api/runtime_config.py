"""Runtime-overridable settings layer.

A curated subset of settings can be overridden at runtime via the
``runtime_settings`` DB table (written through the ``/admin`` API). Behavioural
code reads these through ``runtime_config.get(key)``, which returns the DB
override when one exists and the key is *hot*, otherwise the env/default value
from :data:`config.settings`.

Overrides are cached in-process for ``_CACHE_TTL_SECONDS`` to bound DB reads.
The cache is busted immediately after a write in the same process (via
``invalidate()``); other processes (e.g. the stream worker) pick up changes
within the TTL.

The :data:`REGISTRY` is the single source of truth for what the dashboard sees
and what may be overridden. Settings marked ``hot=False`` are read once at
startup (connection pools, middleware, background loops) and are exposed
read-only so the dashboard can show them with a "needs restart" tag.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal

from pydantic_settings import BaseSettings

from .broadcast_pacing import SETTING_MAXIMA
from .config import settings
from .logger import logger

SettingType = Literal["str", "int", "float", "bool"]

_CACHE_TTL_SECONDS = 10.0


@dataclass(frozen=True)
class SettingSpec:
    """Declarative description of a configurable setting."""

    key: str
    type: SettingType
    hot: bool
    category: str
    description: str
    choices: tuple[str, ...] | None = None
    secret: bool = False
    #: Inclusive bounds for numeric settings; a value outside them is rejected.
    minimum: float | None = None
    maximum: float | None = None


# NOTE: only settings whose consumption site actually reads through
# ``runtime_config.get()`` may be marked ``hot=True`` — otherwise the dashboard
# would advertise an override that silently never applies.
#
# A mutable list so a plugin (ai_api.plugins) can append its own specs in place;
# code that imported ``REGISTRY`` keeps seeing additions.
REGISTRY: list[SettingSpec] = [
    # --- Hot: access control ---
    SettingSpec(
        "whitelist_phones",
        "str",
        True,
        "access",
        "Comma-separated allowed entries, each matched as either a phone number "
        "(4915755945319, +49 157 5594 5319, 4915755945319@s.whatsapp.net) or a "
        "verbatim chat id (120363...@g.us, ...@lid, tg:123). Empty = all allowed.",
    ),
    SettingSpec(
        "group_gating",
        "str",
        False,
        "access",
        "How a group gets in scope when the whitelist is set: 'jid' = the group's "
        "own id must be listed; 'membership' = the chat client decides (Baileys: "
        "the group has a whitelisted member; Telegram: any group) and only "
        "whitelisted senders get replies. Shared with the TS clients; restart all.",
        choices=("jid", "membership"),
    ),
    # --- Hot: conversation behaviour ---
    SettingSpec(
        "history_limit_private",
        "int",
        True,
        "conversation",
        "Number of history messages loaded for private chats.",
    ),
    SettingSpec(
        "history_limit_group",
        "int",
        True,
        "conversation",
        "Number of history messages loaded for group chats.",
    ),
    SettingSpec(
        "bot_name",
        "str",
        True,
        "conversation",
        "Label for the bot's own messages in transcripts the agent reads back (get_chat_history).",
    ),
    SettingSpec(
        "shared_group_tools_enabled",
        "bool",
        True,
        "conversation",
        "Let users, in a private chat, read (get_group_context) and post into "
        "(send_group_message) groups they share with the bot. Sends group "
        "transcripts to the LLM provider in private-chat context. Baileys and "
        "Telegram only.",
    ),
    SettingSpec(
        "history_tool_results",
        "bool",
        True,
        "conversation",
        "Replay the tool calls behind the bot's earlier replies in the injected history "
        "(results only for arithmetic, unit conversion and weather; other tools by name "
        "only) and store them with new replies. Off: history is dated text only.",
    ),
    SettingSpec(
        "bug_reports_enabled",
        "bool",
        True,
        "conversation",
        "Bug reports: the report_bug agent tool and automatic reports from model "
        "errors, crashed chat jobs and failed PDFs (read via /admin/bug-reports). "
        "Each report keeps a copy of the chat's last messages.",
    ),
    SettingSpec(
        "bug_reports_per_user_per_hour",
        "int",
        True,
        "conversation",
        "Maximum bug reports the agent may file per chat per hour (at least 1; "
        "turn reports off with bug_reports_enabled).",
    ),
    SettingSpec(
        "bot_timezone",
        "str",
        True,
        "conversation",
        "IANA time zone the bot's scheduled tasks use and the dates it reads in chat "
        "history (e.g. America/Rio_Branco). Empty = broadcast_timezone. For scheduled "
        "tasks it applies to those created after the change.",
    ),
    SettingSpec(
        "scheduled_tasks_enabled",
        "bool",
        True,
        "conversation",
        "Reminders and scheduled agent runs: the manage_scheduled_tasks tool and "
        "the worker's scheduler. Off: nothing fires. Back on: a slot that fell due "
        "meanwhile fires only within its catch-up window (2 min-2 h; a one-shot up "
        "to 2 h late); older slots are recorded as missed, and a missed one-shot "
        "is disabled.",
    ),
    SettingSpec(
        "scheduled_tasks_max_per_chat",
        "int",
        True,
        "conversation",
        "Most active scheduled tasks one chat may have.",
    ),
    SettingSpec(
        "scheduled_tasks_min_interval_minutes",
        "int",
        True,
        "conversation",
        "Shortest gap allowed between two runs of a recurring scheduled task.",
    ),
    SettingSpec(
        "scheduled_tasks_max_runs_per_day",
        "int",
        True,
        "conversation",
        "Most scheduled messages one chat may receive per rolling 24h; later runs are skipped.",
    ),
    SettingSpec(
        "core_memory_max_length",
        "int",
        True,
        "memory",
        "Maximum characters for the per-user core-memory document.",
    ),
    # --- Hot: semantic / knowledge-base search ---
    SettingSpec(
        "semantic_search_limit",
        "int",
        True,
        "search",
        "Number of past messages returned by conversation search.",
    ),
    SettingSpec(
        "semantic_similarity_threshold",
        "float",
        True,
        "search",
        "Cosine-similarity cutoff for conversation search (0-1).",
    ),
    SettingSpec(
        "semantic_context_window",
        "int",
        True,
        "search",
        "Messages of context returned around each semantic match.",
    ),
    SettingSpec(
        "group_topics_enabled",
        "bool",
        True,
        "search",
        "Summarise group chats into topics (stream worker, about one cheap model "
        "call per finished conversation) that conversation search uses first in "
        "groups. Sends every group message, mentioned or not, to the chat model.",
    ),
    SettingSpec(
        "kb_search_limit",
        "int",
        True,
        "knowledge_base",
        "Number of chunks returned by knowledge-base search.",
    ),
    SettingSpec(
        "kb_similarity_threshold",
        "float",
        True,
        "knowledge_base",
        "Cosine-similarity cutoff for knowledge-base search (0-1).",
    ),
    # --- Hot: PDF parsing ---
    SettingSpec(
        "pdf_parser",
        "str",
        True,
        "knowledge_base",
        "PDF parser to use.",
        choices=("auto", "llamaparse", "docling"),
    ),
    SettingSpec(
        "llamaparse_tier",
        "str",
        True,
        "knowledge_base",
        "LlamaParse quality/cost tier.",
        choices=("fast", "cost_effective", "agentic", "agentic_plus"),
    ),
    SettingSpec(
        "llamaparse_timeout_seconds",
        "int",
        True,
        "knowledge_base",
        "Per-parse LlamaParse timeout (must stay below kb_processing_timeout_seconds).",
    ),
    SettingSpec(
        "llama_credits_reserve",
        "int",
        True,
        "knowledge_base",
        "LlamaParse credits KB uploads may not take the balance below; the last ones "
        "stay for chat PDFs and sibling bots (0 = only refuse what does not fit).",
    ),
    SettingSpec(
        "conversation_pdf_ttl_hours",
        "int",
        True,
        "knowledge_base",
        "Hours a conversation-scoped PDF is retained before cleanup.",
    ),
    SettingSpec(
        "chat_pdf_standin_enabled",
        "bool",
        True,
        "knowledge_base",
        "Chat PDFs only: when LlamaParse is the parser that would run, read a PDF it "
        "cannot or should not read (too big, or LlamaParse failing / out of credits) "
        "with the free local pdftotext instead. Text layer only, first pages only. "
        "Never used for the knowledge base or with PDF_PARSER=docling.",
    ),
    SettingSpec(
        "chat_pdf_llamaparse_max_pages",
        "int",
        True,
        "knowledge_base",
        "Chat PDFs with more pages than this skip LlamaParse (no credits spent) and "
        "go to the local stand-in reader.",
    ),
    SettingSpec(
        "chat_pdf_llamaparse_max_mb",
        "int",
        True,
        "knowledge_base",
        "Chat PDFs bigger than this many MB skip LlamaParse and go to the local stand-in reader.",
    ),
    SettingSpec(
        "chat_pdf_standin_max_pages",
        "int",
        True,
        "knowledge_base",
        "Most pages the local stand-in reader takes from a chat PDF (the first ones).",
    ),
    SettingSpec(
        "chat_pdf_standin_max_chars",
        "int",
        True,
        "knowledge_base",
        "Most characters the local stand-in reader keeps from a chat PDF, cut at a page boundary.",
    ),
    # --- Hot: model ---
    SettingSpec(
        "gemini_model",
        "str",
        True,
        "model",
        "Gemini model name (e.g. gemini-3.5-flash-lite) — the fallback when "
        "DEEPSEEK_API_KEY is set, otherwise the only model. Runs at thinking "
        "level medium; free-form string, so the named model must accept it. "
        "Takes effect on the next message (≤ ~10s in the stream worker).",
    ),
    SettingSpec(
        "deepseek_model",
        "str",
        True,
        "model",
        "DeepSeek primary model name (e.g. deepseek-flash), used only when "
        "DEEPSEEK_API_KEY is set. deepseek-v4-pro takes no image input — image "
        "messages would fail over to Gemini. Takes effect on the next message.",
    ),
    SettingSpec(
        "deepseek_timeout_seconds",
        "float",
        False,
        "model",
        "Seconds DeepSeek may take to start answering (and max gap between chunks) "
        "before falling back to Gemini (applied at startup).",
    ),
    # --- Hot: speech ---
    SettingSpec(
        "stt_provider",
        "str",
        True,
        "speech",
        "Speech-to-text backend.",
        choices=("auto", "groq", "whisper"),
    ),
    SettingSpec("groq_stt_model", "str", True, "speech", "Groq Whisper model name."),
    SettingSpec(
        "whisper_base_url",
        "str",
        True,
        "speech",
        "Self-hosted Whisper base URL (empty disables self-hosted).",
    ),
    SettingSpec("whisper_model", "str", True, "speech", "Self-hosted Whisper model name."),
    SettingSpec(
        "tts_default_enabled",
        "bool",
        True,
        "speech",
        "Whether a chat created from now on starts with text-to-speech replies enabled. "
        "Existing chats keep their choice.",
    ),
    SettingSpec("tts_default_voice", "str", True, "speech", "Default Gemini TTS voice."),
    SettingSpec("tts_model", "str", True, "speech", "Gemini TTS model name."),
    SettingSpec(
        "tts_max_text_length",
        "int",
        True,
        "speech",
        "Maximum characters accepted for TTS synthesis.",
    ),
    SettingSpec(
        "scheduled_task_max_agent_failures",
        "int",
        True,
        "scheduled",
        "Disable a scheduled task after this many consecutive agent failures "
        "(0 disables the check).",
        minimum=0,
        maximum=100,
    ),
    # --- Hot: broadcasts (read per send by streams/broadcast_consumer.py) ---
    SettingSpec(
        "broadcast_footer",
        "str",
        True,
        "broadcast",
        "Line appended to every broadcast, telling people how to opt out. "
        "Snapshotted when a broadcast is created. Empty = no footer.",
    ),
    SettingSpec(
        "scheduled_send_footer",
        "str",
        True,
        "broadcast",
        "Line appended after broadcast_footer on every scheduled send (Envios programados), "
        "telling people how to stop only that send. {number} becomes the send's number "
        "(/broadcast off <number>). Snapshotted per run. Empty = no extra line.",
    ),
    SettingSpec(
        "broadcast_min_delay_seconds",
        "int",
        True,
        "broadcast",
        "Baileys: minimum random pause between two broadcast messages.",
        minimum=0,
        maximum=SETTING_MAXIMA["broadcast_min_delay_seconds"],
    ),
    SettingSpec(
        "broadcast_max_delay_seconds",
        "int",
        True,
        "broadcast",
        "Baileys: maximum random pause between two broadcast messages.",
        minimum=0,
        maximum=SETTING_MAXIMA["broadcast_max_delay_seconds"],
    ),
    SettingSpec(
        "broadcast_batch_size",
        "int",
        True,
        "broadcast",
        "Baileys: messages sent before a longer batch pause.",
        minimum=0,
        maximum=SETTING_MAXIMA["broadcast_batch_size"],
    ),
    SettingSpec(
        "broadcast_batch_pause_seconds",
        "int",
        True,
        "broadcast",
        "Baileys: length of the pause after each batch (±30% jitter).",
        minimum=0,
        maximum=SETTING_MAXIMA["broadcast_batch_pause_seconds"],
    ),
    SettingSpec(
        "broadcast_daily_limit",
        "int",
        True,
        "broadcast",
        "Baileys: broadcast messages per rolling 24h across all broadcasts (0 = no cap). "
        "The broadcast waits, still running, when the cap is reached.",
        minimum=0,
        maximum=SETTING_MAXIMA["broadcast_daily_limit"],
    ),
    SettingSpec(
        "broadcast_send_window",
        "str",
        True,
        "broadcast",
        "Baileys: local time window for broadcast sends, 'HH:MM-HH:MM' (may wrap "
        "midnight). Empty = any time.",
    ),
    SettingSpec(
        "broadcast_timezone",
        "str",
        True,
        "broadcast",
        "IANA time zone for broadcast_send_window (e.g. America/Sao_Paulo).",
    ),
    # --- Display-only (read at startup → restart required) ---
    SettingSpec("log_level", "str", False, "runtime", "Log level (applied at startup)."),
    SettingSpec(
        "rate_limit_global",
        "int",
        False,
        "runtime",
        "Global rate limit, requests/minute (applied at startup).",
    ),
    SettingSpec(
        "rate_limit_expensive",
        "int",
        False,
        "runtime",
        "Expensive-endpoint rate limit, requests/minute (applied at startup).",
    ),
    SettingSpec(
        "cleanup_interval_minutes",
        "int",
        False,
        "runtime",
        "Expired-document cleanup interval (applied at startup).",
    ),
    SettingSpec(
        "cors_origins",
        "str",
        False,
        "runtime",
        "Comma-separated allowed CORS origins (applied at startup).",
    ),
    SettingSpec(
        "database_url",
        "str",
        False,
        "infra",
        "PostgreSQL connection string (applied at startup).",
        secret=True,
    ),
    SettingSpec(
        "kb_max_concurrent_processing",
        "int",
        False,
        "knowledge_base",
        "PDFs parsed at once per stream worker (read when the worker starts). "
        "Keep low with Docling: each parse can take 1-2 GB of RAM.",
    ),
    SettingSpec(
        "kb_max_pdf_retries",
        "int",
        False,
        "knowledge_base",
        "Retries for a PDF job after a timeout/network/429/5xx failure or a worker "
        "crash mid-parse (applied at startup).",
    ),
    SettingSpec(
        "kb_retry_base_delay_seconds",
        "int",
        False,
        "knowledge_base",
        "Base PDF retry backoff: base * 4**attempt seconds (applied at startup).",
    ),
    SettingSpec("redis_host", "str", False, "infra", "Redis host (applied at startup)."),
    SettingSpec("redis_port", "int", False, "infra", "Redis port (applied at startup)."),
    SettingSpec(
        "logfire_token",
        "str",
        False,
        "runtime",
        "Logfire write token; blank disables tracing (applied at startup).",
        secret=True,
    ),
    SettingSpec(
        "logfire_environment",
        "str",
        False,
        "runtime",
        "Logfire environment label (applied at startup).",
    ),
]

REGISTRY_BY_KEY: dict[str, SettingSpec] = {spec.key: spec for spec in REGISTRY}

#: Plugin setting sources, keyed by setting name: where a plugin key's env/default
#: value lives (a ``BaseSettings`` subclass, not the core ``Settings``). Only
#: plugin-registered keys appear here; the core keys fall back to ``settings``.
PLUGIN_SOURCES: dict[str, BaseSettings] = {}


def add_plugin_specs(specs: Iterable[SettingSpec], source: BaseSettings) -> None:
    """Append plugin settings to the live registry (raises on a duplicate key).

    The values default from ``source`` (a ``BaseSettings``) at :func:`get` time
    when no DB override exists, because they are not fields of the core
    ``Settings``. A key that already exists is a plugin bug, not a silent shadow.
    """
    for spec in specs:
        if spec.key in REGISTRY_BY_KEY:
            raise ValueError(f"plugin setting '{spec.key}' clashes with an existing setting")
        REGISTRY.append(spec)
        REGISTRY_BY_KEY[spec.key] = spec
        PLUGIN_SOURCES[spec.key] = source


def source_value(key: str) -> Any:
    """The env/default value for ``key``: a plugin's source, else core settings."""
    source = PLUGIN_SOURCES.get(key)
    if source is not None:
        return getattr(source, key)
    return getattr(settings, key)


def _check_bounds(spec: SettingSpec, value: int | float) -> int | float:
    """Reject a numeric override outside the spec's inclusive bounds."""
    if spec.minimum is not None and value < spec.minimum:
        raise ValueError(f"'{spec.key}' must be at least {spec.minimum:g}")
    if spec.maximum is not None and value > spec.maximum:
        raise ValueError(f"'{spec.key}' must be at most {spec.maximum:g}")
    return value


def coerce_value(spec: SettingSpec, value: Any) -> Any:
    """Validate and normalise an incoming override value for ``spec``.

    Raises ``ValueError`` with a human-readable message on type/choice mismatch.
    Note: ``bool`` is intentionally rejected for numeric specs (Python treats
    ``bool`` as ``int``), and ``int`` is accepted (and widened) for float specs.
    """
    if spec.type == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"'{spec.key}' must be a boolean")
        return value
    if spec.type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"'{spec.key}' must be an integer")
        return _check_bounds(spec, value)
    if spec.type == "float":
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError(f"'{spec.key}' must be a number")
        return _check_bounds(spec, float(value))
    # str
    if not isinstance(value, str):
        raise ValueError(f"'{spec.key}' must be a string")
    if spec.choices is not None and value not in spec.choices:
        raise ValueError(f"'{spec.key}' must be one of: {', '.join(spec.choices)}")
    return value


class RuntimeConfigUnavailable(RuntimeError):
    """A live setting could not be read and no earlier value is known.

    Raised by :meth:`_RuntimeConfig.get_strict` only. Callers must fail closed
    (deny, or answer 503) instead of treating the setting as its env default.
    """


class _RuntimeConfig:
    """Thread-safe, TTL-cached view of the runtime-settings overlay."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._overrides: dict[str, Any] = {}
        self._loaded_at: float = 0.0
        # False until the first successful read, so `get_strict` can tell "we
        # have never seen the table" from "_overrides is empty because the
        # overrides were cleared".
        self._ever_loaded = False
        self._refresh_failed = False

    def _refresh_locked(self) -> None:
        # Lazy import keeps this module free of a hard dependency on the ORM at
        # import time and avoids any import-ordering surprises.
        import json

        from .database import RuntimeSetting, SessionLocal

        overrides: dict[str, Any] = {}
        db = SessionLocal()
        try:
            for row in db.query(RuntimeSetting).all():
                spec = REGISTRY_BY_KEY.get(row.key)
                if spec is None or not spec.hot:
                    continue
                try:
                    overrides[row.key] = json.loads(row.value)
                except (ValueError, TypeError):
                    logger.warning("Ignoring malformed runtime override for '%s'", row.key)
        finally:
            db.close()
        self._overrides = overrides
        self._loaded_at = time.monotonic()
        self._ever_loaded = True
        self._refresh_failed = False

    def _ensure_fresh(self) -> None:
        if time.monotonic() - self._loaded_at < _CACHE_TTL_SECONDS:
            return
        with self._lock:
            if time.monotonic() - self._loaded_at < _CACHE_TTL_SECONDS:
                return
            try:
                self._refresh_locked()
            except Exception:
                # Never let a settings read break a request — fall back to the
                # last known overrides (or env defaults) and back off briefly.
                # On the first-ever refresh failure self._overrides is still {},
                # so the next ~_CACHE_TTL_SECONDS of reads serve env defaults
                # silently — intentional, to avoid stampeding the DB when it's
                # down. The TTL retry restores overrides once the DB recovers.
                # `get_strict` still sees the failure and refuses to serve a
                # permissive default for settings whose env value opens a gate.
                self._refresh_failed = True
                logger.error(
                    "Failed to refresh runtime settings; using last known values",
                    exc_info=True,
                )
                self._loaded_at = time.monotonic()

    def get(self, key: str) -> Any:
        """Return the effective value for ``key`` (override if hot+present, else env)."""
        spec = REGISTRY_BY_KEY.get(key)
        if spec is None or not spec.hot:
            return source_value(key)
        self._ensure_fresh()
        # Snapshot the dict once: _refresh_locked rebinds self._overrides
        # atomically, so a concurrent refresh must not be observed mid-read.
        overrides = self._overrides
        return overrides[key] if key in overrides else source_value(key)

    def get_strict(self, key: str) -> Any:
        """Like :meth:`get`, but raise when the first read failed.

        For a setting whose env default is the *permissive* one, serving that
        default after a failed read silently opens a gate the database override
        had closed: the whitelist is empty by default and only the DB override
        restricts access, so an empty answer is indistinguishable from "the
        operator disabled the whitelist". Callers then fail closed instead. Once
        any read has succeeded the last good snapshot is served, which is the
        restrictive direction for a non-empty whitelist.
        """
        spec = REGISTRY_BY_KEY.get(key)
        if spec is None or not spec.hot:
            return source_value(key)
        self._ensure_fresh()
        if self._refresh_failed and not self._ever_loaded:
            raise RuntimeConfigUnavailable(key)
        overrides = self._overrides
        return overrides[key] if key in overrides else source_value(key)

    def current_overrides(self) -> dict[str, Any]:
        """Return a copy of the currently cached (hot) overrides."""
        self._ensure_fresh()
        return dict(self._overrides)

    def invalidate(self) -> None:
        """Force the next read to reload overrides from the database."""
        with self._lock:
            self._loaded_at = 0.0


runtime_config = _RuntimeConfig()


SECRET_MASK = "********"


def display_value(spec: SettingSpec, value: Any) -> Any:
    """``value`` as /admin shows it: a secret is masked (``None`` when unset)."""
    if spec.secret:
        return SECRET_MASK if value else None
    return value
