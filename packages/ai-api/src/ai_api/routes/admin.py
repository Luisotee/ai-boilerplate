"""Admin endpoints for the management dashboard.

All routes here are protected by the standard ``X-API-Key`` middleware (the
``/admin`` prefix is intentionally NOT in ``_AUTH_EXEMPT_PREFIXES``). They expose
the bot's system prompt, runtime settings, and a read-only conversation viewer.

The dashboard reads the prompt/settings authoritatively from the request's DB
session; writes additionally call ``runtime_config.invalidate()`` so the agent
(and stream worker) pick up changes promptly.
"""

import asyncio
import json
import uuid
from datetime import UTC, datetime
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, nullslast, or_
from sqlalchemy.orm import Session

from ..agent.core import warn_on_removed_tools
from ..agent.effective_prompt import build_effective_prompt, preview_deps, prompt_code_hash
from ..agent.prompt import (
    SECTIONS_BY_KEY,
    WHOLE_OVERRIDE_KEY,
    default_prompt_hash,
    default_system_prompt,
    load_resolved_prompt,
    section_hash,
)
from ..broadcast_pacing import SETTING_MAXIMA, parse_send_window, parse_timezone
from ..config import get_whatsapp_api_key, get_whatsapp_client_url, settings
from ..database import (
    BugReport,
    ConversationMessage,
    ScheduledTask,
    User,
    delete_prompt_override,
    delete_setting_override,
    get_db,
    get_setting_overrides,
    is_telegram_jid,
    set_prompt_override,
    set_setting_overrides_batch,
)
from ..deps import limiter
from ..kb_models import KnowledgeBaseDocument
from ..llama_credits import credits_overview
from ..logger import logger
from ..message_crypto import decrypt_text
from ..process_heartbeat import read_processes
from ..queue.connection import get_arq_redis
from ..runtime_config import (
    REGISTRY,
    REGISTRY_BY_KEY,
    coerce_value,
    display_value,
    runtime_config,
    source_value,
)
from ..schemas import (
    EffectivePromptResponse,
    MessageItem,
    MessagesResponse,
    OverviewResponse,
    ProcessesResponse,
    ProcessInfo,
    PromptBlock,
    PromptResponse,
    PromptSectionItem,
    PromptSectionsResponse,
    SettingItem,
    SettingProcessValue,
    SettingsResponse,
    UpdatePromptRequest,
    UpdatePromptSectionRequest,
    UpdateSettingsRequest,
    UsersResponse,
    UserSummary,
    WhatsAppLogoutResponse,
    WhatsAppStatusResponse,
    WholeOverrideState,
)
from ..whatsapp import WhatsAppClientError, create_whatsapp_client
from ..whitelist import parse_whitelist

router = APIRouter(prefix="/admin", tags=["Admin"])

# --- System prompt ---
#
# The base prompt is code sections (agent/prompt.py) with the operator's
# overrides applied while their code default is unchanged. GET /prompt/effective
# renders every instructions hook the way a run does.


def _prompt_payload(db: Session) -> PromptResponse:
    resolved = load_resolved_prompt(db)
    # is_overridden and sections_overridden come from this one list, so they agree.
    applied = resolved.applied_sections
    if resolved.whole.active:
        updated_at = resolved.whole.updated_at
    else:
        times = [s.override.updated_at for s in applied if s.override.updated_at]
        updated_at = max(times, default=None)
    return PromptResponse(
        content=resolved.text,
        is_overridden=resolved.whole.active or bool(applied),
        default_length=len(default_system_prompt()),
        updated_at=updated_at,
        stale=resolved.whole.stale,
        sections_overridden=len(applied),
    )


def _sections_payload(db: Session) -> PromptSectionsResponse:
    resolved = load_resolved_prompt(db)
    return PromptSectionsResponse(
        sections=[
            PromptSectionItem(
                key=s.section.key,
                title=s.section.title,
                default=s.section.default,
                default_hash=s.default_hash,
                override=s.override.content if s.override is not None else None,
                override_base_hash=s.override.base_hash if s.override is not None else None,
                override_updated_at=s.override.updated_at if s.override is not None else None,
                status=s.status,
                effective=s.text,
                applied=resolved.sections_applied,
            )
            for s in resolved.sections
        ]
        + [
            PromptSectionItem(
                key=row.key,
                title=row.key,
                default="",
                default_hash="",
                override=row.content,
                override_base_hash=row.base_hash,
                override_updated_at=row.updated_at,
                status="stale",
                effective="",
                applied=False,
                orphan=True,
            )
            for row in resolved.orphans
        ],
        whole_override=WholeOverrideState(
            active=resolved.whole.active,
            stale=resolved.whole.stale,
            updated_at=resolved.whole.updated_at,
        ),
    )


def _normalized(text: str) -> str:
    """Text as compared for "unchanged": LF line ends, no trailing whitespace."""
    return "\n".join(line.rstrip() for line in text.replace("\r\n", "\n").split("\n")).strip()


def _write_override(db: Session, write) -> None:
    try:
        write()
    except Exception as e:
        logger.error(f"Error saving the prompt override: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.get("/prompt", response_model=PromptResponse)
async def get_prompt(db: Session = Depends(get_db)):
    """Return the base prompt the model gets (code sections with fresh overrides)."""
    return _prompt_payload(db)


@router.put("/prompt", response_model=PromptResponse)
async def put_prompt(request: UpdatePromptRequest, db: Session = Depends(get_db)):
    """Replace the whole base prompt while the code default stays unchanged.

    It is ignored (stale) once the code default changes. Saving the text the
    model gets from the sections as they are (compared without CRLF or trailing
    whitespace) stores nothing and clears a fresh whole override (a stale one is
    kept), so an unchanged save can never freeze the prompt.
    """
    if not request.content.strip():
        raise HTTPException(status_code=400, detail="Prompt content cannot be blank")
    resolved = load_resolved_prompt(db)
    if _normalized(request.content) == _normalized(resolved.sections_text):
        # A fresh whole override is cleared; a stale one is kept for FleetView
        # to re-apply or discard (the legacy editor never shows its text).
        if resolved.whole.active:
            _write_override(db, lambda: delete_prompt_override(db, WHOLE_OVERRIDE_KEY))
        logger.info("Whole-prompt save matched the current prompt; no override stored")
    else:
        _write_override(
            db,
            lambda: set_prompt_override(
                db, WHOLE_OVERRIDE_KEY, request.content, default_prompt_hash()
            ),
        )
        logger.info("Whole-prompt override updated (%d chars)", len(request.content))
        warn_on_removed_tools(request.content)
    return _prompt_payload(db)


@router.delete("/prompt", response_model=PromptResponse)
async def delete_prompt(db: Session = Depends(get_db)):
    """Remove the whole-prompt override (section overrides stay)."""
    _write_override(db, lambda: delete_prompt_override(db, WHOLE_OVERRIDE_KEY))
    logger.info("Whole-prompt override cleared")
    return _prompt_payload(db)


@router.get("/prompt/effective", response_model=EffectivePromptResponse)
async def get_effective_prompt(
    chat: Literal["private", "group"] = "private",
    surface: Literal["whatsapp", "telegram", "web"] = "whatsapp",
    user_id: uuid.UUID | None = None,
    jid: str | None = Query(None, max_length=200),
    db: Session = Depends(get_db),
):
    """The instructions the model gets, built by the agent's own hooks.

    For a sample chat (``chat`` + ``surface``), or with ``user_id`` or ``jid``
    (any identity, as /admin/users lists it) for that user's own chat, core
    memory included. Writes nothing.
    """
    user = None
    if user_id is not None and jid is not None:
        raise HTTPException(status_code=422, detail="Give user_id or jid, not both")
    if user_id is not None:
        user = db.get(User, user_id)
    elif jid is not None:
        user = _resolve_user(db, jid)
    if (user_id is not None or jid is not None) and user is None:
        raise HTTPException(status_code=404, detail="User not found")
    elif user is None and surface == "web" and chat == "group":
        raise HTTPException(status_code=422, detail="The web surface has no group chats")
    try:
        effective = await build_effective_prompt(
            preview_deps(db, chat, surface, user, chat_jid=jid)
        )
    except Exception as e:
        logger.error(f"Error building the effective prompt: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Internal server error") from e
    return EffectivePromptResponse(
        content=effective.content,
        length=len(effective.content),
        chat=effective.chat,
        surface=effective.surface,
        user_id=str(user.id) if user is not None else None,
        prompt_code_hash=prompt_code_hash(),
        generated_at=datetime.now(UTC),
        blocks=[PromptBlock(**vars(b)) for b in effective.blocks],
    )


@router.get("/prompt/sections", response_model=PromptSectionsResponse)
async def get_prompt_sections(db: Session = Depends(get_db)):
    """Every base-prompt section: code default, saved override and what applies."""
    return _sections_payload(db)


def _section_or_404(key: str):
    section = SECTIONS_BY_KEY.get(key)
    if section is None:
        raise HTTPException(status_code=404, detail=f"Unknown prompt section: '{key}'")
    return section


@router.put("/prompt/sections/{key}", response_model=PromptSectionsResponse)
async def put_prompt_section(
    key: str, request: UpdatePromptSectionRequest, db: Session = Depends(get_db)
):
    """Override one section. 409 when the code default changed since the editor loaded it."""
    section = _section_or_404(key)
    default_hash = section_hash(section.default)
    if request.base_hash != default_hash:
        raise HTTPException(
            status_code=409,
            detail="This section's code default changed since it was loaded; reload it.",
        )
    if _normalized(request.content) == _normalized(section.default):
        _write_override(db, lambda: delete_prompt_override(db, key))
    else:
        _write_override(db, lambda: set_prompt_override(db, key, request.content, default_hash))
        logger.info("Prompt section '%s' overridden (%d chars)", key, len(request.content))
        warn_on_removed_tools(request.content)
    return _sections_payload(db)


@router.delete("/prompt/sections/{key}", response_model=PromptSectionsResponse)
async def delete_prompt_section(key: str, db: Session = Depends(get_db)):
    """Back to the code default for this section; also removes an orphan (a key the code dropped)."""
    orphan_keys = {row.key for row in load_resolved_prompt(db).orphans}
    if key not in SECTIONS_BY_KEY and key not in orphan_keys:
        raise HTTPException(status_code=404, detail=f"Unknown prompt section: '{key}'")
    _write_override(db, lambda: delete_prompt_override(db, key))
    logger.info("Prompt section '%s' override cleared", key)
    return _sections_payload(db)


@router.get("/processes", response_model=ProcessesResponse)
async def get_processes():
    """Live api/worker processes, from their heartbeats (empty when Redis is down)."""
    processes = await _live_processes()
    return ProcessesResponse(
        processes=[ProcessInfo(**{k: p[k] for k in ProcessInfo.model_fields}) for p in processes],
        prompt_code_mismatch=len({p["prompt_code_hash"] for p in processes}) > 1,
    )


#: A slow Redis must not stall /admin/settings: the heartbeats are extra detail.
_HEARTBEAT_READ_TIMEOUT_SECONDS = 2.0


async def _live_processes() -> list[dict]:
    try:
        async with asyncio.timeout(_HEARTBEAT_READ_TIMEOUT_SECONDS):
            return await read_processes(await get_arq_redis())
    except Exception:
        logger.warning("Could not read process heartbeats", exc_info=True)
        return []


# --- Runtime settings ---


def _settings_payload(db: Session, processes: list[dict] | None = None) -> SettingsResponse:
    processes = processes or []
    overrides = get_setting_overrides(db)  # key -> JSON string
    items: list[SettingItem] = []
    for spec in REGISTRY:
        default = source_value(spec.key)
        has_override = spec.hot and spec.key in overrides
        if has_override:
            try:
                value = json.loads(overrides[spec.key])
            except (ValueError, TypeError):
                logger.warning("Malformed stored override for '%s'; showing default", spec.key)
                value = default
                has_override = False
        else:
            value = default
        value = display_value(spec, value)
        default = display_value(spec, default)
        per_process = [
            SettingProcessValue(
                process=p["process"],
                instance=p["instance"],
                value=p["settings"][spec.key],
                started_at=p["started_at"],
            )
            for p in processes
            if spec.key in p["settings"]
        ]
        distinct = {json.dumps(pv.value, sort_keys=True, default=str) for pv in per_process}
        items.append(
            SettingItem(
                key=spec.key,
                value=value,
                default=default,
                source="override" if has_override else "default",
                hot=spec.hot,
                category=spec.category,
                type=spec.type,
                description=spec.description,
                choices=list(spec.choices) if spec.choices else None,
                minimum=spec.minimum,
                maximum=spec.maximum,
                secret=spec.secret,
                processes=per_process,
                restart_pending=not spec.hot and len(distinct) > 1,
            )
        )
    return SettingsResponse(settings=items)


# Free-form model names read per run by build_runtime_model() (no choices/allowlist
# by design); a typo surfaces as an agent error on the next message, so only reject
# obvious garbage and cap length to keep payloads sane.
_MODEL_NAME_KEYS = ("gemini_model", "deepseek_model")


def _validate_model_name(key: str, value: object) -> None:
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail=f"{key} must be a non-empty string")
    if len(value) > 200:
        raise HTTPException(status_code=400, detail=f"{key} is too long (max 200 characters)")


def _validate_bot_name(value: object) -> None:
    # Labels the bot's lines in history transcripts (format_transcript): an empty
    # name yields ": …" lines, and a newline could forge extra transcript lines.
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(status_code=400, detail="bot_name must be a non-empty string")
    if len(value) > 100:
        raise HTTPException(status_code=400, detail="bot_name is too long (max 100 characters)")
    if "\n" in value or "\r" in value:
        raise HTTPException(status_code=400, detail="bot_name must be a single line")


_BROADCAST_NON_NEGATIVE = (
    "broadcast_min_delay_seconds",
    "broadcast_max_delay_seconds",
    "broadcast_batch_pause_seconds",
    "broadcast_daily_limit",
)


def _validate_broadcast_settings(coerced: dict[str, object], effective) -> None:
    """The broadcast worker reads these per send; reject values it can't use."""
    for key in _BROADCAST_NON_NEGATIVE:
        if key in coerced and coerced[key] < 0:
            raise HTTPException(status_code=400, detail=f"{key} must be >= 0")
    if "broadcast_batch_size" in coerced and coerced["broadcast_batch_size"] < 1:
        raise HTTPException(status_code=400, detail="broadcast_batch_size must be >= 1")
    for key, maximum in SETTING_MAXIMA.items():
        if key in coerced and coerced[key] > maximum:
            raise HTTPException(status_code=400, detail=f"{key} must be <= {maximum}")
    if (
        "broadcast_min_delay_seconds" in coerced or "broadcast_max_delay_seconds" in coerced
    ) and effective("broadcast_min_delay_seconds") > effective("broadcast_max_delay_seconds"):
        raise HTTPException(
            status_code=400,
            detail="broadcast_min_delay_seconds must not exceed broadcast_max_delay_seconds",
        )
    if "broadcast_send_window" in coerced:
        try:
            parse_send_window(coerced["broadcast_send_window"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    if "broadcast_timezone" in coerced:
        try:
            parse_timezone(coerced["broadcast_timezone"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    for footer_key in ("broadcast_footer", "scheduled_send_footer"):
        if footer_key in coerced and len(coerced[footer_key]) > 500:
            raise HTTPException(
                status_code=400, detail=f"{footer_key} is too long (max 500 characters)"
            )


#: Same bounds as config.py: an emptied number box must not mean "no limit".
_SCHEDULED_TASK_BOUNDS = {
    "scheduled_tasks_max_per_chat": (1, 1000),
    "scheduled_tasks_min_interval_minutes": (1, 10080),
    "scheduled_tasks_max_runs_per_day": (1, 1000),
}


def _validate_scheduled_task_settings(coerced: dict[str, object]) -> None:
    for key, (low, high) in _SCHEDULED_TASK_BOUNDS.items():
        if key in coerced and not low <= coerced[key] <= high:
            raise HTTPException(status_code=400, detail=f"{key} must be between {low} and {high}")
    if coerced.get("bot_timezone"):
        try:
            parse_timezone(coerced["bot_timezone"])
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e


_CHAT_PDF_FLOORS = {
    "chat_pdf_llamaparse_max_pages": 1,
    "chat_pdf_llamaparse_max_mb": 1,
    "chat_pdf_standin_max_pages": 1,
    "chat_pdf_standin_max_chars": 1000,
}


def _validate_cross_constraints(coerced: dict[str, object]) -> None:
    """Reject overrides that would violate invariants Settings checks at boot.

    Validated against the *resulting* config: a value being set in this same
    request wins over the currently-effective one, so e.g. enabling self-hosted
    Whisper and pointing at its URL in a single PATCH is accepted.
    """

    def effective(key: str) -> object:
        return coerced[key] if key in coerced else runtime_config.get(key)

    if (
        "llamaparse_timeout_seconds" in coerced
        and coerced["llamaparse_timeout_seconds"] >= settings.kb_processing_timeout_seconds
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                "llamaparse_timeout_seconds must be below kb_processing_timeout_seconds "
                f"({settings.kb_processing_timeout_seconds})"
            ),
        )
    if "stt_provider" in coerced:
        provider = coerced["stt_provider"]
        if provider == "groq" and not settings.groq_api_key:
            raise HTTPException(
                status_code=400,
                detail="Cannot set stt_provider=groq: GROQ_API_KEY is not configured",
            )
        if provider == "whisper" and not effective("whisper_base_url"):
            raise HTTPException(
                status_code=400,
                detail="Cannot set stt_provider=whisper: whisper_base_url is not set",
            )
    for model_key in _MODEL_NAME_KEYS:
        if model_key in coerced:
            _validate_model_name(model_key, coerced[model_key])
    if "bot_name" in coerced:
        _validate_bot_name(coerced["bot_name"])
    _validate_broadcast_settings(coerced, effective)
    # >= 1: an emptied number box must not silently stop reports
    # (bug_reports_enabled is the off switch).
    if coerced.get("bug_reports_per_user_per_hour", 1) < 1:
        raise HTTPException(status_code=400, detail="bug_reports_per_user_per_hour must be >= 1")
    # Same floors as config.py: a 0 would make every stand-in read fail or look like a scan.
    for key, floor in _CHAT_PDF_FLOORS.items():
        if key in coerced and coerced[key] < floor:
            raise HTTPException(status_code=400, detail=f"{key} must be >= {floor}")
    _validate_scheduled_task_settings(coerced)
    if "whitelist_phones" in coerced:
        # Deliberately no *format* check: entry shapes are forward-compatible
        # (future JID schemes land in the id set and simply never match), and
        # normalization happens read-side in parse_whitelist so /admin echoes
        # back exactly what the operator typed.
        value = coerced["whitelist_phones"]
        if isinstance(value, str):
            if len(value) > 4000:
                raise HTTPException(
                    status_code=400,
                    detail="whitelist_phones is too long (max 4000 characters)",
                )
            # But an *empty* whitelist means "allow everyone", and an override
            # shadows the env value across restarts (runtime_config.get prefers
            # an existing override). So clearing a dashboard field to "revert to
            # default" would silently disable the gate for good. Refuse, and
            # point at the only operation that actually reverts.
            if parse_whitelist(value).size == 0:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "whitelist_phones cannot be set to an empty list (that would "
                        "allow every user). Use DELETE /admin/settings/whitelist_phones "
                        "to revert to the WHITELIST_PHONES value from the environment."
                    ),
                )


@router.get("/settings", response_model=SettingsResponse)
async def get_settings(db: Session = Depends(get_db)):
    """List every registered setting with its effective value and metadata."""
    return _settings_payload(db, await _live_processes())


@router.patch("/settings", response_model=SettingsResponse)
async def patch_settings(request: UpdateSettingsRequest, db: Session = Depends(get_db)):
    """Override one or more hot settings. Rejects unknown or restart-only keys."""
    if not request.overrides:
        raise HTTPException(status_code=400, detail="No overrides provided")

    # Validate everything before writing anything.
    coerced: dict[str, object] = {}
    for key, raw in request.overrides.items():
        spec = REGISTRY_BY_KEY.get(key)
        if spec is None:
            raise HTTPException(status_code=400, detail=f"Unknown setting: '{key}'")
        if not spec.hot:
            raise HTTPException(
                status_code=400,
                detail=f"Setting '{key}' requires a restart and cannot be changed at runtime",
            )
        try:
            value = coerce_value(spec, raw)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        coerced[key] = value

    # Validate cross-key invariants against the merged result, then write.
    _validate_cross_constraints(coerced)

    # Single transaction across all overrides so a mid-batch failure rolls back
    # the whole PATCH (per-row commits would leave the batch half-persisted).
    try:
        set_setting_overrides_batch(db, {k: json.dumps(v) for k, v in coerced.items()})
        db.commit()
    except Exception as e:
        logger.error(f"Error saving settings: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Internal server error") from e

    runtime_config.invalidate()
    logger.info("Runtime settings updated: %s", ", ".join(coerced))
    if "whitelist_phones" in coerced:
        # Log the parsed shape, not the raw value: an operator needs to see that
        # the entries they typed actually landed where they expect.
        wl = parse_whitelist(coerced["whitelist_phones"])
        logger.info(
            "Whitelist updated: %d entries (%d phone, %d id)",
            wl.size,
            len(wl.phones),
            len(wl.ids),
        )
    return _settings_payload(db, await _live_processes())


def _check_delay_revert(key: str) -> None:
    """400 if reverting one broadcast delay would leave min above max.

    PATCH checks the pair; without this a DELETE could revert min to its env
    value while max keeps a lower override.
    """
    pair = ("broadcast_min_delay_seconds", "broadcast_max_delay_seconds")
    if key not in pair:
        return
    effective = {k: source_value(k) if k == key else runtime_config.get(k) for k in pair}
    if effective[pair[0]] > effective[pair[1]]:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Reverting {key} would leave broadcast_min_delay_seconds "
                f"({effective[pair[0]]}) above broadcast_max_delay_seconds "
                f"({effective[pair[1]]}); change the other one first"
            ),
        )


@router.delete("/settings/{key}", response_model=SettingsResponse)
async def delete_setting(key: str, db: Session = Depends(get_db)):
    """Remove an override, reverting the setting to its env default."""
    if key not in REGISTRY_BY_KEY:
        raise HTTPException(status_code=404, detail=f"Unknown setting: '{key}'")
    _check_delay_revert(key)
    try:
        delete_setting_override(db, key)
    except Exception as e:
        logger.error(f"Error deleting setting override: {e}", exc_info=True)
        db.rollback()
        raise HTTPException(status_code=500, detail="Internal server error") from e
    runtime_config.invalidate()
    logger.info("Runtime setting override removed: %s", key)
    return _settings_payload(db, await _live_processes())


# --- Conversation viewer (read-only) ---


def _resolve_user(db: Session, jid: str) -> User | None:
    """Look up a user by any identity column without creating one."""
    if is_telegram_jid(jid):
        user = db.query(User).filter(User.telegram_jid == jid).first()
        if user:
            return user
    return db.query(User).filter(or_(User.whatsapp_jid == jid, User.whatsapp_lid == jid)).first()


@router.get("/users", response_model=UsersResponse)
async def list_users(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """List users with message counts, ordered by most recent activity."""
    total = db.query(User).count()
    rows = (
        db.query(
            User,
            func.count(ConversationMessage.id).label("message_count"),
            func.max(ConversationMessage.timestamp).label("last_message_at"),
        )
        .outerjoin(ConversationMessage, ConversationMessage.user_id == User.id)
        .group_by(User.id)
        .order_by(nullslast(func.max(ConversationMessage.timestamp).desc()))
        .limit(limit)
        .offset(offset)
        .all()
    )
    users = [
        UserSummary(
            whatsapp_jid=user.whatsapp_jid,
            name=user.name,
            phone=user.phone,
            whatsapp_lid=user.whatsapp_lid,
            conversation_type=user.conversation_type,
            message_count=message_count,
            last_message_at=last_message_at,
        )
        for user, message_count, last_message_at in rows
    ]
    return UsersResponse(users=users, total=total, limit=limit, offset=offset)


@router.get("/users/{whatsapp_jid}/messages", response_model=MessagesResponse)
async def get_user_messages(
    whatsapp_jid: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    """Return a user's conversation history (newest first), paginated."""
    user = _resolve_user(db, whatsapp_jid)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    total = db.query(ConversationMessage).filter(ConversationMessage.user_id == user.id).count()
    messages = (
        db.query(ConversationMessage)
        .filter(ConversationMessage.user_id == user.id)
        .order_by(ConversationMessage.timestamp.desc())
        .limit(limit)
        .offset(offset)
        .all()
    )
    items = [
        MessageItem(
            role=m.role,
            content=decrypt_text(m.content),
            sender_name=m.sender_name,
            timestamp=m.timestamp,
        )
        for m in messages
    ]
    return MessagesResponse(
        whatsapp_jid=whatsapp_jid, messages=items, total=total, limit=limit, offset=offset
    )


@router.get("/overview", response_model=OverviewResponse)
async def overview(db: Session = Depends(get_db)):
    """Return high-level counts for the dashboard landing page."""
    return OverviewResponse(
        llama_credits=await credits_overview(),
        users=db.query(User).count(),
        messages=db.query(ConversationMessage).count(),
        knowledge_base_documents=db.query(KnowledgeBaseDocument).count(),
        open_bug_reports=db.query(BugReport).filter(BugReport.status == "open").count(),
        disabled_scheduled_tasks=db.query(ScheduledTask)
        .filter(ScheduledTask.status == "disabled")
        .count(),
    )


# --- WhatsApp (Baileys) pairing QR ---


@router.get("/whatsapp/qr", response_model=WhatsAppStatusResponse)
@limiter.exempt
async def whatsapp_qr():
    """Proxy the Baileys client's link status + pairing QR for the dashboard.

    Returns ``status="unavailable"`` (not an error) when no Baileys client is
    reachable — e.g. Cloud-only/Telegram deployments, or the client being down —
    so the dashboard can show a sensible state for every bot. The QR is never
    logged; it is only present while ``status == "qr"``.
    """
    base_url = get_whatsapp_client_url(None)  # Baileys client (client_id=None)
    try:
        # Short timeout: this is an interactive dashboard poll, not a message send.
        timeout = min(settings.whatsapp_client_timeout, 5.0)
        async with httpx.AsyncClient(timeout=timeout) as http_client:
            client = create_whatsapp_client(
                http_client=http_client,
                base_url=base_url,
                api_key=get_whatsapp_api_key(None),
            )
            data = await client.get_whatsapp_status()
    except (httpx.HTTPError, WhatsAppClientError) as e:
        logger.warning("WhatsApp client unreachable for QR status: %s", e)
        return WhatsAppStatusResponse(
            status="unavailable", connected=False, qr=None, qr_generated_at=None
        )

    status = data.get("status", "unavailable")
    return WhatsAppStatusResponse(
        status=status,
        connected=status == "connected",
        qr=data.get("qr"),
        qr_generated_at=data.get("qrGeneratedAt"),
    )


@router.post("/whatsapp/logout", response_model=WhatsAppLogoutResponse)
async def whatsapp_logout():
    """Force the Baileys session to log out, clear auth, and regenerate a QR.

    Unlike the passive QR poll, this is an explicit action, so it surfaces failure
    rather than degrading — and it distinguishes the two failure modes: a genuinely
    unreachable client is a 503 (transport error), while a reachable client that
    reports an error is a 502 (bad upstream response) carrying the real message, so
    an operator can tell a networking problem from, say, a read-only auth volume.
    After a success, poll ``GET /admin/whatsapp/qr`` for the fresh pairing code.
    """
    base_url = get_whatsapp_client_url(None)  # Baileys client (client_id=None)
    try:
        async with httpx.AsyncClient(timeout=settings.whatsapp_client_timeout) as http_client:
            client = create_whatsapp_client(
                http_client=http_client,
                base_url=base_url,
                api_key=get_whatsapp_api_key(None),
            )
            result = await client.logout_whatsapp()
    except httpx.HTTPError as e:
        # Transport-level failure — the client is genuinely unreachable.
        logger.warning("WhatsApp client unreachable for logout: %s", e)
        raise HTTPException(status_code=503, detail="WhatsApp client unreachable") from e
    except WhatsAppClientError as e:
        # Reachable, but the client returned an error status (e.g. a Node-side 500
        # from a read-only auth volume). Surface it as a bad-gateway with the real
        # message instead of masking it as "unreachable".
        logger.warning("WhatsApp client failed to log out: %s", e)
        raise HTTPException(status_code=502, detail=f"WhatsApp client error: {e.message}") from e

    if not result.success:
        # Reachable and 2xx, but the client reported the logout didn't take — don't
        # pretend it worked with a 200.
        raise HTTPException(status_code=502, detail="WhatsApp client reported logout failure")

    return WhatsAppLogoutResponse(
        success=result.success,
        detail="Logout completed; poll the QR endpoint for the new pairing code.",
    )
