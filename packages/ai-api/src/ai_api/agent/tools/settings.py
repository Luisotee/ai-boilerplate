"""Chat settings and data deletion, by asking the bot in plain words.

``settings`` is one tool with an ``action`` (it replaced ``get_user_settings``,
``update_tts_settings``, ``update_stt_settings`` and
``set_broadcast_subscription``): one schema instead of four in every model
request. ``clean_user_data`` stays separate because it is destructive and the
prompt makes the model confirm it first.
"""

from typing import Literal

from pydantic_ai import RunContext

from ...commands import (
    SUPPORTED_LANGUAGES,
    handle_clean_command,
    language_name,
    set_broadcast_opt_out,
    settings_view,
)
from ...database import get_or_create_preferences, is_group_jid
from ...locale import t
from ...logger import logger
from ...surfaces import is_app_jid
from ..core import AgentDeps, agent
from ._db import safe_rollback
from ._group import group_action_gate, group_admin_refusal

SettingsAction = Literal["show", "tts", "stt", "announcements"]


@agent.tool
async def settings(
    ctx: RunContext[AgentDeps],
    action: SettingsAction,
    enabled: bool | None = None,
    language: str | None = None,
    scheduled_send_number: int | None = None,
) -> str:
    """
    Show or change this chat's settings.

    - "show": the current settings ("what are my settings?").
    - "tts": your replies as audio/voice messages; enabled turns them on/off,
      language sets their language ("stop sending me audio" = enabled=false).
    - "stt": the language voice messages are transcribed in; language="auto" auto-detects.
      Transcription itself can't be turned off.
    - "announcements": the operators' update messages; enabled=false stops them
      ("stop sending me news"), enabled=true resumes them; that stops every scheduled
      message too. With scheduled_send_number, only that scheduled message (the
      number shown in its footer).

    Languages: en, es, pt, fr, de. In a group these are the group's settings and
    only a group admin may change them.

    Args:
        action: Which setting to show or change
        enabled: For "tts" and "announcements": on (true) or off (false)
        language: For "tts" and "stt": a language code, or "auto" for "stt"
        scheduled_send_number: For "announcements": one scheduled message's number
    """
    logger.info(
        f"⚙️ TOOL CALLED: settings action={action} enabled={enabled} language={language} "
        f"user={ctx.deps.user_id}"
    )
    if action == "show":
        return await _show(ctx.deps)
    if action == "tts":
        return await _update_tts(ctx.deps, enabled, language)
    if action == "stt":
        return await _update_stt(ctx.deps, language)
    if action == "announcements":
        if scheduled_send_number is not None:
            if enabled is None:
                return t("tool.settings.send_toggle", number=scheduled_send_number)
            return await _set_send_announcements(ctx.deps, scheduled_send_number, enabled)
        if enabled is None:
            return t("tool.settings.announcements_toggle")
        return await _set_announcements(ctx.deps, enabled)
    return t("tool.settings.unknown_action")


async def _show(deps: AgentDeps) -> str:
    # Same gate as /settings (admin_only): group TTS/STT/broadcast state is not
    # for every member to read through the agent.
    refusal = group_admin_refusal(deps, "read this group's settings", "/settings")
    if refusal:
        return refusal
    try:
        prefs = get_or_create_preferences(deps.db, deps.user_id)
        return settings_view(deps.db, deps.user_id, prefs)  # same text as /settings
    except Exception as e:
        safe_rollback(deps.db)
        logger.error(f"Error getting user settings: {str(e)}", exc_info=True)
        return t("tool.settings.show_failed")


async def _update_tts(deps: AgentDeps, enabled: bool | None, language: str | None) -> str:
    refusal = group_admin_refusal(deps, "change this group's voice settings", "/tts")
    if refusal:
        return refusal

    try:
        if language is not None:
            language = language.lower()
            if language not in SUPPORTED_LANGUAGES:
                codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
                return t("tool.settings.invalid_language", language=language, codes=codes)

        prefs = get_or_create_preferences(deps.db, deps.user_id)
        changes = []

        if enabled is not None:
            prefs.tts_enabled = enabled
            changes.append(t("tool.settings.tts_on" if enabled else "tool.settings.tts_off"))

        if language is not None:
            prefs.tts_language = language
            changes.append(t("tool.settings.tts_language", language=language_name(language)))

        if not changes:
            return t("tool.settings.no_changes")

        deps.db.commit()
        result = ". ".join(changes) + "."
        logger.info(f"TTS settings for user {deps.user_id}: {result}")
        return result

    except Exception as e:
        safe_rollback(deps.db)
        logger.error(f"Error updating TTS settings: {str(e)}", exc_info=True)
        return t("tool.settings.tts_failed")


async def _update_stt(deps: AgentDeps, language: str | None) -> str:
    # No language is not a reset: "stop transcribing" arrives as enabled=false
    # with no language, and must not silently drop a configured language.
    if language is None:
        codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
        return t("tool.settings.stt_always", codes=codes)
    refusal = group_admin_refusal(deps, "change this group's transcription settings", "/stt")
    if refusal:
        return refusal

    try:
        prefs = get_or_create_preferences(deps.db, deps.user_id)

        if language.lower() == "auto":
            prefs.stt_language = None
            deps.db.commit()
            result = t("tool.settings.stt_auto")
        else:
            lang_code = language.lower()
            if lang_code not in SUPPORTED_LANGUAGES:
                codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
                return t("tool.settings.invalid_language_stt", language=lang_code, codes=codes)

            prefs.stt_language = lang_code
            deps.db.commit()
            result = t("tool.settings.stt_language", language=language_name(lang_code))

        logger.info(f"STT settings for user {deps.user_id}: {result}")
        return result

    except Exception as e:
        safe_rollback(deps.db)
        logger.error(f"Error updating STT settings: {str(e)}", exc_info=True)
        return t("tool.settings.stt_failed")


async def _set_announcements(deps: AgentDeps, subscribed: bool) -> str:
    if is_app_jid(deps.whatsapp_jid):
        # A web-only/terminal row has no chat route: broadcasts never reach it.
        return t("tool.settings.announcements_app")
    try:
        refusal = group_admin_refusal(
            deps, "turn announcements on or off for this group", "/broadcast off"
        )
        if refusal:
            return refusal
        # In a group the admin's own next message must confirm (no-op elsewhere).
        pending = await group_action_gate(
            deps,
            "settings.announcements",
            {"enabled": subscribed},
            f"turn announcements {'on' if subscribed else 'off'} for this group",
        )
        if pending:
            return pending
        is_group = is_group_jid(deps.whatsapp_jid)

        # Identity comes from the run's own user row (deps.user_id), never from
        # arguments; None means that row doesn't exist.
        previous = set_broadcast_opt_out(deps.db, deps.user_id, opt_out=not subscribed)
        if previous is None:
            return t("tool.settings.announcements_failed")
        target = t("tool.settings.target_group" if is_group else "tool.settings.target_you")
        if subscribed:
            if previous is False:
                return t("tool.settings.ann_already_on", target=target)
            return t("tool.settings.ann_on_again", target=target)
        if previous is True:
            return t("tool.settings.ann_already_off", target=target)
        return t("tool.settings.ann_off", target=target)
    except Exception as e:
        safe_rollback(deps.db)
        logger.error(f"Error updating broadcast subscription: {e}", exc_info=True)
        return t("tool.settings.announcements_failed")


async def _set_send_announcements(deps: AgentDeps, number: int, subscribed: bool) -> str:
    """Stop or restart one scheduled send for this chat (``/broadcast off <number>``)."""
    from ...database import User
    from ...scheduled_sends.opt_out import can_reach, find_send, set_send_opt_out

    if is_app_jid(deps.whatsapp_jid):
        return t("tool.settings.announcements_app")
    try:
        refusal = group_admin_refusal(
            deps, "turn scheduled messages on or off for this group", f"/broadcast off {number}"
        )
        if refusal:
            return refusal
        pending = await group_action_gate(
            deps,
            "settings.send_announcements",
            {"number": number, "enabled": subscribed},
            f"turn scheduled message {number} {'on' if subscribed else 'off'} for this group",
        )
        if pending:
            return pending
        # Identity comes from the run's own user row, never from arguments.
        user = deps.db.get(User, deps.user_id)
        if user is None:
            return t("tool.settings.announcements_failed")
        send = find_send(deps.db, number)
        # Same audience scoping as the /broadcast listing; a send for another
        # audience answers like an unknown number.
        if send is None or not can_reach(send, user):
            return t("tool.settings.send_unknown", number=number)
        if send.status == "finished":
            return t("tool.settings.send_finished", number=number, name=send.name)
        set_send_opt_out(deps.db, send, user, opt_out=not subscribed)
    except Exception as e:
        safe_rollback(deps.db)
        logger.error(f"Error updating a scheduled-send opt-out: {e}", exc_info=True)
        return t("tool.settings.announcements_failed")
    target = t(
        "tool.settings.target_group"
        if is_group_jid(deps.whatsapp_jid)
        else "tool.settings.target_you"
    )
    if subscribed:
        return t("tool.settings.send_on", number=number, name=send.name, target=target)
    return t("tool.settings.send_off", number=number, name=send.name, target=target)


@agent.tool
async def clean_user_data(
    ctx: RunContext[AgentDeps],
    level: Literal["messages", "data", "all"] = "messages",
) -> str:
    """
    Delete this chat's data ("clear my history", "forget everything about me", "start over").

    Destructive and can't be undone. For level "data" or "all", ALWAYS tell the user
    what will be deleted and wait for their yes before calling; for "messages",
    confirm when the intent is at all unclear. In a group it clears the whole
    group's data and only a group admin may do it.

    Args:
        level: "messages" = the conversation only; "data" = messages and the chat's
            documents; "all" = everything, including your notes and the settings
    """
    logger.info(f"🧹 TOOL CALLED: clean_user_data level={level} user={ctx.deps.user_id}")

    # Same rule as the /clean command: wiping a group's transcript is admin-only.
    refusal = group_admin_refusal(ctx.deps, "delete this group's data", "/clean")
    if refusal:
        return refusal
    # In a group, only after the admin's own next message confirms it in code.
    what = {
        "messages": "delete this group's conversation history",
        "data": "delete this group's history and documents",
        "all": "delete everything about this group (history, documents, notes, settings)",
    }[level]
    pending = await group_action_gate(ctx.deps, "clean_user_data", {"level": level}, what)
    if pending:
        return pending

    try:
        result = handle_clean_command(
            ctx.deps.db, ctx.deps.user_id, ctx.deps.whatsapp_jid, level=level
        )
        logger.info(f"clean_user_data result: {result}")
        return result

    except Exception as e:
        safe_rollback(ctx.deps.db)
        logger.error(f"Error cleaning user data: {str(e)}", exc_info=True)
        return "Failed to clean user data. Please try again."
