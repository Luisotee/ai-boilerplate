"""
Chat command parser and executor for conversation preferences.

Handles commands like /settings, /tts on, /stt lang es, etc.
Commands are intercepted before reaching the AI agent.
"""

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
from .locale import t
from .logger import logger
from .plugins import CommandCall, CommandResult, on_user_clean_hooks
from .services.bug_reports import scrub_user_reports
from .services.scheduled_tasks import cancel_chat_tasks

# Supported language codes
SUPPORTED_LANGUAGES = {"en", "es", "pt", "fr", "de"}


def language_name(code: str | None) -> str:
    """Display name of a language code in the configured locale."""
    if not code:
        return t("status.auto_detect")
    return t(f"language.{code}")


def strip_leading_mentions(message: str) -> str:
    """Strip @mentions from the beginning of message for command parsing.

    Handles group chat messages where users mention the bot before commands,
    e.g., "@BotName /settings" -> "/settings". One linear pass over the string:
    the regex it replaces (`^(@\\S+\\s*)+`) backtracks exponentially on
    adversarial input, and group text comes straight from users.
    """
    index = 0
    length = len(message)
    while index < length and message[index] == "@":
        # A mention runs to the next whitespace (a `@` inside it stays part of
        # the same token, as `\S+` did).
        end = index + 1
        while end < length and not message[end].isspace():
            end += 1
        if end == index + 1:
            break  # a bare '@' is not a mention
        following = end
        while following < length and message[following].isspace():
            following += 1
        if following < length and message[following] == "@":
            index = following
            continue
        return message[following:].strip()
    return message[index:].strip()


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
    tts_status = t("status.enabled") if prefs.tts_enabled else t("status.disabled")
    tts_lang = language_name(prefs.tts_language)
    stt_lang = language_name(prefs.stt_language)

    lines = [
        t("settings.header"),
        f"- {t('settings.tts', status=tts_status)}",
        f"- {t('settings.tts_lang', lang=tts_lang)}",
        f"- {t('settings.stt_lang', lang=stt_lang)}",
    ]
    if broadcast_opt_out is not None:
        status = t("status.off") if broadcast_opt_out else t("status.on")
        lines.append(f"- {t('settings.announcements', status=status)}")
    lines += ["", t("settings.footer")]
    return "\n".join(lines)


_CORE_HELP_KEYS = ("settings", "tts", "stt", "clean", "memories", "broadcast")


def _get_help_text() -> str:
    """Return help text with the core commands plus any the plugin registered."""
    lang_codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
    blocks = [t("help.header"), ""]
    blocks.extend(t(f"help.{key}") for key in _CORE_HELP_KEYS)
    blocks.append(t("help.link"))
    blocks.append(t("help.linkphone"))
    blocks.append(t("help.unlink"))
    for command in _COMMANDS.values():
        key = command.help_key
        if key and key not in _CORE_HELP_KEYS and key != "help":
            blocks.append(t(f"help.{key}"))
    blocks.append(t("help.help"))
    blocks += ["", t("help.reminders"), "", t("help.language_codes", codes=lang_codes)]
    return "\n".join(blocks)


def _handle_tts_command(db: Session, prefs: ConversationPreferences, parts: list[str]) -> str:
    """Handle /tts commands."""
    if len(parts) < 2:
        status = t("status.enabled") if prefs.tts_enabled else t("status.disabled")
        return t("tts.current", status=status)

    action = parts[1].lower()

    if action == "on":
        prefs.tts_enabled = True
        db.commit()
        logger.info(f"TTS enabled for user {prefs.user_id}")
        return t("tts.on")

    elif action == "off":
        prefs.tts_enabled = False
        db.commit()
        logger.info(f"TTS disabled for user {prefs.user_id}")
        return t("tts.off")

    elif action == "lang":
        if len(parts) < 3:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return t("tts.lang_current", lang=language_name(prefs.tts_language), codes=codes)

        lang_code = parts[2].lower()
        if lang_code not in SUPPORTED_LANGUAGES:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return t("tts.lang_invalid", code=lang_code, codes=codes)

        prefs.tts_language = lang_code
        db.commit()
        logger.info(f"TTS language set to {lang_code} for user {prefs.user_id}")
        return t("tts.lang_set", lang=language_name(lang_code))

    else:
        return t("tts.unknown")


def _handle_stt_command(db: Session, prefs: ConversationPreferences, parts: list[str]) -> str:
    """Handle /stt commands."""
    if len(parts) < 2:
        return t("stt.current", lang=language_name(prefs.stt_language))

    action = parts[1].lower()

    if action == "lang":
        if len(parts) < 3:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return t("stt.lang_current", lang=language_name(prefs.stt_language), codes=codes)

        lang_code = parts[2].lower()

        if lang_code == "auto":
            prefs.stt_language = None
            db.commit()
            logger.info(f"STT language set to auto-detect for user {prefs.user_id}")
            return t("stt.lang_auto")

        if lang_code not in SUPPORTED_LANGUAGES:
            codes = ", ".join(sorted(SUPPORTED_LANGUAGES))
            return t("stt.lang_invalid", code=lang_code, codes=codes)

        prefs.stt_language = lang_code
        db.commit()
        logger.info(f"STT language set to {lang_code} for user {prefs.user_id}")
        return t("stt.lang_set", lang=language_name(lang_code))

    else:
        return t("stt.unknown")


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
            return t("clean.none_messages")
        logger.info(f"Clean [messages] for user {user_id}: {message_count} messages deleted")
        return t("clean.messages_many", count=message_count)

    if level == "data":
        if message_count == 0 and doc_count == 0:
            return t("clean.none_data")
        parts = []
        if message_count > 0:
            parts.append(t("clean.messages_plain", count=message_count))
        if doc_count > 0:
            parts.append(
                t("clean.doc_one") if doc_count == 1 else t("clean.doc_many", count=doc_count)
            )
        logger.info(f"Clean [data] for user {user_id}: {message_count} msgs, {doc_count} docs")
        return t(
            "clean.data_summary",
            summary=t("clean.and", left=parts[0], right=parts[1]) if len(parts) == 2 else parts[0],
        )

    # level == "all"
    if (
        message_count == 0
        and doc_count == 0
        and not had_memories
        and not had_prefs_changes
        and not cancelled_tasks
    ):
        return t("clean.nothing_reset")
    logger.info(f"Clean [all] for user {user_id}: full reset")
    return t("clean.all")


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
    subject = t("broadcast.subject_group") if is_group else t("broadcast.subject_you")
    if action in ("on", "off"):
        if is_group and is_group_admin is not True:
            return t("admin.refusal")
        if number_arg is not None:
            return _set_one_send(db, user_id, number_arg, action == "on", subject)
        previous = set_broadcast_opt_out(db, user_id, opt_out=action == "off")
        if previous is None:
            return t("broadcast.failed")
        if action == "off":
            return t("broadcast.off", subject=subject)
        return t("broadcast.on", subject=subject)

    user = db.get(User, user_id)
    status = t("status.off") if user is not None and user.broadcast_opt_out else t("status.on")
    whose = t("broadcast.whose_group") if is_group else ""
    text = t("broadcast.status", status=status, whose=whose)
    listing = describe_subscriptions(db, user) if user is not None else ""
    return f"{text}\n\n{listing}" if listing else text


def _set_one_send(db: Session, user_id: str, number: int, subscribed: bool, subject: str) -> str:
    """``/broadcast off|on <number>``: one scheduled send for this chat."""
    from .scheduled_sends.opt_out import can_reach, find_send, set_send_opt_out

    user = db.get(User, user_id)
    if user is None:
        return t("broadcast.failed")
    send = find_send(db, number)
    # Same audience scoping as the bare listing: a send that cannot reach this
    # chat answers exactly like an unknown number, so probing reveals nothing.
    if send is None or not can_reach(send, user):
        return t("broadcast.no_send", number=number)
    if send.status == "finished":
        return t("broadcast.send_ended", number=send.number, name=send.name)
    set_send_opt_out(db, send, user, opt_out=not subscribed)
    if not subscribed:
        return t("broadcast.send_off", subject=subject, number=send.number, name=send.name)
    reply = t("broadcast.send_on", subject=subject, number=send.number, name=send.name)
    if user.broadcast_opt_out:
        reply += t("broadcast.send_on_note")
    return reply


def _handle_memories_command(db: Session, user_id: str, parts: list[str]) -> str:
    """Handle /memories commands."""
    sub = parts[1].lower() if len(parts) >= 2 else ""
    if sub == "clear":
        mem = get_or_create_core_memory(db, user_id)
        if not mem.content:
            return t("memories.none")
        mem.previous_content = mem.content
        mem.content = ""
        mem.content_trusted = True  # an admin chose this state
        db.commit()
        logger.info(f"Cleared core memory for user {user_id}")
        return t("memories.cleared")

    if sub == "undo":
        # One level: swap the document with its backup, so a second undo
        # re-applies it. In a group the backup is the last trusted state
        # (agent/tools/memory.py backup_after_save).
        mem = get_or_create_core_memory(db, user_id)
        if mem.previous_content is None or mem.previous_content == mem.content:
            return t("memories.undo_nothing")
        mem.content, mem.previous_content = mem.previous_content, mem.content
        mem.content_trusted = True  # an admin chose this state
        db.commit()
        logger.info(f"Undid the last core memory change for user {user_id}")
        if not mem.content:
            return t("memories.undone_empty")
        return t("memories.undone_body", content=mem.content)

    mem = get_or_create_core_memory(db, user_id)
    if not mem.content:
        return t("memories.empty_prompt")

    return t("memories.list", content=mem.content)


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

    # This token is attacker-controlled and lands in a log line: strip control
    # bytes (ESC and friends), which would forge terminal-rendered records.
    safe_command = "".join(ch for ch in command if ch.isprintable())[:32]
    logger.info(f"Processing command '{safe_command}' for user {user_id}")

    matched = _match_command(cleaned_message)
    if matched is None:
        return CommandResult(t("cmd.unknown", command=command))

    registered, args = matched

    # In groups, restrict admin-only commands to group admins. FAIL CLOSED: anything
    # but an explicit True is refused. The old `is False` check let a client that
    # omitted the field (Telegram never sent it; a failed Baileys groupMetadata
    # fetch leaves it unset) through, so any member could e.g. `/clean all` a group.
    if conversation_type == "group" and registered.admin_only and is_group_admin is not True:
        # Two refusals: we know they are not an admin, or we could not find out
        # (lookup failed / older client). Both fail closed; the text says which.
        if is_group_admin is None:
            return CommandResult(t("cmd.admin_unknown"))
        return CommandResult(t("cmd.not_admin"))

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
