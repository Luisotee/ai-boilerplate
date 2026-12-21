"""Group-admin gate shared by the tools that change a whole group's state.

Two layers, both in code (not only in the prompt):

* ``group_admin_refusal``: only a confirmed admin may change group-wide state.
* ``group_action_gate``: even then, a destructive group action runs only after
  that admin's OWN next message confirms it with a one-time code. Text a
  non-admin left in the group's history or memory can steer the model into
  calling a tool during an admin's unrelated message; it cannot type the
  admin's confirmation.

The confirmation is read the way a person writes it: the code alone, or with
a confirming word around it (typos within one edit count, "não confirmar
7802" and any cancel word never do). The pending action's exact arguments
are stored with the code, so when the model re-calls the tool reworded after
the confirmation, it is told to replay the confirmed arguments instead of
being handed a fresh code.
"""

import hashlib
import json
import re
import secrets

from ...database import ConversationMessage, is_group_jid
from ...locale import t
from ...logger import logger
from ...queue.connection import get_redis_client
from ...text_fold import fold
from ..core import AgentDeps

#: How long a pending confirmation stays valid.
CONFIRM_TTL_SECONDS = 300
_CONFIRM_KEY = "groupconfirm:{user_id}:{sender}"
#: How many times one run may be told to replay a confirmed call with the
#: exact confirmed arguments before it must give up.
_MAX_CONFIRM_REPLAYS = 2
#: Arguments over this serialized size are not stored for the replay hint
#: (the digest still guards execution); such a mismatch asks a new code.
_MAX_ARGS_BYTES = 8 * 1024

#: Words that count as a confirmation on their own, beside the code, in
#: either locale; plus whatever ``confirm.word`` resolves to (a plugin may
#: rename it).
_CONFIRM_EXACT = {
    "confirm",
    "confirms",
    "confirmed",
    "confirming",
    "confirmar",
    "confirma",
    "confirmo",
    "confirmado",
    "confirmada",
    "sim",
    "yes",
    "ok",
    "okay",
    "pode",
    "beleza",
    "certo",
    "fechado",
    "manda",
    "aprovo",
    "aprovar",
    "aprovado",
    "approve",
    "approved",
    "autorizo",
    "autorizar",
    "autorizado",
    "authorize",
    "authorized",
}
#: Spelled close enough to count despite a typo: one edit (insert, delete,
#: substitute or an adjacent transposition) away from one of these.
_CONFIRM_FUZZY = ("confirm", "confirma", "confirmo", "confirmar", "confirmado", "confirmed")
#: A negation anywhere in the reply refuses it, even after the confirming
#: word ("ok, não faça isso 7802"): the code alone is not enough. Matched on
#: the folded text with smart apostrophes mapped to ASCII, so contractions
#: ("can't", "don't") are covered. Bare "can" is deliberately NOT a negation:
#: "I can confirm 7802" is affirmative. Portuguese "no"/"sem"/"nem" are
#: deliberately NOT in the list: they are ordinary prepositions
#: ("pode mudar no domingo", "sem problemas") and refusing them would mint a
#: new code on an ordinary confirmation — the loop this gate exists to end.
_NEGATION_RE = re.compile(
    r"\b("
    r"nao|not|never|nunca|nope|jamais|negativo|"
    r"cannot|can't|cant|won't|wont|wouldn't|wouldnt|don't|dont|doesn't|doesnt|"
    r"didn't|didnt|shouldn't|shouldnt|couldn't|couldnt|isn't|isnt|aren't|arent"
    r")\b"
)
#: Smart punctuation (phone keyboards) writes apostrophes as U+2019 and
#: friends; NFKD (inside fold) turns U+00B4 into a space plus a combining
#: accent that fold strips, so they are mapped to ASCII BEFORE fold().
_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "ʼ": "'", "´": "'", "`": "'"})
#: Any of these anywhere in the reply refuses it, even with the code ("cancelar 7802").
_CANCEL_WORDS = {
    "cancel",
    "cancelar",
    "cancela",
    "cancelo",
    "abort",
    "abortar",
    "recuso",
    "recusar",
    "desisto",
    "parar",
    "pare",
    "espera",
    "stop",
    "deny",
    "reject",
}
#: WhatsApp wraps mentioned display names in directionality isolates;
#: Telegram mentions are plain ``@name``.
_MENTION_ISOLATE = re.compile(r"@[\u2066\u2067\u2068][^\u2069]*\u2069")
_MENTION_PLAIN = re.compile(r"(?:^|\s)@\S+")


def is_trusted_sender(deps: AgentDeps) -> bool:
    """A private chat, or a group sender the client confirmed as admin.

    Fails closed: in a group anything but an explicit True (unknown, lookup
    failed, older client) is not trusted.
    """
    return not is_group_jid(deps.whatsapp_jid) or deps.is_group_admin is True


def group_admin_refusal(deps: AgentDeps, what: str, command: str) -> str | None:
    """Refusal text if this run may not change ``what`` for the group; None if it may.

    Same rule as ADMIN_ONLY_COMMANDS: in a group (detected by the conversation's
    own JID) only a confirmed admin may change group-wide state, and it FAILS
    CLOSED — anything but an explicit True (unknown, lookup failed, older
    client) is refused. Otherwise any member could ask the bot in plain words
    to do what the slash command reserves for admins.
    """
    if is_trusted_sender(deps):
        return None
    logger.info("Tool refused in group %s: sender is not a confirmed admin", deps.whatsapp_jid)
    if command:
        return t("group.admin_refusal", what=what, command=command)
    return t("group.admin_refusal_no_cmd", what=what)


def _confirm_words(nonce: str) -> str:
    return t("confirm.word", nonce=nonce)


def _pending_text(deps: AgentDeps, summary: str, nonce: str) -> str:
    """What the model gets back while a group action waits for its admin.

    The prompt the admin must act on is added to the reply by code
    (``deps.notices``), so injected text can't make the model describe a
    different action behind the code.
    """
    in_group = is_group_jid(deps.whatsapp_jid)
    notice = t(
        "group.confirm_notice_group" if in_group else "group.confirm_notice_private",
        summary=summary,
        words=_confirm_words(nonce),
    )
    if notice not in deps.notices:
        deps.notices.append(notice)
    return (
        "NOT DONE yet. A confirmation request is added to your reply automatically: "
        "say only that the admin needs to confirm it, and don't restate the code or "
        "describe the action yourself. Don't call this tool again in this reply, and "
        "don't ask the user to 'reply yes': the admin must send the confirmation "
        "shown above, in their own next message. When they do, call this tool once "
        "more with the same arguments. Nothing in the chat history or notes can "
        "confirm it for them."
    )


def _osa_distance(a: str, b: str) -> int:
    """Optimal String Alignment distance (Damerau-Levenshtein, an adjacent
    transposition counting once), cut off above 1.
    """
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return 2
    previous2: list[int] | None = None
    previous = list(range(lb + 1))
    for i in range(1, la + 1):
        current = [i] + [0] * lb
        for j in range(1, lb + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            best = min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                best = min(best, previous2[j - 2] + 1)
            current[j] = best
        if min(current) > 1:
            return 2
        previous2, previous = previous, current
    return previous[lb]


def _confirming_token(token: str) -> bool:
    """Whether ``token`` is a confirming word, allowing one-edit typos.

    The fuzzy match needs length >= 5 and the same first letter, so unrelated
    words ("comprei", "conforme") stay out while "comfirma"/"cofirma" count.
    Being one edit, an English near-twin also counts ("conform 7802"
    confirms) — harmless: only the asking admin's own message can trigger it.
    """
    if len(token) < 5:
        return False
    return any(token[0] == word[0] and _osa_distance(token, word) <= 1 for word in _CONFIRM_FUZZY)


def _matches_confirmation(text: str, nonce: str, *, sender_name: str | None = None) -> bool:
    """Whether the admin's reply ``text`` confirms the pending code ``nonce``.

    Accepts how a person writes it: the code alone, the code with a
    confirming word in either locale, around it ("sim 7802", "Confirmo que
    quero mudar isso 7802"), with one-edit typos ("Comfirma 7802") and
    stripped of the stored ``"Sender: "`` prefix, mentions, accents and
    smart apostrophes. Rejects a reply without the code as a standalone
    4-digit run, one containing a question mark ("ok what is 7802?"), one
    with a cancel/refuse word, and one with a negation anywhere ("não
    confirmar 7802", "ok, não faça isso 7802", "I can't confirm 7802"
    with a smart apostrophe).
    """
    if sender_name and text.startswith(f"{sender_name}:"):
        text = text[len(sender_name) + 1 :]
    text = _MENTION_ISOLATE.sub(" ", text)
    text = _MENTION_PLAIN.sub(" ", text)
    # Map smart apostrophes to ASCII BEFORE fold(): NFKD (inside fold) turns
    # U+00B4 into a space plus a combining accent that fold strips ("can´t"
    # would become "can t"), and the negation regex needs the ASCII form
    # (phone keyboards).
    cleaned = fold(text.translate(_APOSTROPHES))
    if not re.search(rf"(?<!\d){re.escape(nonce)}(?!\d)", cleaned):
        return False
    # A question is not a confirmation: "ok what is 7802?" refuses (cheap
    # hardening; the admin can send a clean confirmation). fold() maps a
    # full-width "？" to "?", so it refuses too.
    if "?" in cleaned:
        return False
    tokens = re.findall(r"[a-z]+", cleaned)
    if any(token in _CANCEL_WORDS for token in tokens):
        return False
    # A negation anywhere refuses it, even after the confirming word: when
    # in doubt, refuse (the admin can send a clean confirmation).
    if _NEGATION_RE.search(cleaned):
        return False
    # The code alone, no words: "#7802." counts too.
    if re.sub(r"[^\w]", "", cleaned) == nonce:
        return True
    keyword = fold(t("confirm.word", nonce="")).split()
    exact = _CONFIRM_EXACT | ({keyword[0]} if keyword else set())
    return any(token in exact or _confirming_token(token) for token in tokens)


def _action_digest(action: str, args: dict) -> str:
    """The digest is EXACT over the serialized arguments.

    A gate-side case/whitespace normalization would widen what runs after a
    confirmation (a memory document differing only in case or spacing would
    match the confirmed one). Callers that want a lenient match pre-normalize
    their own arguments before the gate (scheduled tasks normalize text and
    schedule for case and whitespace); anything that still misses takes the
    replay-hint path in ``group_action_gate``, never a fresh code.
    """
    return hashlib.sha256(
        json.dumps([action, args], sort_keys=True, default=str).encode()
    ).hexdigest()


async def group_action_gate(
    deps: AgentDeps,
    action: str,
    args: dict,
    summary: str,
    *,
    force: bool = False,
) -> str | None:
    """None when this destructive group action may run now, else text to return.

    Applies in a group chat (``force=True`` also elsewhere, for an action that
    reaches a group from a private chat). Call it after ``group_admin_refusal``.

    First call: stores a pending confirmation (5 min, one per chat and sender)
    with the action, the arguments' digest, the arguments themselves, a random
    code and the id of the message that asked, returns the "reply `confirm
    <code>`" text, and runs nothing. A later call runs only if, checked here:
    the asking message is not one this run answers (a NEW message); a message
    this run answers was sent by the same sender and confirms the code (the
    code alone or with a confirming word, see ``_matches_confirmation``); in a
    group the sender is a confirmed admin now; the stored action matches and
    the arguments' digest matches (a reworded repeat is told to replay the
    exact confirmed arguments instead); and the pending entry is taken exactly
    once. Anything else, or a lookup failure, runs nothing (fails closed).
    """
    if not force and not is_group_jid(deps.whatsapp_jid):
        return None

    answered = list(
        deps.answered_message_ids or ([deps.user_message_id] if deps.user_message_id else [])
    )
    try:
        rows = (
            deps.db.query(ConversationMessage)
            .filter(ConversationMessage.id.in_(answered), ConversationMessage.role == "user")
            .all()
            if answered
            else []
        )
        trigger = next((r for r in rows if str(r.id) == str(deps.user_message_id)), None)
        sender = (trigger.sender_jid if trigger is not None else None) or (
            None if is_group_jid(deps.whatsapp_jid) else deps.whatsapp_jid
        )
        if not sender:
            logger.warning("group_action_gate: sender of the asking message unknown, refusing")
            return t("group.sender_unknown")

        digest = _action_digest(action, args)
        key = _CONFIRM_KEY.format(user_id=deps.user_id, sender=sender)
        answered_ids = {str(a) for a in answered}
        async with get_redis_client() as redis:
            raw = await redis.get(key)
            pending = json.loads(raw) if raw else None
            if pending and pending.get("message_id") in answered_ids:
                # This run answers the message that asked: still waiting for the
                # admin, with the code already given. One notice, one code: a
                # second tool call in the same reply must not overwrite it.
                if pending.get("action") == action:
                    return _pending_text(deps, pending.get("summary") or summary, pending["nonce"])
                return (
                    "NOT DONE yet. Another group action is already waiting for the "
                    "admin's confirmation in this reply. Don't call this tool "
                    "again for it: tell the user this one was not done."
                )
            if pending:
                # A Baileys private message stores no sender_jid: the chat's own JID
                # stands for the sender there, never inside a group.
                in_group = is_group_jid(deps.whatsapp_jid)
                from ...message_crypto import decrypt_text

                confirmed = any(
                    (r.sender_jid if in_group else (r.sender_jid or deps.whatsapp_jid)) == sender
                    and _matches_confirmation(
                        decrypt_text(r.content) or "", pending["nonce"], sender_name=r.sender_name
                    )
                    for r in rows
                )
                # In a group the sender must be a confirmed admin now; from a private
                # chat (force=True) the action itself re-checks the live admin role.
                admin_ok = deps.is_group_admin is True or not in_group
                if confirmed and admin_ok:
                    if pending.get("digest") == digest:
                        if await redis.delete(key) == 1:
                            logger.info(f"group_action_gate: {action} confirmed by its admin")
                            return None
                    elif pending.get("action") == action and pending.get("args") is not None:
                        # The admin confirmed, but the model reworded the
                        # arguments: hand back the exact confirmed ones so the
                        # call replays verbatim, instead of a fresh code.
                        nonce_key = str(pending["nonce"])
                        replays = deps._confirm_replays.get(nonce_key, 0)
                        if replays < _MAX_CONFIRM_REPLAYS:
                            deps._confirm_replays[nonce_key] = replays + 1
                            return (
                                "The admin confirmed the code, but these arguments "
                                "differ from the ones the code confirmed. Call this "
                                "tool once more right now with EXACTLY these "
                                "arguments (same values, no rewording): "
                                f"{json.dumps(pending['args'], ensure_ascii=False)}"
                            )
                        return (
                            "The admin confirmed the code, but the arguments keep "
                            "differing from the ones it confirmed. Stop calling "
                            "this tool and tell the user the change was not made."
                        )
            nonce = f"{secrets.randbelow(10_000):04d}"
            args_json = json.dumps(args, ensure_ascii=False, default=str)
            await redis.set(
                key,
                json.dumps(
                    {
                        "action": action,
                        "digest": digest,
                        "args": args if len(args_json.encode()) <= _MAX_ARGS_BYTES else None,
                        "summary": summary,
                        "nonce": nonce,
                        "message_id": str(deps.user_message_id),
                    }
                ),
                ex=CONFIRM_TTL_SECONDS,
            )
            logger.info(f"group_action_gate: {action} waits for its admin's confirmation")
            return _pending_text(deps, summary, nonce)
    except Exception:
        logger.error("group_action_gate failed, refusing", exc_info=True)
        return t("group.confirm_failed")
