"""Plugin hook API: how a bot package customises the shared core.

A bot lives in its own package ``bot_<name>`` (``bots/<name>/src/bot_<name>``)
and exports ``def setup(reg: Registry) -> None`` in ``plugin.py``. With
``BOT=<name>`` in the environment, :func:`load_plugin` imports that package,
lets it fill the hooks below, and keeps ``inject_core_memory`` the last
instructions hook. With ``BOT`` empty the core runs standalone and every hook
registry is simply empty.

The registries that core code imports by name (``runtime_config.REGISTRY``,
``prompt.PROMPT_SECTIONS``, the scheduled-run tool sets, ``tool_trace`` sets and
``effective_prompt._HOOK_HELPERS``) are mutated in place by the methods here so
``from x import NAME`` keeps seeing additions. The rest live on the active
:class:`Registry` and core call sites read them through the module-level
accessors at the end of this file.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import logging
import sys
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from pydantic_settings import BaseSettings
    from redis import Redis
    from sqlalchemy.orm import Session

    from .agent.core import AgentDeps
    from .agent.prompt import PromptSection
    from .database import User
    from .reply_media import JobMediaItem
    from .runtime_config import SettingSpec
    from .schemas import ChatRequest

logger = logging.getLogger(__name__)

#: Env state as it was before any ``Registry.defaults()`` ran. Pydantic's
#: ``__setattr__`` adds a key to ``model_fields_set`` and changes its value, so
#: without these snapshots a second plugin setting the same key would look like
#: an operator override.
_ENV_VALUES_AT_STARTUP: dict[str, Any] | None = None
_ENV_OVERRIDES_AT_STARTUP: frozenset[str] | None = None


# ---------------------------------------------------------------------------
# Value objects a hook passes in / gets back
# ---------------------------------------------------------------------------


@dataclass
class CommandCall:
    """Everything a slash command handler needs, assembled by ``commands.py``."""

    db: Session
    redis: Redis
    user_id: str
    whatsapp_jid: str
    args: str
    conversation_type: str
    is_group_admin: bool | None
    sender_jid: str | None
    sender_name: str | None


@dataclass
class CommandResult:
    """A command handler's reply (replaces the old bare reply string)."""

    text: str
    #: True when the reply carries a one-time credential the clients must mask
    #: before showing/logging it (propagated to CommandResponse/EnqueueResponse).
    contained_credentials: bool = False


@dataclass
class ChatTurn:
    """The state of one incoming chat message, for chat interceptors.

    ``message`` is mutable: a ``before_commands`` interceptor may rewrite it and
    the rewritten text is what gets saved and answered.
    """

    request: ChatRequest
    db: Session
    redis: Redis
    surface: Literal["chat", "chat_sync", "v1"]
    message: str
    command: str | None = None
    user: User | None = None
    user_message_id: str | None = None
    #: Plugin fields forwarded to the worker as ``x_<key>`` stream entries.
    job_ext: dict[str, str] = field(default_factory=dict)
    contained_credentials: bool = False


@dataclass
class ReplyDraft:
    """One finished reply, handed through reply post-processors before delivery."""

    text: str
    #: Job-metadata image entries, in send order (not ``ReplyImage`` objects):
    #: a post-processor may filter or reorder them. Core re-derives the saved
    #: history lines from whatever it returns.
    media: list[JobMediaItem]
    #: The run's tool trace to save; None means "do not save a trace".
    tool_calls: list | None
    deps: AgentDeps
    job_ext: Mapping[str, str]
    #: " ".join of the history passed to the run, snapshotted before it ran.
    history_text: str


@dataclass
class TextCheck:
    """One finished agent text, handed to ``generated_text_check`` hooks.

    The hook exists because a model can state a figure, date or fact that no
    tool produced. Core runs it on both generation paths, so a plugin compares
    the text with what the run's tools actually returned:

    - ``surface="reply"``: a chat reply, after its reply post-processors ran.
      Core logs a problem; register a reply post-processor to rewrite the reply.
    - ``surface="scheduled_send"``: an unattended send, which has no reply
      post-processor; a problem drives its rewrite loop and, when it survives
      both attempts, rejects the send.
    """

    text: str
    surface: Literal["reply", "scheduled_send"]
    #: ``(tool name, real returned text)`` for every tool answered in this run,
    #: captured before the saved trace filters write results (empty with no tools).
    tool_returns: list[tuple[str, str]]
    #: The run's deps (``deps.ext`` is the plugin's own slot); None when absent.
    deps: AgentDeps | None = None


@dataclass
class DeliveredReply:
    """A reply core delivered, handed to ``on_reply_delivered`` hooks.

    Exactly one delivery happens per job (``streams/delivery.py``): the client's
    poll gets the reply, or the worker pushes it when the poller gave up. A bot
    binds state it showed in the reply (a pending preview) to it here.
    """

    job_id: str
    whatsapp_jid: str
    #: The text as delivered (WhatsApp markup; burst ``---`` lines kept on the
    #: poll path, stripped on the push path).
    text: str
    #: "poll": the client received it from ``GET /chat/job/{id}``; "push": the
    #: worker sent it itself after the polling window.
    via: Literal["poll", "push"]
    #: The job metadata core stored (``user_id``, ``conversation_type``,
    #: ``user_message_id``, ``media``, …), or empty when it could not be read.
    metadata: Mapping[str, Any]


@runtime_checkable
class BroadcastObserver(Protocol):
    """A bot that owns a broadcast end to end, bypassing core routing rules."""

    def owns(self, db: Session, broadcast_id: uuid.UUID) -> bool: ...

    def still_wanted(self, db: Session, broadcast_id: uuid.UUID, recipient: Any) -> str | None: ...

    def send_deadline(self, db: Session, broadcast_id: uuid.UUID) -> datetime | None: ...

    def record_outcome(
        self,
        db: Session,
        broadcast_id: uuid.UUID,
        user: Any,
        address: str,
        status: str | None,
        error_code: str | None,
        history_text: str | None,
    ) -> None: ...

    def on_cancel(self, db: Session, broadcast_id: uuid.UUID) -> None: ...


@runtime_checkable
class RegionProvider(Protocol):
    """A bot whose scheduled sends target regions (e.g. castanha's municipalities)."""

    #: The placeholder used in sent text for a not-yet-assigned region.
    placeholder: str
    #: None when every send has its region; else the hint a task shows the user.
    missing_region_hint: str | None

    def known(self, db: Session) -> list[str]: ...

    def canonical(self, names: Sequence[str]) -> list[str]: ...

    def group_region(self, db: Session, jid: str) -> str | None: ...

    async def assign(self, db: Session, snap: Any, targets: Any, http_client: Any) -> None: ...

    def can_reach(self, send: Any, user: Any, region: str) -> bool: ...


@dataclass
class SystemSend:
    """A ``system_key`` send the runner prepares and the scheduler ticks."""

    prepare: Callable[[str, datetime, Any], Awaitable[None]]
    tick: Callable[[], Awaitable[None]]
    timeout: float


# ---------------------------------------------------------------------------
# The registry a plugin's setup() fills
# ---------------------------------------------------------------------------


def _require_async(fn: Any, what: str) -> None:
    """Refuse a hook core awaits unless it is an ``async def`` (or a partial of one).

    A ``functools.wraps`` decorator over an ``async def`` passes (``__wrapped__``
    is followed); a hand-rolled sync wrapper that returns a coroutine does not,
    so mark it with ``inspect.markcoroutinefunction``.

    A plain function would run on the event loop and then fail at ``await`` on
    every call (a sync weekly-recap tick did exactly that), so the plugin fails
    at boot instead, where ``check_boot`` sees it.
    """
    target = getattr(fn, "__call__", None) if not inspect.isroutine(fn) else fn
    candidates = (fn, target, inspect.unwrap(fn), inspect.unwrap(target) if target else None)
    if not any(c is not None and inspect.iscoroutinefunction(c) for c in candidates):
        name = getattr(fn, "__qualname__", repr(fn))
        raise TypeError(f"{what} must be an async def, got {name}")


def _require_sync(fn: Any, what: str) -> None:
    """Refuse an ``async def`` where core calls the hook without awaiting it.

    Its coroutine is truthy and never runs, so an async broadcast filter would
    let every recipient through and an async redactor would scrub nothing.
    """
    target = getattr(fn, "__call__", None) if not inspect.isroutine(fn) else fn
    if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(target):
        name = getattr(fn, "__qualname__", repr(fn))
        raise TypeError(f"{what} must be a plain def (core does not await it), got {name}")


class Registry:
    """Collects every hook a bot registers. One per loaded plugin."""

    def __init__(self) -> None:
        self._model_modules: list[Any] = []
        self._texts: dict[str, dict[str, str]] = {}
        self._routers: list[tuple[Any, tuple[str, ...]]] = []
        self._middlewares: list[tuple[Any, dict[str, Any]]] = []
        self._startups: list[Callable[[], Awaitable[None]]] = []
        self._shutdowns: list[Callable[[], Awaitable[None]]] = []
        self._interceptors: dict[
            str, list[tuple[Callable[..., Awaitable[Any]], tuple[str, ...]]]
        ] = {
            "before_commands": [],
            "after_save": [],
        }
        self._redactors: list[Callable[[str], str]] = []
        self._edit_guards: list[Callable[[str], bool]] = []
        self._reply_postprocessors: list[Callable[[ReplyDraft], Awaitable[ReplyDraft]]] = []
        self._generated_text_checks: list[Callable[[TextCheck], list[str]]] = []
        self._reply_delivered_hooks: list[Callable[[DeliveredReply], Awaitable[None]]] = []
        self._deps_extenders: list[Callable[[Mapping[str, str], AgentDeps], None]] = []
        self._worker_tasks: list[tuple[str, Callable[[Redis], Awaitable[None]], Any, bool]] = []
        self._worker_startups: list[Callable[[Redis], Awaitable[None]]] = []
        self._broadcast_filters: list[Callable[[Any, Any], bool]] = []
        self._broadcast_observers: list[BroadcastObserver] = []
        self._region_provider: RegionProvider | None = None
        self._system_sends: dict[str, SystemSend] = {}
        self._scheduled_send_text_checks: list[Callable[[str], list[str]]] = []
        self._weekly_recap_summaries: list[Callable[[Any], Any]] = []
        self._on_user_merge: list[Callable[[Any, Any, Any], None]] = []
        self._on_user_clean: list[Callable[[Any, Any, str], None]] = []

    # -- Group 1: models ----------------------------------------------------
    def models(self, module: Any) -> None:
        """Register a module whose tables must exist (importing declares them on Base)."""
        importlib.import_module(module) if isinstance(module, str) else None
        self._model_modules.append(module)

    def model_modules(self) -> list[Any]:
        return list(self._model_modules)

    # -- Group 2: settings --------------------------------------------------
    def settings(self, specs: Sequence[SettingSpec], source: BaseSettings) -> None:
        """Append plugin setting specs; env values come from ``source``."""
        from .runtime_config import add_plugin_specs

        add_plugin_specs(specs, source)

    def defaults(self, **values: Any) -> None:
        """Set a core setting unless env set it to a non-default value.

        ``setup.sh --update`` copies ``.env.example`` verbatim, so a fresh
        deployment gets the core defaults as real env values (``BOT_TIMEZONE=``,
        ``OPENAI_API_MODEL_ID=ai-agent``, ``BROADCAST_TIMEZONE=UTC``). Treating
        those as "set" would mask the plugin default. A key therefore keeps the
        plugin value when env left it unset *or* its value equals the core
        default; a deliberate non-default env value still wins. Then re-run the
        core ``model_validator(mode="after")`` checks against the mutated values
        by validating a fresh copy; a bad combination raises here.
        """
        from pydantic_core import PydanticUndefined

        from .config import Settings, settings

        global _ENV_VALUES_AT_STARTUP, _ENV_OVERRIDES_AT_STARTUP
        if _ENV_VALUES_AT_STARTUP is None or _ENV_OVERRIDES_AT_STARTUP is None:
            env_values = {key: getattr(settings, key) for key in settings.model_fields_set}
            overrides = frozenset(
                key
                for key, value in env_values.items()
                if (
                    Settings.model_fields[key].default is PydanticUndefined
                    or value != Settings.model_fields[key].default
                )
            )
            _ENV_VALUES_AT_STARTUP, _ENV_OVERRIDES_AT_STARTUP = env_values, overrides
        env_values = _ENV_VALUES_AT_STARTUP

        changed = {k: v for k, v in values.items() if k not in _ENV_OVERRIDES_AT_STARTUP}
        if not changed:
            return
        for key, value in changed.items():
            if env_values.get(key) not in (None, ""):
                logger.info(
                    "Plugin default for %s overrides an env value that equals the core default",
                    key,
                )
            setattr(settings, key, value)
        Settings.model_validate(settings.model_dump())

    def texts(self, locale: str, mapping: Mapping[str, str]) -> None:
        """Override locale strings for ``locale`` (consumed by ai_api.locale)."""
        self._texts.setdefault(locale, {}).update(mapping)

    def text_overrides(self) -> dict[str, dict[str, str]]:
        return self._texts

    # -- Group 3: routes and lifecycle --------------------------------------
    def router(self, router: Any, *, auth_exempt: Sequence[str] = ()) -> None:
        """Include an APIRouter whose ``auth_exempt`` paths authenticate themselves."""
        self._routers.append((router, tuple(auth_exempt)))

    def middleware(self, cls: Any, **opts: Any) -> None:
        """Add a Starlette middleware, inserted before CORS."""
        self._middlewares.append((cls, opts))

    def on_startup(self, fn: Callable[[], Awaitable[None]]) -> None:
        _require_async(fn, "on_startup hook")
        self._startups.append(fn)

    def on_shutdown(self, fn: Callable[[], Awaitable[None]]) -> None:
        _require_async(fn, "on_shutdown hook")
        self._shutdowns.append(fn)

    # -- Group 4: slash commands --------------------------------------------
    def command(
        self,
        name: str,
        handler: Callable[[CommandCall], Awaitable[CommandResult]],
        *,
        admin_only: bool = False,
        help_key: str | None = None,
    ) -> None:
        """Register a slash command (names may have two words; longest wins)."""
        _require_async(handler, f"command handler for {name}")
        from . import commands

        commands.register_command(name, handler, admin_only=admin_only, help_key=help_key)

    def alias(self, alias: str, target: str) -> None:
        """Map an alias prefix onto a registered command."""
        from . import commands

        commands.register_alias(alias, target)

    # -- Group 5: chat interceptors, redactors, job ext ---------------------
    def chat_interceptor(
        self,
        fn: Callable[[ChatTurn], Awaitable[Any]],
        *,
        stage: Literal["before_commands", "after_save"],
        job_ext_keys: Sequence[str] = (),
    ) -> None:
        """Register a chat interceptor; ``job_ext_keys`` are the x_* fields it sets."""
        _require_async(fn, "chat interceptor")
        if stage not in self._interceptors:
            raise ValueError(f"unknown chat interceptor stage: {stage}")
        self._interceptors[stage].append((fn, tuple(job_ext_keys)))

    def redactor(self, fn: Callable[[str], str]) -> None:
        """Register a text scrubber run before every message save."""
        _require_sync(fn, "redactor")
        self._redactors.append(fn)

    def edit_guard(self, fn: Callable[[str], bool]) -> None:
        """Register a guard: True refuses editing a stored message with that content."""
        _require_sync(fn, "edit guard")
        self._edit_guards.append(fn)

    # -- Group 6: agent -----------------------------------------------------
    def tools(self, module: Any) -> None:
        """Import a module whose ``@agent.tool`` calls register the tools."""
        if isinstance(module, str):
            importlib.import_module(module)

    def scheduled_run_tools(self, *names: str) -> None:
        from .agent.core import SCHEDULED_RUN_TOOLS

        SCHEDULED_RUN_TOOLS.update(names)

    def scheduled_send_run_tools(self, *names: str) -> None:
        from .agent.core import SCHEDULED_SEND_RUN_TOOLS

        SCHEDULED_SEND_RUN_TOOLS.update(names)

    def tool_filter(self, fn: Callable[[Any, Any], Awaitable[Any]]) -> None:
        """Chain a tool-filter capability (after the built-in scheduled-run filter)."""
        _require_async(fn, "tool filter")
        from .agent.core import add_tool_filter

        add_tool_filter(fn)

    def trace_tools(
        self,
        *,
        result: Sequence[str] = (),
        read: Sequence[str] = (),
        write_result: Sequence[str] = (),
    ) -> None:
        """Classify plugin tools for history replay (see ai_api.agent.tool_trace)."""
        from .agent import tool_trace

        tool_trace.RESULT_TOOLS.update(result)
        tool_trace.READ_TOOLS.update(read)
        tool_trace.WRITE_RESULT_TOOLS.update(write_result)

    def prompt_section(self, section: PromptSection, *, after: str | None = None) -> None:
        """Replace a base-prompt section by key, or insert a new one."""
        from .agent.prompt import add_prompt_section

        add_prompt_section(section, after=after)

    def drop_prompt_section(self, key: str) -> None:
        from .agent.prompt import drop_prompt_section

        drop_prompt_section(key)

    def hook_helpers(self, module: Any) -> None:
        """Register a module whose code shapes an instructions hook's output."""
        from .agent import effective_prompt

        effective_prompt.add_hook_helper(module)

    def deps_extender(self, fn: Callable[[Mapping[str, str], AgentDeps], None]) -> None:
        """Fill ``deps.ext`` from the forwarded job fields, before a run."""
        self._deps_extenders.append(fn)

    # -- Group 7: reply post-processors -------------------------------------
    def reply_postprocessor(self, fn: Callable[[ReplyDraft], Awaitable[ReplyDraft]]) -> None:
        _require_async(fn, "reply postprocessor")
        self._reply_postprocessors.append(fn)

    def generated_text_check(self, fn: Callable[[TextCheck], list[str]]) -> None:
        """Register a text check run on finished replies and scheduled sends."""
        _require_sync(fn, "generated text check")
        self._generated_text_checks.append(fn)

    def on_reply_delivered(self, fn: Callable[[DeliveredReply], Awaitable[None]]) -> None:
        """Register a hook told which reply was actually delivered (once per job)."""
        _require_async(fn, "reply-delivery hook")
        self._reply_delivered_hooks.append(fn)

    # -- Group 8: worker, broadcasts, scheduled sends, data lifecycle -------
    def worker_task(
        self,
        name: str,
        factory: Callable[[Redis], Awaitable[None]],
        *,
        enabled: Callable[[], bool] | None = None,
        critical: bool = True,
    ) -> None:
        _require_async(factory, f"worker task {name}")
        self._worker_tasks.append((name, factory, enabled or (lambda: True), critical))

    def worker_startup(self, fn: Callable[[Redis], Awaitable[None]]) -> None:
        _require_async(fn, "worker startup hook")
        self._worker_startups.append(fn)

    def broadcast_filter(self, fn: Callable[[Any, Any], bool]) -> None:
        """AND into the whitelist check at broadcast plan and send time."""
        _require_sync(fn, "broadcast filter")
        self._broadcast_filters.append(fn)

    def broadcast_observer(self, obs: BroadcastObserver) -> None:
        self._broadcast_observers.append(obs)

    def region_provider(self, provider: RegionProvider) -> None:
        self._region_provider = provider

    def system_send(
        self,
        key: str,
        *,
        prepare: Callable[[str, str, Any], Awaitable[None]],
        tick: Callable[[], Awaitable[None]],
        timeout: float,
    ) -> None:
        _require_async(prepare, f"system send {key} prepare")
        _require_async(tick, f"system send {key} tick")
        self._system_sends[key] = SystemSend(prepare=prepare, tick=tick, timeout=timeout)

    def scheduled_send_text_check(self, fn: Callable[[str], list[str]]) -> None:
        _require_sync(fn, "scheduled send text check")
        self._scheduled_send_text_checks.append(fn)

    def weekly_recap_summary(self, fn: Callable[[Any], Any]) -> None:
        _require_sync(fn, "weekly recap summary")
        self._weekly_recap_summaries.append(fn)

    def on_user_merge(self, fn: Callable[[Any, Any, Any], None]) -> None:
        """Run inside /link, autolink and web merge, before the orphan is deleted."""
        _require_sync(fn, "on_user_merge hook")
        self._on_user_merge.append(fn)

    def on_user_clean(self, fn: Callable[[Any, Any, str], None]) -> None:
        """Run inside the /clean levels and clean_user_data."""
        _require_sync(fn, "on_user_clean hook")
        self._on_user_clean.append(fn)

    # -- introspection used by self_check / call sites ----------------------
    def routers(self) -> list[tuple[Any, tuple[str, ...]]]:
        return list(self._routers)

    def middlewares(self) -> list[tuple[Any, dict[str, Any]]]:
        return list(self._middlewares)

    def startup_hooks(self) -> list[Callable[[], Awaitable[None]]]:
        return list(self._startups)

    def shutdown_hooks(self) -> list[Callable[[], Awaitable[None]]]:
        return list(self._shutdowns)

    def interceptors(
        self, stage: Literal["before_commands", "after_save"]
    ) -> list[tuple[Callable[..., Awaitable[Any]], tuple[str, ...]]]:
        return list(self._interceptors[stage])

    def job_ext_keys(self) -> set[str]:
        keys: set[str] = set()
        for stage in self._interceptors.values():
            for _fn, declared in stage:
                keys.update(declared)
        return keys

    def redactors(self) -> list[Callable[[str], str]]:
        return list(self._redactors)

    def edit_guards(self) -> list[Callable[[str], bool]]:
        return list(self._edit_guards)

    def reply_postprocessors(self) -> list[Callable[[ReplyDraft], Awaitable[ReplyDraft]]]:
        return list(self._reply_postprocessors)

    def generated_text_checks(self) -> list[Callable[[TextCheck], list[str]]]:
        return list(self._generated_text_checks)

    def reply_delivered_hooks(self) -> list[Callable[[DeliveredReply], Awaitable[None]]]:
        return list(self._reply_delivered_hooks)

    def deps_extenders(self) -> list[Callable[[Mapping[str, str], AgentDeps], None]]:
        return list(self._deps_extenders)

    def worker_tasks(self) -> list[tuple[str, Callable[[Redis], Awaitable[None]], Any, bool]]:
        return list(self._worker_tasks)

    def worker_startups(self) -> list[Callable[[Redis], Awaitable[None]]]:
        return list(self._worker_startups)

    def broadcast_filters(self) -> list[Callable[[Any, Any], bool]]:
        return list(self._broadcast_filters)

    def broadcast_observers(self) -> list[BroadcastObserver]:
        return list(self._broadcast_observers)

    def region_provider_hook(self) -> RegionProvider | None:
        return self._region_provider

    def system_sends(self) -> dict[str, SystemSend]:
        return dict(self._system_sends)

    def scheduled_send_text_checks(self) -> list[Callable[[str], list[str]]]:
        return list(self._scheduled_send_text_checks)

    def weekly_recap_summaries(self) -> list[Callable[[Any], Any]]:
        return list(self._weekly_recap_summaries)

    def on_user_merge_hooks(self) -> list[Callable[[Any, Any, Any], None]]:
        return list(self._on_user_merge)

    def on_user_clean_hooks(self) -> list[Callable[[Any, Any, str], None]]:
        return list(self._on_user_clean)


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

_ACTIVE: Registry | None = None
_LOADED = False


def active() -> Registry:
    """The active registry (an empty one until :func:`load_plugin` runs)."""
    global _ACTIVE
    if _ACTIVE is None:
        _ACTIVE = Registry()
    return _ACTIVE


def _repo_root() -> Path:
    # __file__ = <repo>/packages/ai-api/src/ai_api/plugins.py
    return Path(__file__).resolve().parents[4]


def load_plugin() -> Registry:
    """Load ``bot_<BOT>`` if ``BOT`` is set; idempotent and cached.

    Unknown ``BOT`` raises. With ``BOT`` empty the core runs standalone and the
    registry stays empty. Called from main.py, run_stream_worker, database.init_db
    and agent/response.py (a guard).
    """
    global _ACTIVE, _LOADED
    if _LOADED:
        return active()

    from .config import settings
    from .logger import logger

    reg = Registry()
    name = (settings.bot or "").strip()
    if name:
        try:
            module = importlib.import_module(f"bot_{name}.plugin")
        except ImportError:
            src = _repo_root() / "bots" / name / "src"
            if src.is_dir() and str(src) not in sys.path:
                sys.path.insert(0, str(src))
            try:
                module = importlib.import_module(f"bot_{name}.plugin")
            except ImportError as exc:
                raise RuntimeError(
                    f"BOT={name}: cannot import bot_{name}.plugin "
                    f"(expected package bots/{name}/src/bot_{name})"
                ) from exc
        module.setup(reg)

    from .agent import core

    core.register_trailing_hooks()

    _ACTIVE = reg
    _LOADED = True
    logger.info(
        "plugin %s loaded: %d router(s), %d worker task(s), %d interceptor(s)",
        name or "core",
        len(reg.routers()),
        len(reg.worker_tasks()),
        len(reg.interceptors("before_commands")),
    )
    return reg


def reset_plugin() -> None:
    """Forget the loaded plugin (tests only)."""
    global _ACTIVE, _LOADED
    _ACTIVE = None
    _LOADED = False


# ---------------------------------------------------------------------------
# Call-site accessors (core code imports these, not the registry object)
# ---------------------------------------------------------------------------


def interceptors(stage: Literal["before_commands", "after_save"]):
    return active().interceptors(stage)


def job_ext_keys() -> set[str]:
    return active().job_ext_keys()


def redactors() -> list[Callable[[str], str]]:
    return active().redactors()


def edit_guards() -> list[Callable[[str], bool]]:
    return active().edit_guards()


def reply_postprocessors() -> list[Callable[[ReplyDraft], Awaitable[ReplyDraft]]]:
    return active().reply_postprocessors()


def generated_text_checks() -> list[Callable[[TextCheck], list[str]]]:
    return active().generated_text_checks()


def reply_delivered_hooks() -> list[Callable[[DeliveredReply], Awaitable[None]]]:
    return active().reply_delivered_hooks()


def run_generated_text_checks(event: TextCheck) -> list[str]:
    """Every problem the registered text checks report for ``event``.

    A check that raises is logged and skipped: a broken plugin must not turn a
    good reply into a failed run.
    """
    found: list[str] = []
    for check in generated_text_checks():
        try:
            found.extend(check(event) or [])
        except Exception:
            logger.error("Generated-text check failed", exc_info=True)
    return found


async def run_reply_delivered_hooks(event: DeliveredReply) -> None:
    """Tell every delivery hook about ``event``; a failure is logged, not raised.

    Delivery already happened by the time this runs, so a plugin error can
    neither duplicate nor lose the reply.
    """
    for hook in reply_delivered_hooks():
        try:
            await hook(event)
        except Exception:
            logger.error("Reply-delivery hook failed", exc_info=True)


def deps_extenders() -> list[Callable[[Mapping[str, str], AgentDeps], None]]:
    return active().deps_extenders()


def worker_tasks():
    return active().worker_tasks()


def worker_startups():
    return active().worker_startups()


def broadcast_filters() -> list[Callable[[Any, Any], bool]]:
    return active().broadcast_filters()


def broadcast_observers() -> list[BroadcastObserver]:
    return active().broadcast_observers()


def region_provider() -> RegionProvider | None:
    return active().region_provider_hook()


def system_sends() -> dict[str, SystemSend]:
    return active().system_sends()


def scheduled_send_text_checks() -> list[Callable[[str], list[str]]]:
    return active().scheduled_send_text_checks()


def weekly_recap_summaries() -> list[Callable[[Any], Any]]:
    return active().weekly_recap_summaries()


def on_user_merge_hooks() -> list[Callable[[Any, Any, Any], None]]:
    return active().on_user_merge_hooks()


def on_user_clean_hooks() -> list[Callable[[Any, Any, str], None]]:
    return active().on_user_clean_hooks()


def apply_redactors(text: str) -> str:
    """Run every registered redactor over ``text`` (before it is saved)."""
    for fn in redactors():
        text = fn(text)
    return text


def refuses_edit(content: str) -> bool:
    """True when a registered edit guard refuses changing a message with ``content``."""
    return any(guard(content) for guard in edit_guards())


async def run_deps_extenders(job_ext: Mapping[str, str], deps: AgentDeps) -> None:
    for fn in deps_extenders():
        result = fn(job_ext, deps)
        if inspect.isawaitable(result):
            await result


# ---------------------------------------------------------------------------
# Non-critical worker supervision
# ---------------------------------------------------------------------------


async def supervise(
    factory: Callable[[], Awaitable[None]],
    *,
    backoff: tuple[float, float] = (30.0, 900.0),
    healthy_after: float = 300.0,
) -> None:
    """Run ``factory`` forever; on a crash, report to Sentry and retry with backoff.

    The delay starts at ``backoff[0]`` seconds and doubles up to ``backoff[1]``,
    resetting once a run lasted at least ``healthy_after`` seconds.
    """
    from .logger import logger

    low, high = backoff
    delay = low
    while True:
        started = asyncio.get_running_loop().time()
        try:
            await factory()
            # A factory that returns is normally a clean stop; restart politely.
            delay = low
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("non-critical worker task crashed; restarting in %ss", delay)
            try:
                import sentry_sdk

                sentry_sdk.capture_exception()
            except Exception:
                pass
            elapsed = asyncio.get_running_loop().time() - started
            if elapsed >= healthy_after:
                delay = low
            else:
                delay = min(delay * 2, high)
        await asyncio.sleep(delay)


# ---------------------------------------------------------------------------
# Boot/import self-check (scripts/check_boot.py)
# ---------------------------------------------------------------------------


def self_check() -> list[str]:
    """Return a list of problems in the loaded plugin registries (empty = ok)."""
    problems: list[str] = []
    reg = active()

    # Commands: aliases resolve, two-word names are unique prefixes.
    from . import commands

    problems.extend(commands.self_check())

    # Scheduled-run tool names exist on the agent.
    from .agent.core import (
        INSTRUCTION_HOOKS,
        SCHEDULED_RUN_TOOLS,
        SCHEDULED_SEND_RUN_TOOLS,
        agent,
        inject_core_memory,
    )

    toolset = getattr(agent, "_function_toolset", None)
    if toolset is None:
        problems.append("cannot read the agent's tool set to validate scheduled tool names")
    else:
        known = set(toolset.tools.keys())
        for name in sorted(SCHEDULED_RUN_TOOLS | SCHEDULED_SEND_RUN_TOOLS):
            if name not in known:
                problems.append(f"scheduled tool '{name}' is not registered on the agent")

    # Core memory must be last.
    if INSTRUCTION_HOOKS and INSTRUCTION_HOOKS[-1].func is not inject_core_memory:
        problems.append("inject_core_memory is not the last instructions hook")

    # Declared x_* job fields: non-empty and not claimed by two interceptors.
    owners: dict[str, int] = {}
    for stage in reg._interceptors.values():
        for _fn, declared in stage:
            for key in declared:
                if not key:
                    problems.append("a chat interceptor declares an empty job_ext key")
                elif key in owners:
                    problems.append(f"job_ext key '{key}' is declared by more than one interceptor")
                else:
                    owners[key] = 1

    # Settings keys unique and typed.
    from .runtime_config import REGISTRY, REGISTRY_BY_KEY

    if len(REGISTRY) != len(REGISTRY_BY_KEY):
        problems.append("runtime settings registry has duplicate keys")
    for spec in REGISTRY:
        if spec.type not in ("bool", "int", "float", "str"):
            problems.append(f"setting '{spec.key}' has unknown type '{spec.type}'")

    # Models are on Base.metadata.
    from sqlalchemy import MetaData

    from .database import Base

    for module in reg.model_modules():
        mod = importlib.import_module(module) if isinstance(module, str) else module
        for value in vars(mod).values():
            table = getattr(value, "__table__", None)
            if table is not None and isinstance(getattr(table, "metadata", None), MetaData):
                if table.metadata is not Base.metadata:
                    problems.append(
                        f"model {mod.__name__}.{getattr(value, '__name__', '?')} is not on core Base"
                    )

    return problems
