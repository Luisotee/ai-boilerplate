"""
Shared-group tools: read from, and relay into, groups the user shares with the bot.

Both tools only work in a PRIVATE chat and only ever touch a group that BOTH the
bot and the requesting user are in. The privacy boundary:

  * the requester's identity is read from THEIR DB row (`deps.user_id`), never
    from tool arguments — the model cannot ask about someone else;
  * membership is re-resolved on every call (Baileys: live, server-side via
    `POST /whatsapp/shared-groups`; Telegram: derived from stored authorship,
    then confirmed live with `getChatMember` before any list, read, search or
    send, failing closed);
  * a group name from the model is only ever matched AGAINST that verified list
    (`_match_shared_group`), so it cannot reach an arbitrary group.

Off by default (`SHARED_GROUP_TOOLS_ENABLED`, hot via /admin): when disabled the
`prepare` hook hides both tools from the model entirely. Group transcripts read
here enter a private conversation's model context — i.e. they are sent to the
LLM provider again, in a new context — which is the trade-off an operator opts
into.
"""

from datetime import UTC, datetime, timedelta

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from ...database import User, get_conversation_messages, is_group_jid
from ...formatting import markdown_to_whatsapp
from ...locale import t
from ...logger import logger
from ...rag.conversation import (
    format_conversation_results,
    format_transcript,
    untrusted_chat_content,
)
from ...rag.conversation import search_conversation_history as search_conversation_fn
from ...runtime_config import runtime_config
from ...services.shared_groups import (
    LiveMembershipError,
    filter_live_members,
    match_shared_group,
    platform_of,
    resolve_shared_groups,
    shared_group_tools_available,
)
from ...whatsapp import WhatsAppNotConnectedError
from ..core import AgentDeps, agent
from ._db import safe_rollback

# Caps only an *explicitly requested* message count, so the agent can't ask for
# an unbounded window. When no limit is passed, get_conversation_messages falls
# back to its own MAX_FLAT_MESSAGES safety cap.
MAX_TRANSCRIPT_LIMIT = 100

CLOUD_UNSUPPORTED = (
    "Group features aren't available on this WhatsApp number: the WhatsApp Cloud API "
    "doesn't give me any group context, so I can't see or post into groups here."
)


async def shared_group_tools_enabled(
    ctx: RunContext[AgentDeps], tool_def: ToolDefinition
) -> ToolDefinition | None:
    """`prepare` hook: show both tools only where they can work
    (`shared_group_tools_available`)."""
    return tool_def if shared_group_tools_available(ctx.deps) else None


def _requester(deps: AgentDeps) -> User | None:
    """The requesting user's own row — the ONLY source of their identity."""
    return deps.db.query(User).filter(User.id == deps.user_id).first()


def _display_subject(subject: str) -> str:
    """A group subject is set by a third party: render it on one printable line so
    it can't forge a tool-result line or extra instructions."""
    cleaned = "".join(ch for ch in subject if ch.isprintable())
    return " ".join(cleaned.split()) or "(unnamed group)"


def _group_row(db, group_jid: str) -> User | None:
    """A group's conversation row, looked up WITHOUT creating one.

    A read must have no side effects, and a group with no row simply has no
    stored messages.
    """
    return db.query(User).filter(User.whatsapp_jid == group_jid).first()


@agent.tool(prepare=shared_group_tools_enabled)
async def get_group_context(
    ctx: RunContext[AgentDeps],
    group_name: str | None = None,
    search_query: str | None = None,
    limit: int | None = None,
    since_hours: int | None = None,
) -> str:
    """
    Read recent activity from groups you and the user share.

    ONLY works in private (1:1) chats. You can ONLY see groups where BOTH you and
    this user are members — never reveal or imply knowledge of any other group.

    On Telegram the list is INCOMPLETE by nature: the Telegram Bot API cannot
    enumerate a group's members, so a shared group only becomes known once the
    user has posted in it while you were present. If the user names a group you
    cannot find, say you have no record of it rather than asserting it does not
    exist or that they are not in it.

    Usage:
    - No group_name: list the groups you share with the user.
    - group_name: read a recent transcript of that group.
    - group_name AND search_query: semantic search within that group's history.

    Transcript mode is chronological. Narrow it with `limit` (last N messages)
    and/or `since_hours` (only messages from the last N hours, e.g. 24 = last
    day); the two combine. Use search_query when looking for a topic.

    Args:
        ctx: Run context with db, user_id, whatsapp_jid and whatsapp_client.
        group_name: Group name/subject to read. Omit to list shared groups.
        search_query: Optional topic to semantically search within the group.
        limit: Optional cap on how many recent messages to return (transcript mode).
        since_hours: Optional window — only messages from the last N hours.
    """
    deps = ctx.deps
    logger.info(
        f"TOOL CALLED: get_group_context group_name={group_name!r} "
        f"search_query={search_query!r} jid={deps.whatsapp_jid}"
    )

    # In a group the bot already has that group's context; this is for 1:1 only.
    if is_group_jid(deps.whatsapp_jid):
        return "This only works in a private chat with me, not inside a group."
    if platform_of(deps.client_id) == "cloud":
        return CLOUD_UNSUPPORTED

    try:
        user = _requester(deps)
        if not user:
            return "I couldn't identify your account."

        # Telegram's derived list never expires: confirm live, so a user who left
        # a group can't keep reading it. Fails closed (LiveMembershipError).
        groups = await filter_live_members(deps, user, await resolve_shared_groups(deps, user))
        if not groups:
            return (
                "I couldn't find any group that you and I are both in. "
                "I can only tell you about groups we share."
            )

        if not group_name:
            names = "\n".join(f"- {_display_subject(g.subject)}" for g in groups)
            return untrusted_chat_content(
                f"Groups we share:\n{names}\n\nWhich one would you like to know about?"
            )

        match = match_shared_group(groups, group_name)
        if not match:
            available = ", ".join(_display_subject(g.subject) for g in groups)
            return untrusted_chat_content(
                f'I couldn\'t find a group we share called "{group_name}". '
                f"The groups we share are: {available}."
            )

        group_user = _group_row(deps.db, match.group_jid)
        if not group_user:
            return f'I don\'t have any stored messages from "{match.subject}" yet.'

        if search_query:
            # Don't silently substitute a recent transcript for a topic search —
            # the agent would summarize it as if the search had run.
            if not deps.embedding_service:
                return (
                    "Topic search isn't available right now. I can show you the recent "
                    f'messages from "{match.subject}" instead, if you like.'
                )
            query_embedding = await deps.embedding_service.generate(
                search_query, task_type="RETRIEVAL_QUERY"
            )
            if not query_embedding:
                return "Failed to generate a search embedding. Please try again."

            results = await search_conversation_fn(
                db=deps.db,
                query_embedding=query_embedding,
                user_id=str(group_user.id),
                query_text=search_query,
                exclude_message_ids=[],
            )
            if not results:
                return f'I found nothing about "{search_query}" in "{match.subject}".'
            formatted = format_conversation_results(results)
            return (
                f'In "{match.subject}", about "{search_query}":\n\n'
                f"{untrusted_chat_content(formatted)}"
            )

        effective_limit = None
        if limit is not None:
            effective_limit = max(1, min(limit, MAX_TRANSCRIPT_LIMIT))
        since = None
        if since_hours is not None and since_hours > 0:
            # The timestamp column is naive UTC.
            since = datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=since_hours)

        messages = get_conversation_messages(
            deps.db, str(group_user.id), limit=effective_limit, since=since
        )
        if not messages:
            if since is not None:
                return f'There are no messages from "{match.subject}" in the last {since_hours}h.'
            return f'I don\'t have any stored messages from "{match.subject}" yet.'

        transcript = format_transcript(
            messages,
            assistant_label=runtime_config.get("bot_name"),
            with_timestamps=True,  # the bot's zone, as the "Current date" line (history_stamp)
        )
        logger.info(f"get_group_context: {len(messages)} messages from '{match.subject}'")
        return f'Recent activity in "{match.subject}":\n\n{untrusted_chat_content(transcript)}'

    except LiveMembershipError:
        logger.error("get_group_context: membership check failed", exc_info=True)
        return (
            "I couldn't confirm which groups you're in right now, so I didn't read "
            "anything. Please try again shortly."
        )
    except WhatsAppNotConnectedError:
        # Needs re-pairing, not a retry. Still fail-closed: no group data.
        logger.warning("get_group_context: WhatsApp client not connected", exc_info=True)
        return (
            "I can't reach the groups right now because WhatsApp is disconnected. "
            "Please let the bot's operator know."
        )
    except Exception:
        # Shared DB session: roll back so later tools don't hit PendingRollbackError.
        safe_rollback(deps.db)
        logger.error("get_group_context failed", exc_info=True)
        return "I couldn't look up the groups right now. Please try again shortly."


@agent.tool(prepare=shared_group_tools_enabled)
async def send_group_message(
    ctx: RunContext[AgentDeps],
    group_name: str,
    message: str,
    sender_name: str | None = None,
) -> str:
    """
    Send a message on the user's behalf into a group you both share.

    ONLY works in private (1:1) chats, and can ONLY target a group where BOTH you
    and this user are members. The sent message is ALWAYS prefixed with an
    attribution naming the requester (name and/or phone), so the group knows you
    are relaying for someone — never anonymously; when the account has neither a
    name nor a phone, the tool refuses instead of relaying unattributed.

    Group matching is strict: the name must match exactly or be an unambiguous
    partial. It won't guess between similar names or fix typos — if the user's
    reference is partial or ambiguous, list the shared groups (get_group_context)
    and confirm the EXACT name first.

    Before calling this tool you MUST confirm with the user the exact target group
    and the exact message text, and wait for their explicit yes — a group message
    cannot be unsent.

    Args:
        ctx: Run context with db, user_id, whatsapp_jid and whatsapp_client.
        group_name: Name/subject of the shared group to send to.
        message: The message text to relay into the group.
        sender_name: Ignored. The attribution line uses the account's own name and
            phone, so pass nothing.
    """
    deps = ctx.deps
    logger.info(
        f"TOOL CALLED: send_group_message group_name={group_name!r} jid={deps.whatsapp_jid}"
    )

    if is_group_jid(deps.whatsapp_jid):
        return "I can only relay a message into a group from a private chat with you."
    if platform_of(deps.client_id) == "cloud":
        return CLOUD_UNSUPPORTED
    if not deps.whatsapp_client:
        return "I can't send to groups right now (chat client unavailable)."
    if not message.strip():
        return "I can't send an empty message. What should I send?"
    if not group_name.strip():
        return "Which group should I send it to?"

    try:
        user = _requester(deps)
        if not user:
            return "I couldn't identify your account."

        # Telegram's derived list never expires, so a removed user would keep
        # posting into the group: confirm membership live BEFORE an irreversible
        # send (FAIL-CLOSED: any lookup error refuses it, LiveMembershipError).
        groups = await filter_live_members(deps, user, await resolve_shared_groups(deps, user))
        if not groups:
            return (
                "I couldn't find any group that you and I are both in. "
                "I can only send to groups we share."
            )

        # Only ever a group from the verified list, matched strictly: a wrong
        # send can't be undone.
        match = match_shared_group(groups, group_name, strict=True)
        if not match:
            available = ", ".join(_display_subject(g.subject) for g in groups)
            return untrusted_chat_content(
                f'I\'m not sure which group you mean by "{group_name}". '
                f"The groups we share are: {available}. Which one?"
            )

        # Attribution is mandatory: the group must see who asked. Both name and
        # phone come from the requester's server-side row, never from a model
        # argument (which could name a victim), and are collapsed to one line so
        # they can't forge the attribution or extra message lines.
        name = " ".join((user.name or "").split())
        phone = " ".join((user.phone or "").split())
        if name and phone:
            label = f"{name} ({phone})"
        elif name or phone:
            label = name or phone
        else:
            return (
                "I don't have a name or phone on your account, so I can't attribute "
                "this message. Please ask the bot's operator to add one."
            )

        body = markdown_to_whatsapp(message)
        text = t("group_context.attribution", label=label) + "\n\n" + body

        result = await deps.whatsapp_client.send_text(phone_number=match.group_jid, text=text)
        logger.info(f"send_group_message: sent to '{match.subject}' (ID: {result.message_id})")
        return f'I sent your message to "{match.subject}".'

    except LiveMembershipError:
        logger.error("send_group_message: membership check failed", exc_info=True)
        return (
            "I couldn't confirm that you're still in that group, so I didn't "
            "send anything. Please try again shortly."
        )
    except WhatsAppNotConnectedError:
        logger.warning("send_group_message: WhatsApp client not connected", exc_info=True)
        return (
            "I can't send right now because WhatsApp is disconnected. "
            "Please let the bot's operator know."
        )
    except Exception:
        safe_rollback(deps.db)
        logger.error("send_group_message failed", exc_info=True)
        return "I couldn't send the message to the group right now. Please try again shortly."
