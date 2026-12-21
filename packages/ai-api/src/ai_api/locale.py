"""User-facing strings, keyed and localized.

Core ships English (``en``) and Brazilian Portuguese (``pt-BR``). The language
is chosen once from ``settings.bot_locale``; a plugin may override any string
for a locale with ``Registry.texts(locale, mapping)``.

Use ``t("key", name=value)`` at the call site. Placeholders use ``str.format``
syntax. A missing key falls back to English and then to the key itself, which
is loud enough to notice in development without crashing a reply.
"""

from __future__ import annotations

from .config import settings
from .plugins import active

_STRINGS: dict[str, dict[str, str]] = {
    "en": {
        # -- settings ------------------------------------------------------
        "settings.header": "Your current settings:",
        "settings.tts": "TTS: {status}",
        "settings.tts_lang": "TTS Language: {lang}",
        "settings.stt_lang": "STT Language: {lang}",
        "settings.announcements": "Update announcements: {status}",
        "settings.footer": "Use /help to see available commands.",
        # -- shared words --------------------------------------------------
        "status.enabled": "enabled",
        "status.disabled": "disabled",
        "status.on": "on",
        "status.off": "off",
        "status.auto_detect": "auto-detect",
        "language.en": "English",
        "language.es": "Spanish",
        "language.pt": "Portuguese",
        "language.fr": "French",
        "language.de": "German",
        # -- help ----------------------------------------------------------
        "help.header": "Available commands:",
        "help.settings": "/settings - Show current settings",
        "help.tts": (
            "/tts on - Enable voice responses\n"
            "/tts off - Disable voice responses\n"
            "/tts lang [code] - Set TTS language"
        ),
        "help.stt": (
            "/stt lang [code] - Set transcription language\n"
            "/stt lang auto - Use auto-detection for STT"
        ),
        "help.clean": (
            "/clean - Delete conversation messages\n"
            "/clean data - Delete messages + conversation documents\n"
            "/clean all - Full reset (messages, documents, memories, preferences, scheduled tasks)"
        ),
        "help.memories": (
            "/memories - Show saved core memories\n"
            "/memories clear - Delete all core memories\n"
            "/memories undo - Undo the last change to core memories"
        ),
        "help.broadcast": (
            "/broadcast - Show whether update announcements are on\n"
            "/broadcast off - Stop receiving update announcements (groups: admins only)\n"
            "/broadcast on - Receive update announcements again (groups: admins only)\n"
            "/broadcast off [number] - Stop only one scheduled message (its number is in its footer)"
        ),
        "help.link": (
            "/link - Get a code to link this account to your other platform (WhatsApp ↔ Telegram)\n"
            "/link [code] - Enter a code from the other platform to complete linking"
        ),
        "help.linkphone": "/linkphone - (Telegram) Link by sharing your phone number instead of a code",
        "help.unlink": "/unlink - Unlink your accounts",
        "help.help": "/help - Show this message",
        "help.reminders": (
            'Reminders: just ask, e.g. "remind me tomorrow at 9:00 to call Ana" '
            'or "list my reminders".'
        ),
        "help.language_codes": "Language codes: {codes}",
        # -- tts -----------------------------------------------------------
        "tts.current": "TTS is currently {status}. Use '/tts on', '/tts off', or '/tts lang [code]'.",
        "tts.on": "TTS has been enabled. I will now respond with voice messages.",
        "tts.off": "TTS has been disabled. I will respond with text only.",
        "tts.lang_current": (
            "Current TTS language: {lang}. Usage: /tts lang [code]. Available: {codes}"
        ),
        "tts.lang_invalid": "Invalid language code '{code}'. Available: {codes}",
        "tts.lang_set": "TTS language set to {lang}.",
        "tts.unknown": "Unknown TTS command. Use '/tts on', '/tts off', or '/tts lang [code]'.",
        # -- stt -----------------------------------------------------------
        "stt.current": (
            "STT language is currently: {lang}. Use '/stt lang [code]' or '/stt lang auto'."
        ),
        "stt.lang_current": (
            "Current STT language: {lang}. Usage: /stt lang [code|auto]. Available: {codes}"
        ),
        "stt.lang_auto": "STT language set to auto-detect.",
        "stt.lang_invalid": "Invalid language code '{code}'. Available: {codes}, auto",
        "stt.lang_set": "STT language set to {lang}.",
        "stt.unknown": "Unknown STT command. Use '/stt lang [code]' or '/stt lang auto'.",
        # -- clean ---------------------------------------------------------
        "clean.invalid_level": "Invalid clean level '{level}'. Use 'messages', 'data', or 'all'.",
        "clean.none_messages": "No messages found to delete.",
        "clean.none_data": "No messages or documents found to delete.",
        "clean.messages_one": "1 message deleted.",
        "clean.messages_many": "{count} messages deleted.",
        "clean.messages_plain": "{count} messages",
        "clean.and": "{left} and {right}",
        "clean.data_summary": "Deleted {summary}. Conversation data cleared.",
        "clean.nothing_reset": "Nothing to reset. Your account is already clean.",
        "clean.data_both": "{messages} and {documents} removed. Conversation data removed.",
        "clean.data_messages": "{messages} {verb}. Conversation data removed.",
        "clean.data_docs": "{documents} {verb}. Conversation data removed.",
        "clean.doc_one": "1 document",
        "clean.doc_many": "{count} documents",
        "clean.verb_deleted_m": "deleted",
        "clean.verb_deleted_f": "deleted",
        "clean.all": (
            "Full reset. All messages, documents, memories, preferences, and scheduled "
            "tasks have been removed."
        ),
        # -- memories ------------------------------------------------------
        "memories.none": "No core memories to clear.",
        "memories.cleared": "Core memories cleared. Send /memories undo to bring them back.",
        "memories.undo_nothing": "Nothing to undo.",
        "memories.undone_empty": "Undone. Core memories are now empty.",
        "memories.undone_body": "Undone. Your core memories are now:\n\n{content}",
        "memories.list": "Your core memories:\n\n{content}",
        "memories.empty_prompt": (
            "No core memories saved yet.\n\n"
            "The AI will automatically save important facts about you during conversations."
        ),
        # -- broadcast -----------------------------------------------------
        "broadcast.failed": "Sorry, I couldn't update that setting. Please try again.",
        "broadcast.subject_you": "You",
        "broadcast.subject_group": "This group",
        "broadcast.off": (
            "Done. {subject} won't receive update announcements anymore. "
            "Send /broadcast on to get them again."
        ),
        "broadcast.on": (
            "Done. {subject} will receive update announcements again. "
            "Send /broadcast off to stop them."
        ),
        "broadcast.status": (
            "Update announcements are currently {status}{whose}. "
            "Use '/broadcast on' or '/broadcast off'."
        ),
        "broadcast.whose_group": " for this group",
        "broadcast.no_send": "There is no scheduled message {number}. Send /broadcast to see the list.",
        "broadcast.send_ended": (
            "Scheduled message {number} ({name}) has ended; nothing more will come."
        ),
        "broadcast.send_off": (
            "Done. {subject} won't receive scheduled message {number} ({name}) anymore. "
            "Send /broadcast on {number} to get it again."
        ),
        "broadcast.send_on": (
            "Done. {subject} will receive scheduled message {number} ({name}) again."
        ),
        "broadcast.send_on_note": (
            " Announcements are off overall: send /broadcast on to receive them."
        ),
        "broadcast.sends_header": "Scheduled messages:",
        "broadcast.send_state_on": "on",
        "broadcast.send_state_off": "off",
        "broadcast.sends_hint": (
            "Send /broadcast off <number> or /broadcast on <number> for just one of them."
        ),
        # -- command dispatch ---------------------------------------------
        "admin.refusal": "Only group administrators can use this command.",
        "cmd.not_admin": "Only group administrators can use this command.",
        "cmd.admin_unknown": (
            "I couldn't confirm whether you are a group administrator. "
            "Please try again in a moment."
        ),
        "confirm.word": "confirm {nonce}",
        "group.admin_refusal": (
            "Only a group admin can {what}. An admin can ask me, or send {command}."
        ),
        "group.admin_refusal_no_cmd": "Only a group admin can {what}. An admin can ask me.",
        "group.confirm_notice_group": (
            "⚠️ Confirmation needed: to {summary}, a group admin must reply {words}"
        ),
        "group.confirm_notice_private": (
            "⚠️ Confirmation needed: to {summary}, reply here with {words}"
        ),
        "group.confirm_failed": (
            "I couldn't set up the confirmation for that, so I didn't do it. Please try again."
        ),
        "group.what.read_settings": "read this group's settings",
        "group.what.voice_settings": "change this group's voice settings",
        "group.what.transcription_settings": "change this group's transcription settings",
        "group.what.announcements": "turn announcements on or off for this group",
        "group.what.scheduled_messages": "turn scheduled messages on or off for this group",
        "group.what.clean_data": "delete this group's data",
        "group.what.clean_messages": "delete this group's conversation history",
        "group.what.clean_data_level": "delete this group's history and documents",
        "group.what.clean_all": (
            "delete everything about this group (history, documents, notes, settings)"
        ),
        "group.what.memory_wipe": "remove most of this group's memory",
        "group.what.manage_tasks": "schedule or cancel messages for this group",
        "group.summary.announcements_on": "turn announcements on for this group",
        "group.summary.announcements_off": "turn announcements off for this group",
        "group.summary.send_on": "turn scheduled message {number} on for this group",
        "group.summary.send_off": "turn scheduled message {number} off for this group",
        "group.summary.cancel_task": "cancel scheduled task {task_id}",
        "group.summary.change_task": "change scheduled task {task_id}",
        "group.summary.update_task": (
            "change scheduled task {task_id} (schedule: {schedule}, text: {text})"
        ),
        "group.summary.create_task": "schedule {kind} ({schedule}): {text}",
        "group.kind.reminder": "a reminder",
        "group.kind.agent": "an agent task",
        "group.target.this_group": " for this group",
        "group.target.named_group": ' for the group "{group_name}"',
        "group.sender_unknown": (
            "I can't tell who is asking, so I won't do that. Please try again."
        ),
        "cmd.unknown": "Unknown command '{command}'. Use /help to see the available commands.",
        # -- linking -------------------------------------------------------
        "link.locked": "Too many failed link attempts. Please try again in a few minutes.",
        "link.platform_web": "the web app",
        "link.telegram_tip": (
            "\n\nTip: on Telegram you can also send `/linkphone` and share your number "
            "instead of using a code."
        ),
        "link.invalid_code": (
            "That link code is invalid or has expired. Run `/link` on the other platform "
            "to get a fresh code."
        ),
        "link.malformed": "That link code is malformed. Try generating a new one.",
        "link.same_platform": (
            "You already used this code on the same platform. Run `/link` on the OTHER "
            "platform to get a code, then enter it here."
        ),
        "link.same_platform_source": (
            "Both sides of a link must be on different platforms (WhatsApp, Telegram, or the web app)."
        ),
        "link.source_gone": (
            "The user that generated this code no longer exists. Generate a new code and try again."
        ),
        "link.already_linked": (
            "One of these accounts is already linked. Run `/unlink` on it first, then re-link."
        ),
        "link.failed": "Sorry, linking failed due to a database error. Please try again.",
        "link.success": (
            "Linked successfully. Your WhatsApp and Telegram conversations now share the same memory."
        ),
        "link.success_web": (
            "Linked successfully. The web app now shares your {other} conversation and memory."
        ),
        "link.private_only": "Linking is only available in private chats.",
        "link.no_terminal": "Linking isn't available in the terminal chat.",
        "unlink.failed": "Sorry, unlinking failed due to a database error. Please try again.",
        "unlink.done": (
            "Unlinked. Future messages on the other platform will start a fresh conversation."
        ),
        "unlink.none": "No active link to remove.",
        "unlink.success": "Linked successfully.",
        "unlink.link_failed": "Link failed.",
        "link.already_linked_hint": (
            "Your accounts are already linked. Run `/unlink` first if you want to re-link. "
            "To add the web app, run `/link` there and enter the code here."
        ),
        "link.web_history_note": (
            "Note: this web conversation's history will be discarded; the app then shares "
            "your WhatsApp/Telegram conversation and memory."
        ),
        "link.where_any": "On WhatsApp or Telegram",
        "link.where_other": "On {other} (or in the web app)",
        "link.other_history_note": (
            "Note: any prior conversation history on the other platform will be discarded."
        ),
        "link.code": "Your link code is `{code}`.\n\n{where}, send `/link {code}` within 10 minutes.\n\n{note}",
        # -- phone auto-link (linkphone) --------------------------------
        "linkphone.already_linked": (
            "Your accounts are already linked. Send `/unlink` to link a different one."
        ),
        "linkphone.telegram_only": "Linking by phone number is only available on Telegram.",
        "linkphone.not_you": "That contact isn't you. Tap the button to share your own phone number.",
        "linkphone.bad_phone": "I couldn't read that phone number. You can link manually with `/link`.",
        "linkphone.no_match": (
            "I couldn't find a WhatsApp account with that number. If you use a "
            "different number there, link with `/link` instead."
        ),
        "linkphone.ambiguous": (
            "More than one account uses that number. To be safe, please link manually with `/link`."
        ),
        "linkphone.already_linked_other": (
            "That WhatsApp account is already linked to another Telegram account. "
            "Send `/unlink` there first."
        ),
        "linkphone.discarded": (
            "\n\nYour {count} earlier message(s) here on Telegram were discarded."
        ),
        # -- errors / notices ---------------------------------------------
        "error.generic": (
            "Sorry, something went wrong while processing your message. Please try again."
        ),
        "error.document_failed": (
            "Sorry, I couldn't process your document '{filename}'. Please try uploading it again."
        ),
        "document.agent_prompt": (
            "I have uploaded a document called '{filename}'. It is being processed in the "
            "background and is not searchable yet. Acknowledge it briefly: I'll see a ✅ "
            "reaction on my message when it's ready (❌ if it fails), and then I can ask "
            "questions about it."
        ),
        "document.ready_prompt": (
            "I attached a document called '{filename}' again. It is already indexed in this "
            "chat's knowledge base: use search_knowledge_base to answer from its content, "
            "not from its filename or from what was said before."
        ),
        "document.ack": (
            "I have uploaded a document called '{filename}'. It is being processed; "
            "I'll let you know when it's ready."
        ),
        "document.only_pdf": "Only PDF documents are supported.",
        "document.not_pdf": "That file is not a PDF.",
        "document.unreadable": ("I couldn't read the attached document. Please send it again."),
        "document.chat_pdf_too_large": (
            "That PDF is too large ({size_mb:.1f} MB). The limit for a PDF sent in chat is "
            "{max_mb} MB."
        ),
        "document.pdf_in_flight": (
            "A PDF from this chat is still being processed. Send this one once it finishes."
        ),
        "pdf.scanned_notice": (
            "I couldn't read the PDF '{filename}': it looks like a scanned document "
            "with no selectable text. If you can, send a version with text (not "
            "scanned) or a shorter excerpt."
        ),
        "notice.expired": "Sorry, I couldn't answer your message in time. Please send it again.",
        "location.marker": "[Location: {latitude}, {longitude}]",
        "weather.code.0": "Clear sky",
        "weather.code.1": "Mainly clear",
        "weather.code.2": "Partly cloudy",
        "weather.code.3": "Overcast",
        "weather.code.45": "Foggy",
        "weather.code.48": "Depositing rime fog",
        "weather.code.51": "Light drizzle",
        "weather.code.53": "Moderate drizzle",
        "weather.code.55": "Dense drizzle",
        "weather.code.61": "Slight rain",
        "weather.code.63": "Moderate rain",
        "weather.code.65": "Heavy rain",
        "weather.code.71": "Slight snow",
        "weather.code.73": "Moderate snow",
        "weather.code.75": "Heavy snow",
        "weather.code.80": "Slight rain showers",
        "weather.code.81": "Moderate rain showers",
        "weather.code.82": "Violent rain showers",
        "weather.code.95": "Thunderstorm",
        "weather.code.96": "Thunderstorm with slight hail",
        "weather.code.99": "Thunderstorm with heavy hail",
        "weather.wind.N": "north",
        "weather.wind.NNE": "north-northeast",
        "weather.wind.NE": "northeast",
        "weather.wind.ENE": "east-northeast",
        "weather.wind.E": "east",
        "weather.wind.ESE": "east-southeast",
        "weather.wind.SE": "southeast",
        "weather.wind.SSE": "south-southeast",
        "weather.wind.S": "south",
        "weather.wind.SSW": "south-southwest",
        "weather.wind.SW": "southwest",
        "weather.wind.WSW": "west-southwest",
        "weather.wind.W": "west",
        "weather.wind.WNW": "west-northwest",
        "weather.wind.NW": "northwest",
        "weather.wind.NNW": "north-northwest",
        "pdf.interrupted": (
            "Processing was interrupted repeatedly (worker restarted or ran out of memory)."
        ),
        "reply.image_link": "[Image couldn't be sent: {url}]",
        "reply_media.image_sent": "[Image sent]",
        "reply_media.image_sent_caption": "[Image sent: {caption}]",
        # -- traces --------------------------------------------------------
        "trace.tool_header": "Tool calls:",
        "trace.result_not_kept": (
            "(result not kept in the history; call the tool again if you need it)"
        ),
        "trace.call_made": (
            "(called in this reply; the result was not kept in the history, see the reply. "
            "Do not repeat it without a new request.)"
        ),
        "trace.result_omitted": "(result omitted: old reply; call the tool again if you need it)",
        "trace.truncated": "…[truncated]",
        "prompt.whole_override": "Whole prompt (override)",
        "trace.no_repeat": "Do not repeat it without a new request.)",
        "trace.override": "Whole prompt (override)",
        # -- effective prompt (titles only; the model sees the bodies) ------
        "prompt.hook.base": "Base prompt",
        "prompt.hook.formatting": "Formatting",
        "prompt.hook.language": "Language",
        "prompt.hook.shared_groups": "Shared groups",
        "prompt.hook.bug_reports": "Bug reports",
        "prompt.hook.current_date": "Current date",
        "prompt.hook.core_memory": "Core memory",
        "prompt.section.identity": "Identity",
        "prompt.section.tone": "Tone",
        "prompt.section.tools": "Tool rules",
        "prompt.section.bursts": "Message bursts",
        "prompt.section.operator": "Operator instructions",
        # -- scheduled sends ----------------------------------------------
        "sched.once": "Once",
        "sched_agent.rules": (
            "[AUTOMATIC TASK: SCHEDULED MESSAGE]\n"
            "This is not a message from a person: it is a message the bot's operators "
            "scheduled. The text you answer is sent to the chat exactly as it is.\n\n"
            "Fixed rules (they take precedence over the instructions below):\n"
            "1. Numbers, dates and facts come only from your tools in this run, or from "
            "calculate on them. Never estimate or invent them.\n"
            "2. If you can't write the message safely (the data you need failed or isn't "
            "available), answer exactly {silent} and nothing else.\n"
            "3. Answer only with the message text, no comments about the task, in at most "
            "about 1500 characters, in the language the instructions are written in.\n"
            '4. Chat markup only: *bold* with one asterisk, _italic_, lists with "- ". '
            "No Markdown headings, tables or [text](url) links."
        ),
        "sched_agent.audience_group": "Audience: a group chat. Address the group, not one person.",
        "sched_agent.audience_private": "Audience: a private chat with one person.",
        "sched_agent.rewrite": (
            "\n\nThe previous version was rejected: {found}. Write it again without that."
        ),
        "sched_agent.silent": "SILENT",
        "sched_agent.silent_envio": "SILENT|SEM_ENVIO",
        "sched_agent.multi_summary": (
            "(Scheduled message \u00ab{name}\u00bb: {count} versions, one per region and chat type)"
        ),
        "guardrail.link": "link",
        "guardrail.email": "e-mail",
        "guardrail.phone_or_document": "phone number or document",
        "guardrail.prompt_contains": "The prompt contains {reasons}",
        "tool.settings.send_unknown": (
            "There is no scheduled message {number}. /broadcast shows the list."
        ),
        "tool.settings.send_finished": (
            "Scheduled message {number} ({name}) has ended; nothing more will come."
        ),
        "tool.settings.send_on": "Scheduled message {number} ({name}) is on again for {target}.",
        "tool.settings.send_off": (
            "Scheduled message {number} ({name}) is now off for {target}. "
            "(/broadcast on {number} turns it back on.)"
        ),
        # -- scheduled-task notices ----------------------------------------
        "scheduled_notice.label": "Schedule #{id} ({schedule}{where})",
        "scheduled_notice.where_group": ", in the group “{name}”",
        "scheduled_notice.where_group_anon": ", in the group",
        "scheduled_notice.why": " Reason: {reason}",
        "scheduled_notice.last": " Last reason: {reason}",
        "scheduled_notice.count_attempts": "it failed on every attempt",
        "scheduled_notice.count_recurring": "it failed {count} times in a row",
        "scheduled_notice.hint_dm": (
            "To change the text or the time, or cancel, ask me specifying #{id}."
        ),
        "scheduled_notice.hint_group": (
            "To change the text or the time, or cancel, ask in the group{here} (admins only)."
        ),
        "scheduled_notice.hint_here": ", or here naming the group and #{id}",
        "scheduled_notice.limit": " If it fails {count} times in a row, it will be disabled.",
        "scheduled_notice.first": (
            "⚠️ {label} could not be done now and nothing was sent.{why} {hint}{limit}"
        ),
        "scheduled_notice.disabled": (
            "{label} was disabled: {count} without sending anything.{last} "
            "To resume, fix the cause and create a new schedule."
        ),
        # -- openai-compatible API ----------------------------------------
        "openai.too_many_keys": "Too many invalid API key attempts.",
        "openai.invalid_key": "Invalid or missing API key.",
        "openai.text_only": "Only text messages are supported.",
        "openai.last_user": (
            "The last message must be a user message. Background tasks such as titles, "
            "tags, follow-ups, or autocomplete are not supported."
        ),
        "openai.background": (
            "Background tasks (titles, tags, follow-ups, autocomplete) are not supported; "
            "turn them off in your client."
        ),
        "openai.empty": "The message is empty.",
        "openai.too_long": "The message is too long (max {max} characters).",
        "openai.failed": "The assistant failed to answer. Please try again.",
        "openai.slow": (
            "The assistant is taking too long. Its answer will be in the conversation; "
            "send the request again to read it."
        ),
        "openai.disconnected": "Client disconnected.",
        "openai.internal": "Internal server error.",
        # -- agent tools ---------------------------------------------------
        "tool.whatsapp.private_only": "This tool only works in a private chat.",
        "tool.whatsapp.not_found": "I couldn't find that WhatsApp contact.",
        "group_context.attribution": "📩 {label} asked me to send this message:",
        "tool.settings.send_toggle": (
            "Pass enabled=false to stop scheduled message {number} or enabled=true to restart it."
        ),
        "tool.settings.announcements_toggle": (
            "Pass enabled=true to receive announcements or enabled=false to stop them."
        ),
        "tool.settings.unknown_action": (
            'Unknown action. Use "show", "tts", "stt" or "announcements".'
        ),
        "tool.settings.show_failed": "Failed to retrieve settings. Please try again.",
        "tool.settings.invalid_language": "Invalid language code '{language}'. Available: {codes}",
        "tool.settings.tts_on": "TTS enabled",
        "tool.settings.tts_off": "TTS disabled",
        "tool.settings.tts_language": "TTS language set to {language}",
        "tool.settings.no_changes": (
            "No changes specified. Provide 'enabled' and/or 'language' to update TTS settings."
        ),
        "tool.settings.tts_failed": "Failed to update TTS settings. Please try again.",
        "tool.settings.stt_always": (
            "Nothing changed: voice messages are always transcribed; transcription can't be "
            'turned off. Pass language ({codes}) or "auto" to auto-detect.'
        ),
        "tool.settings.stt_auto": "STT language set to auto-detect.",
        "tool.settings.invalid_language_stt": (
            "Invalid language code '{language}'. Available: {codes}, auto"
        ),
        "tool.settings.stt_language": "STT language set to {language}.",
        "tool.settings.stt_failed": "Failed to update STT settings. Please try again.",
        "tool.settings.announcements_app": (
            "Announcements are only sent on WhatsApp and Telegram, never to this app."
        ),
        "tool.settings.announcements_failed": (
            "Failed to update the announcement setting. Please try again."
        ),
        "tool.settings.target_group": "this group",
        "tool.settings.target_you": "you",
        "tool.settings.ann_already_on": "Announcements were already on for {target}; nothing changed.",
        "tool.settings.ann_on_again": (
            "Announcements are on again for {target}. (/broadcast off stops them.)"
        ),
        "tool.settings.ann_already_off": (
            "Announcements were already off for {target}; nothing changed."
        ),
        "tool.settings.ann_off": (
            "Announcements are now off for {target}. (/broadcast on turns them back on.)"
        ),
        # -- weather -------------------------------------------------------
        "weather.clear": "clear",
        "weather.cloudy": "cloudy",
        "weather.fog": "fog",
        "weather.drizzle": "drizzle",
        "weather.rain": "rain",
        "weather.snow": "snow",
        "weather.thunderstorm": "thunderstorm",
    },
    "pt-BR": {
        # -- settings ------------------------------------------------------
        "settings.header": "Suas configurações atuais:",
        "settings.tts": "TTS: {status}",
        "settings.tts_lang": "Idioma do TTS: {lang}",
        "settings.stt_lang": "Idioma do STT: {lang}",
        "settings.announcements": "Avisos de novidades: {status}",
        "settings.footer": (
            "Você pode alterar essas configurações conversando normalmente ou use /help "
            "para ver os comandos."
        ),
        # -- shared words --------------------------------------------------
        "status.enabled": "ativado",
        "status.disabled": "desativado",
        "status.on": "ativados",
        "status.off": "desativados",
        "status.auto_detect": "detecção automática",
        "language.en": "Inglês",
        "language.es": "Espanhol",
        "language.pt": "Português",
        "language.fr": "Francês",
        "language.de": "Alemão",
        # -- help ----------------------------------------------------------
        "help.header": "Comandos disponíveis:",
        "help.settings": "/settings - Ver configurações atuais",
        "help.tts": (
            "/tts on - Ativar respostas em voz\n"
            "/tts off - Desativar respostas em voz\n"
            "/tts lang [code] - Definir idioma do TTS"
        ),
        "help.stt": (
            "/stt lang [code] - Definir idioma da transcrição\n"
            "/stt lang auto - Usar detecção automática para o STT"
        ),
        "help.clean": (
            "/clean - Deletar mensagens da conversa\n"
            "/clean data - Deletar mensagens + documentos da conversa\n"
            "/clean all - Reset completo (mensagens, documentos, memórias, preferências, "
            "tarefas agendadas)"
        ),
        "help.memories": (
            "/memories - Ver memórias salvas\n"
            "/memories clear - Deletar todas as memórias\n"
            "/memories undo - Desfazer a última mudança nas memórias"
        ),
        "help.broadcast": (
            "/broadcast - Ver se os avisos de novidades estão ativos\n"
            "/broadcast off - Parar de receber avisos de novidades (grupos: só admins)\n"
            "/broadcast on - Voltar a receber avisos de novidades (grupos: só admins)\n"
            "/broadcast off [número] - Parar só um envio programado (o número vem no rodapé)"
        ),
        "help.link": (
            "/link - Gerar um código para vincular esta conta à sua conta na outra "
            "plataforma (WhatsApp ↔ Telegram)\n"
            "/link [code] - Informar o código gerado na outra plataforma para concluir "
            "a vinculação"
        ),
        "help.linkphone": (
            "/linkphone - (Telegram) Vincular compartilhando seu número de telefone "
            "em vez de um código"
        ),
        "help.unlink": "/unlink - Desvincular suas contas",
        "help.help": "/help - Mostrar esta mensagem",
        "help.reminders": (
            'Lembretes: é só pedir, ex.: "me lembra amanhã às 9 de ligar pra Ana" '
            'ou "quais são meus lembretes?".'
        ),
        "help.language_codes": "Códigos de idioma: {codes}",
        # -- tts -----------------------------------------------------------
        "tts.current": (
            "TTS está atualmente {status}. Use '/tts on', '/tts off' ou '/tts lang [code]'."
        ),
        "tts.on": "TTS ativado. Agora vou responder com mensagens de voz.",
        "tts.off": "TTS desativado. Vou responder apenas com texto.",
        "tts.lang_current": (
            "Idioma atual do TTS: {lang}. Uso: /tts lang [code]. Disponíveis: {codes}"
        ),
        "tts.lang_invalid": "Código de idioma inválido '{code}'. Disponíveis: {codes}",
        "tts.lang_set": "Idioma do TTS definido para {lang}.",
        "tts.unknown": (
            "Comando TTS desconhecido. Use '/tts on', '/tts off' ou '/tts lang [code]'."
        ),
        # -- stt -----------------------------------------------------------
        "stt.current": ("Idioma atual do STT: {lang}. Use '/stt lang [code]' ou '/stt lang auto'."),
        "stt.lang_current": (
            "Idioma atual do STT: {lang}. Uso: /stt lang [code|auto]. Disponíveis: {codes}"
        ),
        "stt.lang_auto": "Idioma do STT definido para detecção automática.",
        "stt.lang_invalid": "Código de idioma inválido '{code}'. Disponíveis: {codes}, auto",
        "stt.lang_set": "Idioma do STT definido para {lang}.",
        "stt.unknown": ("Comando STT desconhecido. Use '/stt lang [code]' ou '/stt lang auto'."),
        # -- clean ---------------------------------------------------------
        "clean.invalid_level": (
            "Nível de limpeza inválido '{level}'. Use 'messages', 'data' ou 'all'."
        ),
        "clean.none_messages": "Nenhuma mensagem encontrada para deletar.",
        "clean.none_data": "Nenhuma mensagem ou documento encontrado para deletar.",
        "clean.messages_one": "1 mensagem deletada.",
        "clean.messages_many": "{count} mensagens deletadas.",
        "clean.messages_plain": "{count} mensagens",
        "clean.and": "{left} e {right}",
        "clean.data_summary": "{summary} removidos. Dados da conversa removidos.",
        "clean.nothing_reset": "Nada para resetar. Sua conta já está limpa.",
        "clean.data_both": "{messages} e {documents} removidos. Dados da conversa removidos.",
        "clean.data_messages": "{messages} {verb}. Dados da conversa removidos.",
        "clean.data_docs": "{documents} {verb}. Dados da conversa removidos.",
        "clean.doc_one": "1 documento",
        "clean.doc_many": "{count} documentos",
        "clean.verb_deleted_m": "deletado",
        "clean.verb_deleted_f": "deletada",
        "clean.all": (
            "Reset completo. Todas as mensagens, documentos, memórias, preferências e "
            "tarefas agendadas foram removidos."
        ),
        # -- memories ------------------------------------------------------
        "memories.none": "Não há memórias para limpar.",
        "memories.cleared": "Memórias removidas. Envie /memories undo para trazê-las de volta.",
        "memories.undo_nothing": "Nada para desfazer.",
        "memories.undone_empty": "Desfeito. As memórias agora estão vazias.",
        "memories.undone_body": "Desfeito. Suas memórias agora são:\n\n{content}",
        "memories.list": "Suas memórias:\n\n{content}",
        "memories.empty_prompt": (
            "Nenhuma memória salva ainda.\n\n"
            "O bot vai salvar automaticamente fatos importantes sobre você durante as conversas."
        ),
        # -- broadcast -----------------------------------------------------
        "broadcast.failed": "Desculpe, não consegui atualizar essa configuração. Tente novamente.",
        "broadcast.subject_you": "Você",
        "broadcast.subject_group": "Este grupo",
        "broadcast.off": (
            "Pronto. {subject} não vai mais receber avisos de novidades. "
            "Envie /broadcast on para voltar a receber."
        ),
        "broadcast.on": (
            "Pronto. {subject} vai voltar a receber avisos de novidades. "
            "Envie /broadcast off para parar."
        ),
        "broadcast.status": (
            "Os avisos de novidades estão {status}{whose}. Use '/broadcast on' ou '/broadcast off'."
        ),
        "broadcast.whose_group": " para este grupo",
        "broadcast.no_send": ("Não existe o envio {number}. Envie /broadcast para ver a lista."),
        "broadcast.send_ended": ("O envio {number} ({name}) terminou; não há mais mensagens dele."),
        "broadcast.send_off": (
            "Pronto. {subject} não vai mais receber o envio {number} ({name}). "
            "Envie /broadcast on {number} para recebê-lo novamente."
        ),
        "broadcast.send_on": ("Pronto. {subject} vai voltar a receber o envio {number} ({name})."),
        "broadcast.send_on_note": (
            " Os avisos estão desligados no geral; envie /broadcast on para recebê-los."
        ),
        "broadcast.sends_header": "Mensagens programadas:",
        "broadcast.send_state_on": "ativo",
        "broadcast.send_state_off": "inativo",
        "broadcast.sends_hint": (
            "Envie /broadcast off <número> ou /broadcast on <número> para só um deles."
        ),
        # -- command dispatch ---------------------------------------------
        "admin.refusal": "Apenas administradores do grupo podem usar este comando.",
        "cmd.not_admin": "Apenas administradores do grupo podem usar este comando.",
        "cmd.admin_unknown": (
            "Não consegui confirmar se você é administrador do grupo. Tente de novo em instantes."
        ),
        "confirm.word": "confirmar {nonce}",
        "group.admin_refusal": (
            "Só um administrador do grupo pode {what}. Um administrador pode "
            "me pedir, ou enviar {command}."
        ),
        "group.admin_refusal_no_cmd": (
            "Só um administrador do grupo pode {what}. Um administrador pode me pedir."
        ),
        "group.confirm_notice_group": (
            "⚠️ Confirmação necessária: para {summary}, um administrador do grupo "
            "deve responder {words}"
        ),
        "group.confirm_notice_private": (
            "⚠️ Confirmação necessária: para {summary}, responda aqui com {words}"
        ),
        "group.confirm_failed": (
            "Não consegui preparar a confirmação disso, então não fiz. Tente novamente."
        ),
        "group.what.read_settings": "ler as configurações deste grupo",
        "group.what.voice_settings": "alterar as configurações de voz deste grupo",
        "group.what.transcription_settings": "alterar as configurações de transcrição deste grupo",
        "group.what.announcements": "ativar ou desativar os avisos deste grupo",
        "group.what.scheduled_messages": "ativar ou desativar os avisos programados deste grupo",
        "group.what.clean_data": "apagar os dados deste grupo",
        "group.what.clean_messages": "apagar o histórico de conversa deste grupo",
        "group.what.clean_data_level": "apagar o histórico e os documentos deste grupo",
        "group.what.clean_all": (
            "apagar tudo sobre este grupo (histórico, documentos, notas, configurações)"
        ),
        "group.what.memory_wipe": "remover a maior parte da memória deste grupo",
        "group.what.manage_tasks": "agendar ou cancelar mensagens deste grupo",
        "group.summary.announcements_on": "ativar os avisos deste grupo",
        "group.summary.announcements_off": "desativar os avisos deste grupo",
        "group.summary.send_on": "ativar o envio programado {number} para este grupo",
        "group.summary.send_off": "desativar o envio programado {number} para este grupo",
        "group.summary.cancel_task": "cancelar a tarefa agendada {task_id}",
        "group.summary.change_task": "alterar a tarefa agendada {task_id}",
        "group.summary.update_task": (
            "alterar a tarefa agendada {task_id} (horário: {schedule}, texto: {text})"
        ),
        "group.summary.create_task": "agendar {kind} ({schedule}): {text}",
        "group.kind.reminder": "um lembrete",
        "group.kind.agent": "uma tarefa automatizada",
        "group.target.this_group": " para este grupo",
        "group.target.named_group": ' para o grupo "{group_name}"',
        "group.sender_unknown": (
            "Não consigo saber quem está pedindo, então não vou fazer isso. Tente de novo."
        ),
        "cmd.unknown": "Comando desconhecido '{command}'. Use /help para ver os comandos disponíveis.",
        # -- linking -------------------------------------------------------
        "link.locked": (
            "Muitas tentativas de vinculação falharam. Tente novamente em alguns minutos."
        ),
        "link.platform_web": "o aplicativo web",
        "link.telegram_tip": (
            "\n\nDica: no Telegram você também pode enviar `/linkphone` e compartilhar "
            "seu número em vez de usar um código."
        ),
        "link.invalid_code": (
            "Esse código de vinculação é inválido ou expirou. Envie `/link` na outra "
            "plataforma para gerar um novo código."
        ),
        "link.malformed": "Esse código de vinculação está malformado. Gere um novo.",
        "link.same_platform": (
            "Você usou esse código na mesma plataforma. Envie `/link` na OUTRA plataforma "
            "para gerar um código e depois informe-o aqui."
        ),
        "link.same_platform_source": (
            "Os dois lados da vinculação precisam estar em plataformas diferentes "
            "(WhatsApp, Telegram ou o aplicativo web)."
        ),
        "link.source_gone": (
            "O usuário que gerou este código não existe mais. Gere um novo código e "
            "tente novamente."
        ),
        "link.already_linked": (
            "Uma dessas contas já está vinculada. Envie `/unlink` nela primeiro e depois "
            "vincule novamente."
        ),
        "link.failed": (
            "Desculpe, a vinculação falhou por um erro no banco de dados. Tente novamente."
        ),
        "link.success": (
            "Contas vinculadas com sucesso! Suas conversas do WhatsApp e do Telegram "
            "agora compartilham a mesma memória."
        ),
        "link.success_web": (
            "Contas vinculadas com sucesso! O aplicativo web agora compartilha a conversa "
            "e a memória do seu {other}."
        ),
        "link.private_only": "A vinculação de contas só funciona em conversa privada.",
        "link.no_terminal": "A vinculação de contas não está disponível no chat de terminal.",
        "unlink.failed": (
            "Desculpe, não consegui desvincular por um erro no banco de dados. Tente novamente."
        ),
        "unlink.done": (
            "Contas desvinculadas. As próximas mensagens na outra plataforma começarão "
            "uma conversa separada."
        ),
        "unlink.none": "Não há nenhuma vinculação ativa para remover.",
        "unlink.success": "Contas vinculadas com sucesso.",
        "unlink.link_failed": "A vinculação falhou.",
        "link.already_linked_hint": (
            "Suas contas já estão vinculadas. Envie `/unlink` primeiro se quiser vincular "
            "outra. Para incluir o aplicativo web, envie `/link` nele e informe o código aqui."
        ),
        "link.web_history_note": (
            "Atenção: o histórico desta conversa no aplicativo web será descartado; depois "
            "disso o aplicativo compartilha a conversa e a memória do seu WhatsApp/Telegram."
        ),
        "link.where_any": "No WhatsApp ou no Telegram",
        "link.where_other": "No {other} (ou no aplicativo web)",
        "link.other_history_note": (
            "Atenção: o histórico de conversa que existir na outra plataforma será descartado."
        ),
        "link.code": (
            "Seu código de vinculação é `{code}`.\n\n{where}, envie `/link {code}` em até "
            "10 minutos.\n\n{note}"
        ),
        # -- phone auto-link (linkphone) --------------------------------
        "linkphone.already_linked": (
            "Suas contas já estão vinculadas. Envie `/unlink` para vincular outra."
        ),
        "linkphone.telegram_only": (
            "A vinculação por número de telefone só está disponível no Telegram."
        ),
        "linkphone.not_you": (
            "Esse contato não é você. Toque no botão para compartilhar seu próprio "
            "número de telefone."
        ),
        "linkphone.bad_phone": (
            "Não consegui ler esse número de telefone. Você pode vincular manualmente com `/link`."
        ),
        "linkphone.no_match": (
            "Não encontrei nenhuma conta do WhatsApp com esse número. Se você usa "
            "outro número lá, vincule com `/link`."
        ),
        "linkphone.ambiguous": (
            "Mais de uma conta usa esse número. Para segurança, vincule manualmente com `/link`."
        ),
        "linkphone.already_linked_other": (
            "Essa conta do WhatsApp já está vinculada a outra conta do Telegram. "
            "Envie `/unlink` nela primeiro."
        ),
        "linkphone.discarded": (
            "\n\nSuas {count} mensagens anteriores aqui no Telegram foram descartadas."
        ),
        # -- errors / notices ---------------------------------------------
        "error.generic": ("Desculpe, algo deu errado ao processar sua mensagem. Tente novamente."),
        "error.document_failed": (
            "Desculpe, não consegui processar seu documento '{filename}'. Tente enviá-lo novamente."
        ),
        "document.agent_prompt": (
            "Enviei um documento chamado '{filename}'. Ele está sendo processado em segundo "
            "plano e ainda não é pesquisável. Confirme brevemente: vou ver uma reação ✅ na "
            "minha mensagem quando estiver pronto (❌ se falhar), e então poderei fazer "
            "perguntas sobre ele."
        ),
        "document.ready_prompt": (
            "Anexei novamente um documento chamado '{filename}'. Ele já está indexado na "
            "base de conhecimento deste chat: use search_knowledge_base para responder a "
            "partir do conteúdo dele, não do nome do arquivo nem do que foi dito antes."
        ),
        "document.ack": (
            "Recebi um documento chamado '{filename}'. Ele está sendo processado; aviso "
            "quando estiver pronto."
        ),
        "document.only_pdf": "Só documentos PDF são suportados.",
        "document.not_pdf": "Esse arquivo não é um PDF.",
        "document.unreadable": (
            "Não consegui ler o documento anexado. Envie-o novamente, por favor."
        ),
        "document.chat_pdf_too_large": (
            "Esse PDF é grande demais ({size_mb:.1f} MB). O limite para um PDF enviado no "
            "chat é {max_mb} MB."
        ),
        "document.pdf_in_flight": (
            "Um PDF deste chat ainda está sendo processado. Envie este quando ele terminar."
        ),
        "pdf.scanned_notice": (
            "Não consegui ler o PDF '{filename}': parece um documento digitalizado, "
            "sem texto selecionável. Se puder, envie uma versão com texto (não "
            "digitalizada) ou um trecho mais curto."
        ),
        "notice.expired": (
            "Desculpe, não consegui responder sua mensagem a tempo. Envie-a novamente."
        ),
        "location.marker": "[Localização: {latitude}, {longitude}]",
        "weather.code.0": "Céu limpo",
        "weather.code.1": "Predomínio de sol",
        "weather.code.2": "Parcialmente nublado",
        "weather.code.3": "Nublado",
        "weather.code.45": "Neblina",
        "weather.code.48": "Neblina com geada",
        "weather.code.51": "Garoa fraca",
        "weather.code.53": "Garoa moderada",
        "weather.code.55": "Garoa forte",
        "weather.code.61": "Chuva fraca",
        "weather.code.63": "Chuva moderada",
        "weather.code.65": "Chuva forte",
        "weather.code.71": "Neve fraca",
        "weather.code.73": "Neve moderada",
        "weather.code.75": "Neve forte",
        "weather.code.80": "Pancadas de chuva fracas",
        "weather.code.81": "Pancadas de chuva moderadas",
        "weather.code.82": "Pancadas de chuva fortes",
        "weather.code.95": "Trovoada",
        "weather.code.96": "Trovoada com granizo leve",
        "weather.code.99": "Trovoada com granizo forte",
        "weather.wind.N": "norte",
        "weather.wind.NNE": "norte-nordeste",
        "weather.wind.NE": "nordeste",
        "weather.wind.ENE": "leste-nordeste",
        "weather.wind.E": "leste",
        "weather.wind.ESE": "leste-sudeste",
        "weather.wind.SE": "sudeste",
        "weather.wind.SSE": "sul-sudeste",
        "weather.wind.S": "sul",
        "weather.wind.SSW": "sul-sudoeste",
        "weather.wind.SW": "sudoeste",
        "weather.wind.WSW": "oeste-sudoeste",
        "weather.wind.W": "oeste",
        "weather.wind.WNW": "oeste-noroeste",
        "weather.wind.NW": "noroeste",
        "weather.wind.NNW": "norte-noroeste",
        "pdf.interrupted": (
            "O processamento foi interrompido repetidamente (worker reiniciado ou sem memória)."
        ),
        "reply.image_link": "[Não foi possível enviar a imagem: {url}]",
        "reply_media.image_sent": "[Imagem enviada]",
        "reply_media.image_sent_caption": "[Imagem enviada: {caption}]",
        # -- traces --------------------------------------------------------
        "trace.tool_header": "Chamadas de ferramentas:",
        "trace.result_not_kept": (
            "(resultado não mantido no histórico; chame a ferramenta novamente se precisar)"
        ),
        "trace.call_made": (
            "(chamada nesta resposta; o resultado não foi mantido no histórico, veja a "
            "resposta. Não repita sem um novo pedido.)"
        ),
        "trace.result_omitted": (
            "(resultado omitido: resposta antiga; chame a ferramenta novamente se precisar)"
        ),
        "trace.truncated": "…[truncado]",
        "prompt.whole_override": "Prompt completo (substituição)",
        "trace.no_repeat": "Não repita sem um novo pedido.)",
        "trace.override": "Prompt completo (substituição)",
        # -- effective prompt (titles only; the model sees the bodies) ------
        "prompt.hook.base": "Prompt base",
        "prompt.hook.formatting": "Formatação",
        "prompt.hook.language": "Idioma",
        "prompt.hook.shared_groups": "Grupos compartilhados",
        "prompt.hook.bug_reports": "Relatórios de bug",
        "prompt.hook.current_date": "Data de hoje",
        "prompt.hook.core_memory": "Memória da conversa",
        "prompt.section.identity": "Identidade",
        "prompt.section.tone": "Tom",
        "prompt.section.tools": "Regras de ferramentas",
        "prompt.section.bursts": "Mensagens em rajada",
        "prompt.section.operator": "Instruções do operador",
        # -- scheduled sends ----------------------------------------------
        "sched.once": "Uma vez",
        "sched_agent.rules": (
            "[TAREFA AUTOMÁTICA: MENSAGEM AGENDADA]\n"
            "Esta não é uma mensagem de uma pessoa: é uma mensagem agendada pelos "
            "operadores do bot. O texto que você responder é enviado ao chat exatamente "
            "como está.\n\n"
            "Regras fixas (têm prioridade sobre as instruções abaixo):\n"
            "1. Números, datas e fatos vêm apenas das suas ferramentas nesta execução, ou "
            "de calculate sobre eles. Nunca estime ou invente.\n"
            "2. Se não puder escrever a mensagem com segurança (os dados necessários "
            "falharam ou não estão disponíveis), responda exatamente {silent} e nada mais.\n"
            "3. Responda apenas com o texto da mensagem, sem comentários sobre a tarefa, "
            "com no máximo cerca de 1500 caracteres, no idioma em que as instruções estão "
            "escritas.\n"
            "4. Apenas marcação de chat: *negrito* com um asterisco, _itálico_, listas com "
            '"- ". Sem títulos Markdown, tabelas ou links [texto](url).'
        ),
        "sched_agent.audience_group": (
            "Público: um chat de grupo. Dirija-se ao grupo, não a uma pessoa."
        ),
        "sched_agent.audience_private": "Público: um chat privado com uma pessoa.",
        "sched_agent.rewrite": (
            "\n\nA versão anterior foi rejeitada: {found}. Escreva novamente sem isso."
        ),
        "sched_agent.silent": "SILENT",
        "sched_agent.silent_envio": "SILENT|SEM_ENVIO",
        "sched_agent.multi_summary": (
            "(Envio programado \u00ab{name}\u00bb: {count} vers\u00f5es, uma por regi\u00e3o e tipo de conversa)"
        ),
        "guardrail.link": "link",
        "guardrail.email": "e-mail",
        "guardrail.phone_or_document": "n\u00famero de telefone ou documento",
        "guardrail.prompt_contains": "O prompt cont\u00e9m {reasons}",
        "tool.settings.send_unknown": (
            "N\u00e3o existe envio programado {number}. /broadcast mostra a lista."
        ),
        "tool.settings.send_finished": (
            "O envio programado {number} ({name}) terminou; nada mais ser\u00e1 enviado."
        ),
        "tool.settings.send_on": (
            "O envio programado {number} ({name}) est\u00e1 ativo de novo para {target}."
        ),
        "tool.settings.send_off": (
            "O envio programado {number} ({name}) est\u00e1 desativado para {target}. "
            "(/broadcast on {number} ativa de novo.)"
        ),
        "tool.settings.target_group": "este grupo",
        "tool.settings.target_you": "voc\u00ea",
        # -- scheduled-task notices ----------------------------------------
        "scheduled_notice.label": "O agendamento #{id} ({schedule}{where})",
        "scheduled_notice.where_group": ", no grupo “{name}”",
        "scheduled_notice.where_group_anon": ", no grupo",
        "scheduled_notice.why": " Motivo: {reason}",
        "scheduled_notice.last": " Último motivo: {reason}",
        "scheduled_notice.count_attempts": "falhou nas tentativas",
        "scheduled_notice.count_recurring": "falhou {count} vezes seguidas",
        "scheduled_notice.hint_dm": (
            "Para mudar o texto ou o horário, ou cancelar, me peça informando o #{id}."
        ),
        "scheduled_notice.hint_group": (
            "Para mudar o texto ou o horário, ou cancelar, peça no grupo{here} (só administradores)."
        ),
        "scheduled_notice.hint_here": ", ou aqui citando o nome do grupo e o #{id}",
        "scheduled_notice.limit": " Se falhar {count} vezes seguidas, ele será desativado.",
        "scheduled_notice.first": (
            "⚠️ {label} não pôde ser feito agora e nada foi enviado.{why} {hint}{limit}"
        ),
        "scheduled_notice.disabled": (
            "{label} foi desativado: {count} sem enviar nada.{last} "
            "Para voltar a enviar, corrija a causa e crie um novo agendamento."
        ),
        # -- openai-compatible API ----------------------------------------
        "openai.too_many_keys": "Muitas tentativas de chave de API inválida.",
        "openai.invalid_key": "Chave de API inválida ou ausente.",
        "openai.text_only": "Apenas mensagens de texto são suportadas.",
        "openai.last_user": (
            "A última mensagem deve ser do usuário. Tarefas em segundo plano, como títulos, "
            "tags, follow-ups ou autocomplete, não são suportadas."
        ),
        "openai.background": (
            "Tarefas em segundo plano (títulos, etiquetas, acompanhamentos, preenchimento "
            "automático) não são suportadas; desative-as no seu cliente."
        ),
        "openai.empty": "A mensagem está vazia.",
        "openai.too_long": "A mensagem é longa demais (máximo de {max} caracteres).",
        "openai.failed": "O assistente não conseguiu responder. Tente novamente.",
        "openai.slow": (
            "O assistente está demorando. A resposta estará na conversa; envie o pedido "
            "novamente para lê-la."
        ),
        "openai.disconnected": "Cliente desconectado.",
        "openai.internal": "Erro interno do servidor.",
        # -- agent tools ---------------------------------------------------
        "tool.whatsapp.private_only": "Esta ferramenta só funciona em conversa privada.",
        "tool.whatsapp.not_found": "Não encontrei esse contato do WhatsApp.",
        "group_context.attribution": "📩 {label} pediu para eu enviar esta mensagem:",
        "tool.settings.send_toggle": (
            "Passe enabled=false para parar a mensagem agendada {number} ou enabled=true para "
            "reiniciá-la."
        ),
        "tool.settings.announcements_toggle": (
            "Passe enabled=true para receber avisos ou enabled=false para pará-los."
        ),
        "tool.settings.unknown_action": (
            'Ação desconhecida. Use "show", "tts", "stt" ou "announcements".'
        ),
        "tool.settings.show_failed": ("Não consegui recuperar as configurações. Tente novamente."),
        "tool.settings.invalid_language": (
            "Código de idioma inválido '{language}'. Disponíveis: {codes}"
        ),
        "tool.settings.tts_on": "TTS ativado",
        "tool.settings.tts_off": "TTS desativado",
        "tool.settings.tts_language": "Idioma do TTS definido para {language}",
        "tool.settings.no_changes": (
            "Nenhuma mudança especificada. Informe 'enabled' e/ou 'language' para atualizar o TTS."
        ),
        "tool.settings.tts_failed": "Não consegui atualizar o TTS. Tente novamente.",
        "tool.settings.stt_always": (
            "Nada mudou: mensagens de voz são sempre transcritas; a transcrição não pode ser "
            'desativada. Passe o idioma ({codes}) ou "auto" para detectar automaticamente.'
        ),
        "tool.settings.stt_auto": "Idioma do STT definido para detecção automática.",
        "tool.settings.invalid_language_stt": (
            "Código de idioma inválido '{language}'. Disponíveis: {codes}, auto"
        ),
        "tool.settings.stt_language": "Idioma do STT definido para {language}.",
        "tool.settings.stt_failed": "Não consegui atualizar o STT. Tente novamente.",
        "tool.settings.announcements_app": (
            "Avisos só são enviados no WhatsApp e no Telegram, nunca para este aplicativo."
        ),
        "tool.settings.announcements_failed": (
            "Não consegui atualizar a configuração de avisos. Tente novamente."
        ),
        "tool.settings.ann_already_on": "Os avisos já estavam ativos para {target}; nada mudou.",
        "tool.settings.ann_on_again": (
            "Os avisos estão ativos novamente para {target}. (/broadcast off os para.)"
        ),
        "tool.settings.ann_already_off": "Os avisos já estavam desativados para {target}; nada mudou.",
        "tool.settings.ann_off": (
            "Os avisos agora estão desativados para {target}. (/broadcast on os reativa.)"
        ),
        # -- weather -------------------------------------------------------
        "weather.clear": "céu limpo",
        "weather.cloudy": "nublado",
        "weather.fog": "neblina",
        "weather.drizzle": "garoa",
        "weather.rain": "chuva",
        "weather.snow": "neve",
        "weather.thunderstorm": "tempestade",
    },
}


def _catalog(locale: str) -> dict[str, str]:
    return _STRINGS.get(locale) or _STRINGS["en"]


def t(key: str, **values: object) -> str:
    """Return the string for ``key`` in the configured locale.

    Plugin overrides win over the core catalog for the same locale; a key that
    is missing there falls back to English, then to the key itself.
    """
    locale = settings.bot_locale or "en"
    template = active().text_overrides().get(locale, {}).get(key)
    if template is None:
        template = _catalog(locale).get(key)
    if template is None:
        template = _STRINGS["en"].get(key, key)
    if not values:
        return template
    try:
        return template.format(**values)
    except (KeyError, IndexError):
        return template
