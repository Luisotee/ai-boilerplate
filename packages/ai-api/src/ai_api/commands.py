"""
Chat command parser and executor for conversation preferences.

Handles commands like /settings, /tts on, /stt lang es, etc.
Commands are intercepted before reaching the AI agent.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from .config import settings
from .database import (
    ConversationMessage,
    ConversationPreferences,
    GroupTopic,
    GroupTopicCursor,
    User,
    get_or_create_core_memory,
    get_or_create_preferences,
)
from .kb_models import KnowledgeBaseDocument
from .logger import logger
from .plugins import CommandCall, CommandResult, on_user_clean_hooks
from .services.bug_reports import scrub_user_reports
from .services.scheduled_tasks import cancel_chat_tasks

# Supported language codes
SUPPORTED_LANGUAGES = {"en", "es", "pt", "fr", "de"}

# Language display names
LANGUAGE_NAMES = {
    "en": "English",
    "es": "Spanish",
    "pt": "Portuguese",
    "fr": "French",
    "de": "German",
}


def strip_leading_mentions(message: str) -> str:
    """Strip @mentions from the beginning of message for command parsing.

    Handles group chat messages where users mention the bot before commands,
    e.g., "@BotName /settings" -> "/settings"
    """
    return re.sub(r"^(@\S+\s*)+", "", message).strip()


def strip_command_suffix(message: str) -> str:
    """Strip a trailing ``@BotName`` from the command token.

    Telegram addresses a bot in a group by suffixing the command itself —
    ``/settings@MyBot`` — which is also the form its own command menu produces.
    Only the first token is touched, and only when it is a command, so arguments
    like ``/tts lang pt`` are untouched and a message such as
    ``email me @someone`` is not a command at all.
    """
    if not message.startswith("/"):
        return message
    head, sep, tail = message.partition(" ")
    head = head.split("@", 1)[0]
    return f"{head}{sep}{tail}"


def normalize_command(message: str) -> str:
    """Strip leading @mentions and any ``@BotName`` suffix on the command token."""
    return strip_command_suffix(strip_leading_mentions(message))


def is_command(message: str) -> bool:
    """Check if message is a command (starts with / after stripping mentions)."""
    cleaned = strip_leading_mentions(message)
    return cleaned.startswith("/")


def settings_view(db: Session, user_id: str, prefs: ConversationPreferences) -> str:
    """The settings text shown by /settings and the agent's settings(action="show").

    Adds the announcements line from the user row (broadcast_opt_out lives
    there, not on the preferences); omitted when the row doesn't exist.
    """
    user = db.get(User, user_id)
    opt_out = bool(user.broadcast_opt_out) if user is not None else None
    return format_settings(prefs, opt_out)


def format_settings(prefs: ConversationPreferences, broadcast_opt_out: bool | None = None) -> str:
    """Format current settings for display.

    ``broadcast_opt_out`` lives on the user row, not the preferences; the line is
    shown only when the caller passes it.
    """
    tts_status = "enabled" if prefs.tts_enabled else "disabled"
    tts_lang = LANGUAGE_NAMES.get(prefs.tts_language, prefs.tts_language)
    stt_lang = (
        LANGUAGE_NAMES.get(prefs.stt_language, prefs.stt_language)
        if prefs.stt_language
        else "auto-detect"
    )

    broadcast_line = ""
    if broadcast_opt_out is not None:
        broadcast_line = f"\n- Update announcements: {'off' if broadcast_opt_out else 'on'}"

    return f"""Your current settings:
- TTS: {tts_status}
- TTS Language: {tts_lang}
- STT Language: {stt_lang}{broadcast_line}

Use /help to see available commands."""


def _get_help_text() -> str:
    """Return help text with available commands."""
    lang_codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
    return f"""Available commands:

/settings - Show current settings
/tts on - Enable voice responses
/tts off - Disable voice responses
/tts lang [code] - Set TTS language
/stt lang [code] - Set transcription language
/stt lang auto - Use auto-detection for STT
/clean - Delete conversation messages
/clean data - Delete messages + conversation documents
/clean all - Full reset (messages, documents, memories, preferences, scheduled tasks)
/memories - Show saved core memories
/memories clear - Delete all core memories
/memories undo - Undo the last change to core memories
/broadcast - Show whether update announcements are on
/broadcast off - Stop receiving update announcements (groups: admins only)
/broadcast on - Receive update announcements again (groups: admins only)
/broadcast off [number] - Stop only one scheduled message (its number is in its footer)
/link - Get a code to link this account to your other platform (WhatsApp ↔ Telegram)
/link [code] - Enter a code from the other platform to complete linking
/linkphone - (Telegram) Link by sharing your phone number instead of a code
/unlink - Unlink your accounts
/help - Show this message

Reminders: just ask, e.g. "remind me tomorrow at 9:00 to call Ana" or "list my reminders".

Language codes: {lang_codes}"""


def _handle_tts_command(db: Session, prefs: ConversationPreferences, parts: list[str]) -> str:
    """Handle /tts commands."""
    if len(parts) < 2:
        status = "enabled" if prefs.tts_enabled else "disabled"
        return f"TTS is currently {status}. Use '/tts on', '/tts off', or '/tts lang [code]'."

    action = parts[1].lower()

    if action == "on":
        prefs.tts_enabled = True
        db.commit()
        logger.info(f"TTS enabled for user {prefs.user_id}")
        return "TTS has been enabled. I will now respond with voice messages."

    elif action == "off":
        prefs.tts_enabled = False
        db.commit()
        logger.info(f"TTS disabled for user {prefs.user_id}")
        return "TTS has been disabled. I will respond with text only."

    elif action == "lang":
        if len(parts) < 3:
            current = LANGUAGE_NAMES.get(prefs.tts_language, prefs.tts_language)
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return f"Current TTS language: {current}. Usage: /tts lang [code]. Available: {codes}"

        lang_code = parts[2].lower()
        if lang_code not in SUPPORTED_LANGUAGES:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return f"Invalid language code '{lang_code}'. Available: {codes}"

        prefs.tts_language = lang_code
        db.commit()
        lang_name = LANGUAGE_NAMES.get(lang_code, lang_code)
        logger.info(f"TTS language set to {lang_code} for user {prefs.user_id}")
        return f"TTS language set to {lang_name}."

    else:
        return "Unknown TTS command. Use '/tts on', '/tts off', or '/tts lang [code]'."


def _handle_stt_command(db: Session, prefs: ConversationPreferences, parts: list[str]) -> str:
    """Handle /stt commands."""
    if len(parts) < 2:
        current = (
            LANGUAGE_NAMES.get(prefs.stt_language, prefs.stt_language)
            if prefs.stt_language
            else "auto-detect"
        )
        return f"STT language is currently: {current}. Use '/stt lang [code]' or '/stt lang auto'."

    action = parts[1].lower()

    if action == "lang":
        if len(parts) < 3:
            current = (
                LANGUAGE_NAMES.get(prefs.stt_language, prefs.stt_language)
                if prefs.stt_language
                else "auto-detect"
            )
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return (
                f"Current STT language: {current}. Usage: /stt lang [code|auto]. Available: {codes}"
            )

        lang_code = parts[2].lower()

        if lang_code == "auto":
            prefs.stt_language = None
            db.commit()
            logger.info(f"STT language set to auto-detect for user {prefs.user_id}")
            return "STT language set to auto-detect."

        if lang_code not in SUPPORTED_LANGUAGES:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return f"Invalid language code '{lang_code}'. Available: {codes}, auto"

        prefs.stt_language = lang_code
        db.commit()
        lang_name = LANGUAGE_NAMES.get(lang_code, lang_code)
        logger.info(f"STT language set to {lang_code} for user {prefs.user_id}")
        return f"STT language set to {lang_name}."

    else:
        return "Unknown STT command. Use '/stt lang [code]' or '/stt lang auto'."


def handle_clean_command(
    db: Session,
    user_id: str,
    whatsapp_jid: str,
    level: str = "messages",
) -> str:
    """Delete user data based on the specified level.

    Levels:
        - "messages": Delete conversation messages only.
        - "data": Delete messages + conversation-scoped KB documents/files.
        - "all": Delete messages + docs/files + clear core memories + reset preferences.

    Args:
        db: Database session
        user_id: User UUID string
        whatsapp_jid: WhatsApp JID for the conversation
        level: Clean level - "messages", "data", or "all"

    Returns:
        Response message
    """
    level = level.strip().lower()
    valid_levels = {"messages", "data", "all"}
    if level not in valid_levels:
        return f"Invalid clean level '{level}'. Use 'messages', 'data', or 'all'."

    message_count = (
        db.query(ConversationMessage)
        .filter(ConversationMessage.user_id == user_id)
        .delete(synchronize_session=False)
    )
    # A group's topic summaries are made from its messages: they go with them.
    db.query(GroupTopic).filter(GroupTopic.user_id == user_id).delete(synchronize_session=False)
    db.query(GroupTopicCursor).filter(GroupTopicCursor.user_id == user_id).delete(
        synchronize_session=False
    )
    # Bug reports copy the chat (messages, traceback, the agent's write-up);
    # /clean removes those too and keeps only the reports' metadata.
    scrub_user_reports(db, user_id)

    doc_count = 0
    files_to_delete: list[Path] = []
    if level in ("data", "all"):
        upload_dir = Path(settings.kb_upload_dir)
        docs_to_delete = (
            db.query(KnowledgeBaseDocument)
            .filter(
                KnowledgeBaseDocument.whatsapp_jid == whatsapp_jid,
                KnowledgeBaseDocument.is_conversation_scoped == True,  # noqa: E712
            )
            .all()
        )
        doc_count = len(docs_to_delete)
        files_to_delete = [upload_dir / doc.filename for doc in docs_to_delete]

        for doc in docs_to_delete:
            db.delete(doc)

    had_memories = False
    had_prefs_changes = False
    cancelled_tasks = 0
    if level == "all":
        mem = get_or_create_core_memory(db, user_id)
        had_memories = bool(mem.content)
        if mem.content:
            mem.content = ""
        # A full reset leaves nothing for /memories undo to bring back.
        mem.previous_content = None
        mem.content_trusted = True

        prefs = get_or_create_preferences(db, user_id)
        had_prefs_changes = (
            prefs.tts_enabled or prefs.tts_language != "en" or prefs.stt_language is not None
        )
        prefs.tts_enabled = False
        prefs.tts_language = "en"
        prefs.stt_language = None

        # A full reset also stops everything this chat scheduled.
        cancelled_tasks = cancel_chat_tasks(db, user_id)

    user = db.get(User, user_id)
    if user is not None:
        for hook in on_user_clean_hooks():
            hook(db, user, level)

    db.commit()

    # Delete files AFTER successful commit so a rollback doesn't orphan them.
    if level in ("data", "all"):
        for file_path in files_to_delete:
            if file_path.exists():
                try:
                    file_path.unlink()
                    logger.debug(f"Deleted file: {file_path}")
                except Exception as e:
                    logger.warning(f"Failed to delete file {file_path}: {e}")

    if level == "messages":
        if message_count == 0:
            return "No messages found to delete."
        logger.info(f"Clean [messages] for user {user_id}: {message_count} messages deleted")
        return f"Deleted {message_count} messages."

    if level == "data":
        if message_count == 0 and doc_count == 0:
            return "No messages or documents found to delete."
        parts = []
        if message_count > 0:
            parts.append(f"{message_count} messages")
        if doc_count > 0:
            parts.append(f"{doc_count} documents")
        summary = " and ".join(parts)
        logger.info(f"Clean [data] for user {user_id}: {summary} deleted")
        return f"Deleted {summary}. Conversation data cleared."

    # level == "all"
    if (
        message_count == 0
        and doc_count == 0
        and not had_memories
        and not had_prefs_changes
        and not cancelled_tasks
    ):
        return "Nothing to reset. Your account is already clean."
    logger.info(f"Clean [all] for user {user_id}: full reset")
    return (
        "Full reset complete. All messages, documents, memories, preferences and "
        "scheduled tasks have been cleared."
    )


def set_broadcast_opt_out(db: Session, user_id: str, opt_out: bool) -> bool | None:
    """Set a chat's broadcast opt-out flag; returns the previous value (None = no user).

    Shared by `/broadcast` and the `settings` agent tool (`announcements`). On a
    group row it is the group's flag — callers enforce the admin check.
    """
    user = db.get(User, user_id)
    if user is None:
        return None
    previous = bool(user.broadcast_opt_out)
    if previous != opt_out:
        user.broadcast_opt_out = opt_out
        db.commit()
        logger.info(f"Broadcast opt-out set to {opt_out} for user {user_id}")
    return previous


def _handle_broadcast_command(
    db: Session,
    user_id: str,
    parts: list[str],
    *,
    is_group: bool = False,
    is_group_admin: bool | None = None,
) -> str:
    """Handle /broadcast [on|off] [number].

    Not in ADMIN_ONLY_COMMANDS: anyone may read the state. In a group only an
    admin may change it (fail closed: anything but an explicit True is refused),
    since the flag is the whole group's. With a number it stops or restarts only
    that scheduled send (``scheduled_sends/opt_out.py``); without one it is the
    global switch, which also stops every scheduled send.
    """
    from .scheduled_sends.opt_out import describe_subscriptions

    action = parts[1].lower() if len(parts) >= 2 else ""
    # A third token is a send number only when it is ASCII digits; anything else
    # (a trailing @mention, "please", "²") is ignored and the global switch runs.
    third = parts[2] if len(parts) > 2 else ""
    number_arg = int(third) if third.isascii() and third.isdigit() else None
    subject = "This group" if is_group else "You"
    if action in ("on", "off"):
        if is_group and is_group_admin is not True:
            return "Only group admins can use this command."
        if number_arg is not None:
            return _set_one_send(db, user_id, number_arg, action == "on", subject)
        previous = set_broadcast_opt_out(db, user_id, opt_out=action == "off")
        if previous is None:
            return "Sorry, I couldn't update that setting. Please try again."
        if action == "off":
            return (
                f"Done. {subject} won't receive update announcements anymore. "
                "Send /broadcast on to get them again."
            )
        return (
            f"Done. {subject} will receive update announcements again. "
            "Send /broadcast off to stop them."
        )

    user = db.get(User, user_id)
    status = "off" if user is not None and user.broadcast_opt_out else "on"
    whose = " for this group" if is_group else ""
    text = (
        f"Update announcements are currently {status}{whose}. "
        "Use '/broadcast on' or '/broadcast off'."
    )
    listing = describe_subscriptions(db, user) if user is not None else ""
    return f"{text}\n\n{listing}" if listing else text


def _set_one_send(db: Session, user_id: str, number: int, subscribed: bool, subject: str) -> str:
    """``/broadcast off|on <number>``: one scheduled send for this chat."""
    from .scheduled_sends.opt_out import find_send, set_send_opt_out

    user = db.get(User, user_id)
    if user is None:
        return "Sorry, I couldn't update that setting. Please try again."
    send = find_send(db, number)
    if send is None:
        return f"There is no scheduled message {number}. Send /broadcast to see the list."
    if send.status == "finished":
        return f"Scheduled message {send.number} ({send.name}) has ended; nothing more will come."
    set_send_opt_out(db, send, user, opt_out=not subscribed)
    if not subscribed:
        return (
            f"Done. {subject} won't receive scheduled message {send.number} ({send.name}) "
            f"anymore. Send /broadcast on {send.number} to get it again."
        )
    reply = f"Done. {subject} will receive scheduled message {send.number} ({send.name}) again."
    if user.broadcast_opt_out:
        reply += " Announcements are off overall: send /broadcast on to receive them."
    return reply


def _handle_memories_command(db: Session, user_id: str, parts: list[str]) -> str:
    """Handle /memories commands."""
    sub = parts[1].lower() if len(parts) >= 2 else ""
    if sub == "clear":
        mem = get_or_create_core_memory(db, user_id)
        if not mem.content:
            return "No core memories to clear."
        mem.previous_content = mem.content
        mem.content = ""
        mem.content_trusted = True  # an admin chose this state
        db.commit()
        logger.info(f"Cleared core memory for user {user_id}")
        return "Core memories cleared. Send /memories undo to bring them back."

    if sub == "undo":
        # One level: swap the document with its backup, so a second undo
        # re-applies it. In a group the backup is the last trusted state
        # (agent/tools/memory.py backup_after_save).
        mem = get_or_create_core_memory(db, user_id)
        if mem.previous_content is None or mem.previous_content == mem.content:
            return "Nothing to undo."
        mem.content, mem.previous_content = mem.previous_content, mem.content
        mem.content_trusted = True  # an admin chose this state
        db.commit()
        logger.info(f"Undid the last core memory change for user {user_id}")
        if not mem.content:
            return "Undone. Core memories are now empty."
        return f"Undone. Your core memories are now:\n\n{mem.content}"

    mem = get_or_create_core_memory(db, user_id)
    if not mem.content:
        return (
            "No core memories saved yet.\n\n"
            "The AI will automatically save important facts about you during conversations."
        )

    return f"Your core memories:\n\n{mem.content}"


# Commands that require group admin privileges (kept for callers/imports that
# still name it; the live rule is each command's ``admin_only`` flag).
# (/broadcast is not here: reading it is open, its handler gates on/off.)
ADMIN_ONLY_COMMANDS = {"/clean", "/tts", "/stt", "/settings", "/memories"}


# ---------------------------------------------------------------------------
# Async command registry
# ---------------------------------------------------------------------------

CommandHandler = Callable[[CommandCall], Awaitable[CommandResult]]


@dataclass
class _RegisteredCommand:
    name: str
    handler: CommandHandler
    admin_only: bool
    help_key: str | None


_COMMANDS: dict[str, _RegisteredCommand] = {}
_ALIASES: dict[str, str] = {}


def _norm(name: str) -> str:
    return name.strip().lower()


def register_command(
    name: str,
    handler: CommandHandler,
    *,
    admin_only: bool = False,
    help_key: str | None = None,
) -> None:
    """Register a slash command (names may have two words; the longest prefix wins)."""
    key = _norm(name)
    if not key.startswith("/"):
        raise ValueError(f"command '{name}' must start with '/'")
    if key in _COMMANDS:
        raise ValueError(f"command '{key}' is already registered")
    _COMMANDS[key] = _RegisteredCommand(key, handler, admin_only, help_key)


def register_alias(alias: str, target: str) -> None:
    """Map an alias prefix onto another command (e.g. ``/avisos`` -> ``/broadcast``)."""
    key = _norm(alias)
    if not key.startswith("/"):
        raise ValueError(f"alias '{alias}' must start with '/'")
    if key in _COMMANDS:
        raise ValueError(f"alias '{key}' clashes with a registered command")
    _ALIASES[key] = _norm(target)


def _resolve_alias(message: str) -> str:
    """Rewrite a leading alias to its target (longest alias prefix first)."""
    lowered = message.lower()
    for alias in sorted(_ALIASES, key=len, reverse=True):
        if lowered == alias or lowered.startswith(alias + " "):
            return _ALIASES[alias] + message[len(alias) :]
    return message


def _match_command(message: str) -> tuple[_RegisteredCommand, list[str]] | None:
    lowered = message.lower()
    for name in sorted(_COMMANDS, key=len, reverse=True):
        if lowered == name or lowered.startswith(name + " "):
            rest = message[len(name) :].split()
            return _COMMANDS[name], rest
    return None


# -- core command handlers ---------------------------------------------------


async def _cmd_help(call: CommandCall) -> CommandResult:
    return CommandResult(_get_help_text())


async def _cmd_settings(call: CommandCall) -> CommandResult:
    prefs = get_or_create_preferences(call.db, call.user_id)
    return CommandResult(settings_view(call.db, call.user_id, prefs))


async def _cmd_tts(call: CommandCall) -> CommandResult:
    prefs = get_or_create_preferences(call.db, call.user_id)
    return CommandResult(_handle_tts_command(call.db, prefs, ["/tts", *call.args.split()]))


async def _cmd_stt(call: CommandCall) -> CommandResult:
    prefs = get_or_create_preferences(call.db, call.user_id)
    return CommandResult(_handle_stt_command(call.db, prefs, ["/stt", *call.args.split()]))


async def _cmd_clean(call: CommandCall) -> CommandResult:
    level = call.args.split()[0].lower() if call.args.split() else "messages"
    return CommandResult(
        handle_clean_command(call.db, call.user_id, call.whatsapp_jid, level=level)
    )


async def _cmd_memories(call: CommandCall) -> CommandResult:
    return CommandResult(
        _handle_memories_command(call.db, call.user_id, ["/memories", *call.args.split()])
    )


async def _cmd_broadcast(call: CommandCall) -> CommandResult:
    return CommandResult(
        _handle_broadcast_command(
            call.db,
            call.user_id,
            ["/broadcast", *call.args.split()],
            is_group=call.conversation_type == "group",
            is_group_admin=call.is_group_admin,
        )
    )


register_command("/help", _cmd_help, help_key="help")
register_command("/settings", _cmd_settings, admin_only=True, help_key="settings")
register_command("/tts", _cmd_tts, admin_only=True, help_key="tts")
register_command("/stt", _cmd_stt, admin_only=True, help_key="stt")
register_command("/clean", _cmd_clean, admin_only=True, help_key="clean")
register_command("/memories", _cmd_memories, admin_only=True, help_key="memories")
register_command("/broadcast", _cmd_broadcast, help_key="broadcast")
register_alias("/memories desfazer", "/memories undo")


def self_check() -> list[str]:
    """Problems with the registered commands and aliases (empty = ok)."""
    problems: list[str] = []
    for alias, target in _ALIASES.items():
        head = target.split()[0]
        if head not in _COMMANDS:
            problems.append(f"alias '{alias}' targets unknown command '{head}'")
    return problems


async def parse_and_execute(
    db: Session,
    user_id: str,
    whatsapp_jid: str,
    message: str,
    conversation_type: str = "private",
    is_group_admin: bool | None = None,
    *,
    redis=None,
    sender_jid: str | None = None,
    sender_name: str | None = None,
) -> CommandResult | None:
    """Parse and run a command message; ``None`` means it is not a command.

    Strips leading @mentions and a ``/cmd@BotName`` suffix, resolves aliases,
    picks the longest registered command prefix, enforces the fail-closed group
    admin rule, then awaits the handler.
    """
    cleaned_message = normalize_command(message)

    if not cleaned_message.startswith("/"):
        return None

    cleaned_message = _resolve_alias(cleaned_message)
    command = cleaned_message.split()[0].lower()

    logger.info(f"Processing command '{command}' for user {user_id}")

    matched = _match_command(cleaned_message)
    if matched is None:
        return CommandResult(f"Unknown command '{command}'. Use /help to see available commands.")

    registered, args = matched

    # In groups, restrict admin-only commands to group admins. FAIL CLOSED: anything
    # but an explicit True is refused. The old `is False` check let a client that
    # omitted the field (Telegram never sent it; a failed Baileys groupMetadata
    # fetch leaves it unset) through, so any member could e.g. `/clean all` a group.
    if conversation_type == "group" and registered.admin_only and is_group_admin is not True:
        return CommandResult("Only group admins can use this command.")

    call = CommandCall(
        db=db,
        redis=redis,
        user_id=user_id,
        whatsapp_jid=whatsapp_jid,
        args=" ".join(args),
        conversation_type=conversation_type,
        is_group_admin=is_group_admin,
        sender_jid=sender_jid,
        sender_name=sender_name,
    )
    return await registered.handler(call)
