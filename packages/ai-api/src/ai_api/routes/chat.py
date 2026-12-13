import base64
import dataclasses
import functools
import hashlib
import ipaddress
import uuid
from datetime import UTC, datetime, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic_ai import UsageLimitExceeded
from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.requests import Request

from ..agent import AgentDeps, format_message_history, get_ai_response
from ..agent.model_chain import MODEL_ERRORS
from ..commands import is_command, normalize_command, parse_and_execute
from ..config import get_whatsapp_api_key, get_whatsapp_client_url, settings
from ..database import (
    get_conversation_history,
    get_db,
    get_or_create_user,
    is_group_jid,
    save_message,
)
from ..deps import UPLOAD_DIR, limiter
from ..embeddings import create_embedding_service
from ..formatting import markdown_to_whatsapp
from ..kb_models import KnowledgeBaseDocument
from ..locale import t
from ..logger import logger
from ..plugins import (
    ChatTurn,
    DeliveredReply,
    ReplyDraft,
    TextCheck,
    apply_redactors,
    interceptors,
    reply_postprocessors,
    run_deps_extenders,
    run_generated_text_checks,
    run_reply_delivered_hooks,
)
from ..queue.connection import get_redis_client
from ..queue.schemas import (
    ChunkData,
    DuplicateResponse,
    EnqueueResponse,
    JobMedia,
    JobStatusResponse,
)
from ..queue.utils import (
    get_job_chunks,
    get_job_media,
    get_job_metadata,
    save_job_image,
    save_job_images,
)
from ..runtime_config import RuntimeConfigUnavailable, runtime_config
from ..schemas import (
    ChatRequest,
    ChatResponse,
    CommandResponse,
    LinkPhoneRequest,
    SaveMessageRequest,
)
from ..services.autolink import try_autolink
from ..services.dedup import claim_inbound, release_inbound
from ..services.link import link_command_reply, revoke_pending_link_code
from ..streams.delivery import claim_delivery_once
from ..streams.manager import add_message_to_stream
from ..surfaces import is_app_jid, is_cli_jid
from ..whatsapp import create_whatsapp_client
from ..whitelist import Whitelist, chat_in_scope, parse_whitelist

router = APIRouter()

#: A chat PDF newer than this counts as "in flight" for the per-conversation
#: bound. Longer than the parse timeout (``kb_processing_timeout_seconds``), so
#: a live parse always blocks a second upload, but a row left 'processing' by a
#: killed worker stops blocking within the conversation PDF's 24h TTL.
CHAT_PDF_INFLIGHT_MINUTES = 30


def _location_marker(location) -> str:
    """The saved-text line for a shared pin (empty when there is none).

    Saved with the user's message so the model sees where it was sent, and so
    the *next* message's history still carries it.
    """
    if location is None:
        return ""
    marker = t("location.marker", latitude=location.latitude, longitude=location.longitude)
    extra = " ".join(part for part in (location.name, location.address) if part)
    return f"{marker} ({extra})" if extra else marker


@dataclasses.dataclass(frozen=True)
class _ChatPdfPlan:
    """A chat PDF that passed validation.

    ``content`` is None when the same file is already completed in this chat:
    there is nothing to store and nothing to parse, so the question runs against
    the existing copy.
    """

    file_hash: str
    content: bytes | None


class _ChatPdfRefused(Exception):
    """A chat-PDF refusal the user reads as a normal reply."""


def _plan_chat_pdf(db: Session, chat_request: ChatRequest) -> _ChatPdfPlan:
    """Validate an attached chat PDF before the user's turn is saved.

    Returns the content to store, or a plan without content when the same file
    is already in this chat and readable: that copy is reused, so re-asking
    about a PDF costs no parse.

    Raises ``_ChatPdfRefused`` for a file that must not be processed now; the
    route answers with its message instead of failing after the turn was saved.

    Runs before ``save_message`` on purpose: a 409/413 used to leave the user's
    question in history with no reply and reach the client as a generic error.
    """
    if chat_request.document_mimetype != "application/pdf":
        raise _ChatPdfRefused(t("document.only_pdf"))
    try:
        pdf_content = base64.b64decode(chat_request.document_data)
    except Exception:
        raise _ChatPdfRefused(t("document.unreadable"))
    if not pdf_content.startswith(b"%PDF-"):
        raise _ChatPdfRefused(t("document.not_pdf"))

    max_size_bytes = settings.chat_pdf_max_mb * 1024 * 1024
    if len(pdf_content) > max_size_bytes:
        raise _ChatPdfRefused(
            t(
                "document.chat_pdf_too_large",
                size_mb=len(pdf_content) / 1024 / 1024,
                max_mb=settings.chat_pdf_max_mb,
            )
        )

    file_hash = hashlib.sha256(pdf_content).hexdigest()
    live = db.query(KnowledgeBaseDocument).filter(
        KnowledgeBaseDocument.is_conversation_scoped.is_(True),
        KnowledgeBaseDocument.whatsapp_jid == chat_request.whatsapp_jid,
        or_(
            KnowledgeBaseDocument.expires_at.is_(None),
            KnowledgeBaseDocument.expires_at > func.now(),
        ),
    )
    # A completed copy of this exact file is the one to reuse. Checked before
    # the in-flight bound: re-asking about a file that needs no parse must not
    # be refused because some other PDF is still being processed.
    if (
        live.filter(
            KnowledgeBaseDocument.file_hash == file_hash,
            KnowledgeBaseDocument.status == "completed",
        ).first()
        is not None
    ):
        logger.info("Reusing an already-processed chat PDF for %s", chat_request.whatsapp_jid)
        return _ChatPdfPlan(file_hash=file_hash, content=None)
    # "In flight" means a recent row: a worker killed mid-parse leaves one
    # 'processing' until the TTL, and that must not lock the chat out for a day.
    if (
        live.filter(
            KnowledgeBaseDocument.status.in_(("queued", "processing")),
            KnowledgeBaseDocument.created_at
            > func.now() - timedelta(minutes=CHAT_PDF_INFLIGHT_MINUTES),
        ).first()
        is not None
    ):
        raise _ChatPdfRefused(t("document.pdf_in_flight"))
    return _ChatPdfPlan(content=pdf_content, file_hash=file_hash)


@functools.lru_cache(maxsize=1)
def _parse_whitelist(raw: str) -> Whitelist:
    """Parse the comma-separated whitelist, cached by the raw string.

    Hot paths don't re-parse on every message — the cache misses only when
    runtime_config.get("whitelist_phones") returns a new value. (lru_cache keys
    on the argument; the NamedTuple return needs no hashability.)
    """
    return parse_whitelist(raw)


def _display_name(request: ChatRequest | SaveMessageRequest) -> str | None:
    """Display name for the conversation itself (contact or group), or None.

    In a private chat the sender *is* the conversation, so a legacy client's
    `sender_name` is a valid fallback — `_clean_profile_name` scrubs it if that
    client filled it with an identifier rather than a real name.
    """
    if request.profile_name:
        return request.profile_name
    if request.conversation_type == "group":
        # Legacy clients only send `sender_name`, which in a group is the
        # *participant* — never the group. Better nameless than mislabelled.
        return None
    return request.sender_name


def _record_client(db: Session, user, client_id: str | None) -> None:
    """Remember which chat client the user last wrote through (broadcast routing).

    - ``last_client_id``: the platform last used, tried first for a
      /link-merged user who has both a WhatsApp and a Telegram identity;
    - ``whatsapp_client_id``: Baileys vs Cloud, which the JID can't tell apart;
    - ``cloud_last_inbound_at``: bumped on every Cloud message — Meta's 24h
      free-form window is measured from it.

    Only changed columns are written. Best-effort: a failure here must never
    cost the user their reply.
    """
    if is_app_jid(user.whatsapp_jid):
        # Web/terminal rows have no chat client; these columns stay baileys|cloud|telegram.
        return
    client = client_id or "baileys"
    changes: dict[str, object] = {}
    if user.last_client_id != client:
        changes["last_client_id"] = client
    if client in ("baileys", "cloud") and user.whatsapp_client_id != client:
        changes["whatsapp_client_id"] = client
    if client == "cloud":
        changes["cloud_last_inbound_at"] = datetime.now(UTC).replace(tzinfo=None)
    if not changes:
        return
    try:
        for column, value in changes.items():
            setattr(user, column, value)
        db.commit()
    except Exception:
        db.rollback()
        logger.warning("Failed to record the user's chat client", exc_info=True)


def _is_whitelisted(whatsapp_jid: str, phone: str | None = None) -> bool:
    """Check if a conversation is whitelisted. True if the whitelist is empty.

    Reads the (overridable) whitelist via runtime_config so /admin changes take
    effect without a restart.

    `whatsapp_jid` is the CONVERSATION's jid and `phone` its E.164 number if the
    client could resolve one — never a group participant's. The `phone` argument
    is never consulted for a group jid, so a participant's whitelisted phone can
    never admit the whole group. See ai_api.whitelist for the full contract.

    The phone clause is what makes a bare-phone entry work at all for a
    LID-addressed WhatsApp chat, whose jid digits are an anonymized account id
    rather than a phone number.

    GROUP_GATING=membership: every group JID (WhatsApp `@g.us` or Telegram
    `tg:-…`) is admitted here, because group scope then depends on who is IN
    the group — which only the chat client can see (Baileys checks the
    participant list; Telegram cannot enumerate members at all). The client is
    authoritative for groups in that mode; this layer still enforces 1:1 chats.
    In the default `jid` mode groups are matched like any other chat id.
    """
    try:
        raw = runtime_config.get_strict("whitelist_phones")
    except RuntimeConfigUnavailable:
        # Fail closed: an unreachable settings overlay must never be read as
        # "the operator disabled the whitelist" (see runtime_config.get_strict).
        logger.error("Whitelist unavailable: denying access until settings can be read")
        return False
    if not raw:
        return True
    return chat_in_scope(
        _parse_whitelist(raw),
        whatsapp_jid,
        phone,
        is_group=is_group_jid(whatsapp_jid),
        group_gating=settings.group_gating,
    )


def _is_allowed(request: Request, whatsapp_jid: str, phone: str | None = None) -> bool:
    """`_is_whitelisted`, except for terminal-chat (`cli:`) JIDs.

    A `cli:<name>` chat (``python -m ai_api.scripts.chat``) is allowed only from a
    loopback peer, or when that exact `cli:<name>` is a whitelist entry. An empty
    whitelist does NOT admit it from elsewhere. Behind a same-host reverse proxy
    that sends no X-Forwarded-For every request looks local; AI_API_KEY is still
    required either way.
    """
    if not is_cli_jid(whatsapp_jid):
        return _is_whitelisted(whatsapp_jid, phone)
    host = request.client.host if request.client else None
    try:
        if host and ipaddress.ip_address(host).is_loopback:
            return True
    except ValueError:
        pass
    raw = runtime_config.get("whitelist_phones")
    return bool(raw) and whatsapp_jid in _parse_whitelist(raw).ids


@router.post("/chat/link-phone", response_model=CommandResponse, tags=["Chat"])
@limiter.limit(f"{settings.rate_limit_expensive}/minute")
async def link_phone(
    request: Request, link_request: LinkPhoneRequest, db: Session = Depends(get_db)
):
    """Auto-link a Telegram account to a WhatsApp one via a shared phone number.

    Called by the Telegram client when a user taps the `request_contact`
    keyboard button (`/linkphone`). Every authorization rule — including the
    `contact_user_id == sender_user_id` anti-hijack check — lives in
    `services.autolink`; this route only gates and resolves the caller's row.
    """
    # Reject groups BEFORE touching the DB: under GROUP_GATING=membership
    # `_is_whitelisted` admits every group JID, and `get_or_create_user` below
    # would happily resolve — or create — a row for the group.
    if is_group_jid(link_request.whatsapp_jid):
        logger.warning(f"Blocked link-phone for a group JID: {link_request.whatsapp_jid}")
        return CommandResponse(
            is_command=True, response="Account linking only works in a private chat."
        )

    if not _is_whitelisted(link_request.whatsapp_jid):
        logger.warning(f"Blocked non-whitelisted link-phone: {link_request.whatsapp_jid}")
        raise HTTPException(status_code=403, detail="Not authorized")

    user = get_or_create_user(db, link_request.whatsapp_jid, "private")
    caller_user_id = str(user.id)
    result = try_autolink(
        db,
        user,
        link_request.phone,
        link_request.contact_user_id,
        link_request.sender_user_id,
    )
    if result.success:
        # A code minted by either row before the merge must not outlive it: the
        # phone proof has been given, and a later /unlink would revive the code.
        async with get_redis_client() as redis_client:
            await revoke_pending_link_code(redis_client, caller_user_id)
            if result.kept_user_id:
                await revoke_pending_link_code(redis_client, result.kept_user_id)
    return CommandResponse(is_command=True, response=result.message or "")


async def get_stream_job_status(redis, job_id: str) -> str:
    """
    Infer job status from Redis chunks and metadata.

    Args:
        redis: Redis client instance
        job_id: Job identifier

    Returns:
        Status string: 'complete', 'failed', 'in_progress', or 'queued'
    """
    # Metadata exists ⇒ job is terminal. Honor an explicit "failed" status
    # written by the processor; otherwise the successful path leaves no status
    # field and we default to "complete".
    metadata = await get_job_metadata(redis, job_id)
    if metadata:
        return metadata.get("status") or "complete"

    # Check if chunks exist (job in progress)
    chunks = await get_job_chunks(redis, job_id)
    if chunks:
        return "in_progress"

    # No chunks or metadata (job queued or not found)
    return "queued"


@router.post("/chat/save", tags=["Chat"])
async def save_message_only(
    request: SaveMessageRequest, http_request: Request, db: Session = Depends(get_db)
):
    """
    Save a message without generating AI response

    Used for group messages where bot shouldn't respond but needs to maintain context.

    **Request Body:**
    - `whatsapp_jid`: WhatsApp JID (group or private)
    - `message`: Message text
    - `sender_jid`: Optional sender JID (for group messages)
    - `sender_name`: Optional sender name (for group messages)

    **Response:**
    - `success`: Boolean indicating if save was successful
    """
    logger.info(f"Saving message from {request.whatsapp_jid} (no response)")

    if not _is_allowed(http_request, request.whatsapp_jid, request.phone):
        logger.warning(f"Blocked non-whitelisted JID: {request.whatsapp_jid}")
        raise HTTPException(status_code=403, detail="Not authorized")

    async with get_redis_client() as redis_client:
        if not await claim_inbound(redis_client, request.whatsapp_jid, request.whatsapp_message_id):
            return {"success": True, "duplicate": True}

    try:
        # Format message with sender name if group message
        content = (
            f"{request.sender_name}: {request.message}" if request.sender_name else request.message
        )
        content = apply_redactors(content)

        # Generate embedding for message using embedding service
        user_embedding = None
        embedding_service = create_embedding_service(settings.gemini_api_key)
        if embedding_service:
            try:
                user_embedding = await embedding_service.generate(content)
                if not user_embedding:
                    logger.warning("Failed to generate embedding (graceful degradation)")
            except Exception as e:
                logger.error(f"Embedding generation error (continuing anyway): {str(e)}")

        # Save user message only
        save_message(
            db,
            request.whatsapp_jid,
            "user",
            content,
            request.conversation_type,
            sender_jid=request.sender_jid,
            sender_name=request.sender_name,
            embedding=user_embedding,
            phone=request.phone,
            whatsapp_lid=request.whatsapp_lid,
            name=_display_name(request),
            whatsapp_message_id=request.whatsapp_message_id,
        )

        return {"success": True}

    except Exception as e:
        logger.error(f"Error saving message: {str(e)}", exc_info=True)
        async with get_redis_client() as redis_client:
            await release_inbound(redis_client, request.whatsapp_jid, request.whatsapp_message_id)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/chat/enqueue",
    response_model=EnqueueResponse | CommandResponse | DuplicateResponse,
    tags=["Chat"],
)
@limiter.limit(f"{settings.rate_limit_expensive}/minute")
async def enqueue_chat(request: Request, chat_request: ChatRequest, db: Session = Depends(get_db)):
    """
    Enqueue a chat message for asynchronous processing

    This endpoint accepts a message, saves it immediately to the database,
    and adds it to a Redis Stream for processing. Returns a job ID
    that can be used to poll for status or stream results.

    **Commands:** Messages starting with "/" are treated as commands and return immediately:
    - `/settings` - Show current preferences
    - `/tts on|off` - Enable/disable TTS
    - `/tts lang [code]` - Set TTS language
    - `/stt lang [code|auto]` - Set STT language
    - `/clean` - Delete conversation messages
    - `/clean data` - Delete messages + conversation documents
    - `/clean all` - Full reset (messages, documents, memories, preferences)
    - `/memories` - Show saved core memories
    - `/memories clear` - Delete all core memories
    - `/broadcast on|off` - Opt in/out of operator broadcasts
    - `/help` - Show available commands

    **Request Body:**
    - `whatsapp_jid`: WhatsApp JID (e.g., "70253400879283@lid" or "1234567890@s.whatsapp.net")
    - `message`: User's message text (or command like "/settings")
    - `conversation_type`: 'private' or 'group'
    - `sender_jid`: (Optional) Sender's JID for group messages
    - `sender_name`: (Optional) Sender's name for group messages

    **Response (regular message):**
    - `job_id`: Unique identifier for tracking this job
    - `status`: 'queued'
    - `message`: Success message

    **Response (command):**
    - `is_command`: true
    - `response`: Command result text

    **Next Steps:**
    - Poll `/chat/job/{job_id}` for status and accumulated chunks
    - Or stream from `/chat/stream/{job_id}` via SSE
    """
    images: list[dict[str, str]] = []
    if chat_request.image_data is not None and chat_request.image_mimetype is not None:
        images.append({"data": chat_request.image_data, "mimetype": chat_request.image_mimetype})
    images.extend({"data": i.data, "mimetype": i.mimetype} for i in chat_request.images or [])
    has_image = bool(images)
    logger.info(
        f"Received request from {chat_request.whatsapp_jid}: {len(chat_request.message)} chars (has_image={has_image})"
    )

    if not _is_allowed(request, chat_request.whatsapp_jid, chat_request.phone):
        logger.warning(f"Blocked non-whitelisted JID: {chat_request.whatsapp_jid}")
        raise HTTPException(status_code=403, detail="Not authorized")

    # Drop a platform redelivery of a message we already took (before commands,
    # so a replayed `/clean all` or `/link CODE` doesn't run twice either).
    async with get_redis_client() as redis_client:
        if not await claim_inbound(
            redis_client, chat_request.whatsapp_jid, chat_request.whatsapp_message_id
        ):
            return DuplicateResponse()

    # Plugin chat interceptors: `before_commands` may rewrite the message or
    # short-circuit with its own response (e.g. a natural-language login).
    turn = ChatTurn(
        request=chat_request,
        db=db,
        redis=None,  # set per stage, while a client is open
        surface="chat",
        message=chat_request.message,
    )

    try:
        async with get_redis_client() as redis_client:
            turn.redis = redis_client
            for fn, _keys in interceptors("before_commands"):
                response = await fn(turn)
                if response is not None:
                    response.contained_credentials = (
                        response.contained_credentials or turn.contained_credentials
                    )
                    return response

        if turn.message != chat_request.message:
            chat_request = chat_request.model_copy(update={"message": turn.message})
            turn.request = chat_request

        # Check for commands first (e.g., /settings, /tts on, /help)
        if is_command(chat_request.message):
            user = get_or_create_user(
                db,
                chat_request.whatsapp_jid,
                chat_request.conversation_type,
                phone=chat_request.phone,
                whatsapp_lid=chat_request.whatsapp_lid,
                name=_display_name(chat_request),
            )
            _record_client(db, user, chat_request.client_id)

            # /link and /unlink need an async Redis client, so they're handled
            # here rather than inside the sync `parse_and_execute`.
            cleaned_message = normalize_command(chat_request.message)
            link_parts = cleaned_message.split()
            link_command = link_parts[0].lower() if link_parts else ""

            if link_command in ("/link", "/unlink"):
                response_text = await link_command_reply(
                    db,
                    get_redis_client,
                    user,
                    chat_request.whatsapp_jid,
                    chat_request.conversation_type,
                    link_parts,
                )
                logger.info(f"Command executed for {chat_request.whatsapp_jid}: {link_command}")
                return CommandResponse(is_command=True, response=response_text)

            async with get_redis_client() as redis_client:
                result = await parse_and_execute(
                    db,
                    str(user.id),
                    chat_request.whatsapp_jid,
                    chat_request.message,
                    conversation_type=chat_request.conversation_type,
                    is_group_admin=chat_request.is_group_admin,
                    redis=redis_client,
                    sender_jid=chat_request.sender_jid,
                    sender_name=chat_request.sender_name,
                )
            if result is not None:
                # Length only: the raw message can hold newlines, control bytes
                # and user content, and this line is attacker-controlled.
                logger.info(
                    "Command executed for %s (%d chars)",
                    chat_request.whatsapp_jid,
                    len(chat_request.message or ""),
                )
                return CommandResponse(
                    is_command=True,
                    response=result.text,
                    contained_credentials=(
                        result.contained_credentials or turn.contained_credentials
                    ),
                )
    except Exception:
        # The command never ran to the end: let the platform's retry through.
        async with get_redis_client() as redis_client:
            await release_inbound(
                redis_client, chat_request.whatsapp_jid, chat_request.whatsapp_message_id
            )
        raise

    try:
        # Check for document
        has_document = (
            chat_request.document_data is not None
            and chat_request.document_mimetype is not None
            and chat_request.document_filename is not None
        )

        # Validate an attached PDF before the turn is saved. A refusal is sent as
        # a normal reply (the clients render a CommandResponse as the answer),
        # and a plan without content means a live copy of the same file is
        # reused: no new document, the question runs against the copy already in
        # this chat's knowledge base.
        chat_pdf: _ChatPdfPlan | None = None
        if has_document:
            try:
                chat_pdf = _plan_chat_pdf(db, chat_request)
            except _ChatPdfRefused as refusal:
                logger.info("Chat PDF refused for %s: %s", chat_request.whatsapp_jid, refusal)
                return CommandResponse(
                    is_command=True,
                    response=str(refusal),
                    contained_credentials=turn.contained_credentials,
                )

        # For image messages, store with [Image] marker for history context
        if has_image:
            # Store as [Image: caption] or [Image] for database history
            label = "Image" if len(images) == 1 else f"{len(images)} images"
            content = f"[{label}: {chat_request.message}]" if chat_request.message else f"[{label}]"
            if chat_request.sender_name:
                content = f"{chat_request.sender_name}: {content}"
        elif has_document:
            # Store as [Document: filename] for database history
            content = f"[Document: {chat_request.document_filename}]"
            if chat_request.message:
                content = f"{content} - {chat_request.message}"
            if chat_request.sender_name:
                content = f"{chat_request.sender_name}: {content}"
        else:
            # Format message with sender name if provided (group message)
            content = (
                f"{chat_request.sender_name}: {chat_request.message}"
                if chat_request.sender_name
                else chat_request.message
            )

        marker = _location_marker(chat_request.location)
        if marker:
            content = f"{content}\n{marker}"

        # Get or create user
        user = get_or_create_user(
            db,
            chat_request.whatsapp_jid,
            chat_request.conversation_type,
            phone=chat_request.phone,
            whatsapp_lid=chat_request.whatsapp_lid,
            name=_display_name(chat_request),
        )
        _record_client(db, user, chat_request.client_id)

        # Plugin redactors scrub the text before it is embedded, saved or queued.
        content = apply_redactors(content)

        # Generate embedding for user message
        user_embedding = None
        embedding_service = create_embedding_service(settings.gemini_api_key)
        if embedding_service:
            try:
                user_embedding = await embedding_service.generate(content)
                if user_embedding:
                    logger.info("Generated embedding for user message")
                else:
                    logger.warning("Failed to generate embedding (graceful degradation)")
            except Exception as e:
                logger.error(f"Embedding generation error (continuing anyway): {str(e)}")

        # Save user message immediately (already redacted above)
        user_msg = save_message(
            db,
            chat_request.whatsapp_jid,
            "user",
            content,
            chat_request.conversation_type,
            sender_jid=chat_request.sender_jid,
            sender_name=chat_request.sender_name,
            embedding=user_embedding,
            phone=chat_request.phone,
            whatsapp_lid=chat_request.whatsapp_lid,
            name=_display_name(chat_request),
            whatsapp_message_id=chat_request.whatsapp_message_id,
        )

        # `after_save` interceptors see the saved user row and may skip the
        # enqueue with their own response; they also fill `job_ext`.
        turn.user = user
        turn.user_message_id = str(user_msg.id)
        async with get_redis_client() as redis_client:
            turn.redis = redis_client
            for fn, _keys in interceptors("after_save"):
                response = await fn(turn)
                if response is not None:
                    response.contained_credentials = (
                        response.contained_credentials or turn.contained_credentials
                    )
                    return response

        # Add message to user's Redis Stream for sequential processing
        async with get_redis_client() as redis_client:
            job_id = str(uuid.uuid4())

            # Build job data with optional whatsapp_message_id
            job_data = {
                "job_id": job_id,
                "user_id": str(user.id),
                "whatsapp_jid": chat_request.whatsapp_jid,
                "message": apply_redactors(chat_request.message),  # Redacted message for AI
                "conversation_type": chat_request.conversation_type,
                "user_message_id": str(user_msg.id),
            }
            # Plugin job extensions travel as `x_<key>` stream fields.
            for ext_key, ext_value in turn.job_ext.items():
                job_data[f"x_{ext_key}"] = ext_value
            if chat_request.whatsapp_message_id:
                job_data["whatsapp_message_id"] = chat_request.whatsapp_message_id
            if chat_request.sender_jid:
                # Burst merging keys on the sender id, not the display name
                job_data["sender_jid"] = chat_request.sender_jid
            if chat_request.sender_name:
                job_data["sender_name"] = chat_request.sender_name
            if chat_request.client_id:
                job_data["client_id"] = chat_request.client_id
            if chat_request.is_group_admin is not None:
                # Agent tools that change a group's settings refuse unless this
                # is exactly True (same fail-closed rule as admin commands).
                job_data["is_group_admin"] = "true" if chat_request.is_group_admin else "false"

            # Handle image data if present
            if has_image:
                # Store image in Redis separately (to avoid large stream messages)
                if len(images) == 1:
                    await save_job_image(redis_client, job_id, images[0]["data"])
                else:
                    await save_job_images(redis_client, job_id, images)
                    job_data["image_count"] = str(len(images))
                job_data["image_mimetype"] = images[0]["mimetype"]
                job_data["has_image"] = "true"

            if chat_pdf is not None and chat_pdf.content is None:
                # The same file is already completed in this chat: nothing is
                # stored or parsed, but the job still says which document it
                # asks about so the agent is told to search the indexed copy
                # instead of answering from the filename or stale history.
                job_data["document_ready"] = "true"
                job_data["document_filename"] = chat_request.document_filename
            elif chat_pdf is not None and chat_pdf.content is not None:
                # Decode and save PDF file
                doc_id = uuid.uuid4()
                stored_filename = f"{doc_id}.pdf"
                file_path = UPLOAD_DIR / stored_filename
                pdf_content = chat_pdf.content
                file_size = len(pdf_content)
                file_hash = chat_pdf.file_hash

                try:
                    with open(file_path, "wb") as f:
                        f.write(pdf_content)

                    logger.info(
                        f"Saved conversation PDF to {file_path} ({file_size / 1024:.1f} KB)"
                    )

                except Exception as e:
                    logger.error(f"Error saving document: {str(e)}", exc_info=True)
                    raise HTTPException(status_code=500, detail="Failed to save document")

                # Create database record with conversation scope
                expires_at = datetime.now(UTC) + timedelta(
                    hours=runtime_config.get("conversation_pdf_ttl_hours")
                )
                document = KnowledgeBaseDocument(
                    id=doc_id,
                    filename=stored_filename,
                    original_filename=chat_request.document_filename,
                    file_size_bytes=file_size,
                    mime_type=chat_request.document_mimetype,
                    status="queued",
                    whatsapp_jid=chat_request.whatsapp_jid,
                    expires_at=expires_at,
                    is_conversation_scoped=True,
                    file_hash=file_hash,
                    whatsapp_message_id=chat_request.whatsapp_message_id,
                )
                db.add(document)
                db.commit()
                db.refresh(document)

                logger.info(
                    f"Created conversation-scoped document {doc_id} (expires: {expires_at})"
                )

                # Add document info to job data for processing
                job_data["has_document"] = "true"
                job_data["document_id"] = str(doc_id)
                job_data["document_path"] = str(file_path)
                job_data["document_filename"] = chat_request.document_filename

            await add_message_to_stream(
                redis=redis_client,
                user_id=str(user.id),
                job_data=job_data,
            )

            logger.info(
                f"Job {job_id} added to stream for user {user.id} (has_image={has_image}, has_document={has_document})"
            )

        return EnqueueResponse(
            job_id=job_id,
            status="queued",
            message="Job queued successfully",
            contained_credentials=turn.contained_credentials,
        )

    except HTTPException:
        # A refusal (e.g. 413 for an oversized PDF) keeps its status; nothing was
        # queued, so the message's dedup claim is released as for any failure.
        async with get_redis_client() as redis_client:
            await release_inbound(
                redis_client, chat_request.whatsapp_jid, chat_request.whatsapp_message_id
            )
        raise
    except Exception as e:
        logger.error(f"Error enqueueing chat: {str(e)}", exc_info=True)
        # Nothing was queued: let the platform's retry of this message through.
        async with get_redis_client() as redis_client:
            await release_inbound(
                redis_client, chat_request.whatsapp_jid, chat_request.whatsapp_message_id
            )
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/chat/job/{job_id}", response_model=JobStatusResponse, tags=["Chat"])
@limiter.exempt
async def get_job_status(request: Request, job_id: str):
    """
    Get the status and accumulated chunks for a job

    Poll this endpoint to check job status and retrieve accumulated response chunks.
    Suitable for clients that prefer polling over streaming.

    **Parameters:**
    - `job_id`: Job identifier from `/chat/enqueue`

    **Response:**
    - `job_id`: Job identifier
    - `status`: 'queued', 'in_progress', or 'complete'
    - `chunks`: Array of response chunks (index, content, timestamp)
    - `total_chunks`: Total number of chunks available
    - `complete`: Boolean indicating if job is finished
    - `full_response`: (Only when complete) Complete assembled response
    """
    try:
        async with get_redis_client() as redis_client:
            # Infer status from Redis data (job metadata + chunks)
            status = await get_stream_job_status(redis_client, job_id)
            metadata = None
            if status in ("complete", "failed"):
                metadata = await get_job_metadata(redis_client, job_id)
                # A job merged into a later job's reply has nothing of its own:
                # the client sends nothing. No claim either, since nothing is
                # delivered from here.
                if metadata and metadata.get("merged_into"):
                    return JobStatusResponse(
                        job_id=job_id, status="complete", complete=True, silent=True
                    )

            # Read the reply before claiming its delivery. Claiming first spent
            # the one-shot claim before the response was assembled, so any error
            # after it (a Redis blip on the chunk read, a malformed media entry)
            # made the client's retry come back silent and the delivered hooks
            # never see a reply the user did get. Reads deliver nothing, so the
            # exclusivity with the worker's push is unchanged.
            chunks = await get_job_chunks(redis_client, job_id)
            total_chunks = len(chunks)

            # Build response. "failed" is terminal but not "complete" — the TS
            # pollers bail on either, but only "complete" should expose
            # full_response.
            response = JobStatusResponse(
                job_id=job_id,
                status=status,
                chunks=[ChunkData(**chunk) for chunk in chunks],
                total_chunks=total_chunks,
                complete=(status == "complete"),
            )

            # If complete, assemble full response
            if status == "complete" and chunks:
                response.full_response = "".join(chunk["content"] for chunk in chunks)

            # Images to send after the text (reply_media.py).
            if status == "complete" and metadata and metadata.get("media"):
                response.media = [JobMedia(**item) for item in metadata["media"]]

            # Surface the agent error from metadata so the client can log it.
            if status == "failed" and metadata:
                response.error = metadata.get("error")

            # A finished job's reply is delivered once: by this poll, or by the
            # worker's push when the job outlived the clients' polling window
            # (streams/delivery.py). If the push won, the client sends nothing.
            delivered_here = fresh_delivery = False
            if status in ("complete", "failed"):
                winner, fresh_delivery = await claim_delivery_once(redis_client, job_id, "poll")
                if winner == "push":
                    return JobStatusResponse(
                        job_id=job_id, status="complete", complete=True, silent=True
                    )
                # Only the poll that created the claim hands the reply over; a
                # repeat poll of the same finished job must not report a second
                # delivery to the plugin hooks below.
                delivered_here = status == "complete"

            # Tell plugins which reply was actually delivered: exactly one poll
            # creates the delivery claim, so this fires once per job (see
            # streams/delivery.py). The client sends the text right after this.
            if delivered_here and fresh_delivery:
                await run_reply_delivered_hooks(
                    DeliveredReply(
                        job_id=job_id,
                        whatsapp_jid=str((metadata or {}).get("whatsapp_jid") or ""),
                        text=response.full_response or "",
                        via="poll",
                        metadata=metadata or {},
                    )
                )

            return response

    except Exception as e:
        logger.error(f"Error getting job status for {job_id}: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get(
    "/chat/job/{job_id}/media/{index}",
    tags=["Chat"],
    response_class=Response,
    responses={200: {"content": {"image/jpeg": {}, "image/png": {}}}, 404: {}},
)
@limiter.exempt
async def get_job_media_file(request: Request, job_id: str, index: int):
    """
    Raw bytes of reply image `index` of a completed job.

    The chat clients call this for each entry of the job's `media` list and
    send the image to the chat the job came from. The bytes were downloaded
    by the SSRF-hardened `safe_fetch.fetch_public_image`, so no client ever
    fetches a model-chosen URL itself. 404 once the job's data has expired.
    """
    try:
        async with get_redis_client() as redis_client:
            metadata = await get_job_metadata(redis_client, job_id)
            items = (metadata or {}).get("media") or []
            item = next((m for m in items if m.get("index") == index), None)
            if item is None:
                raise HTTPException(status_code=404, detail="Media not found")
            data = await get_job_media(redis_client, job_id, index)
            if data is None:
                raise HTTPException(status_code=404, detail="Media not found")
            return Response(content=data, media_type=item["mimetype"])
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting media {index} for job {job_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error") from e


@router.post("/chat", response_model=ChatResponse, tags=["Chat"])
@limiter.limit(f"{settings.rate_limit_expensive}/minute")
async def chat(request: Request, chat_request: ChatRequest, db: Session = Depends(get_db)):
    """
    Non-streaming chat endpoint

    Alternative to `/chat/stream` that returns the complete response in a single JSON payload.

    **Request Body:**
    - `whatsapp_jid`: WhatsApp JID (e.g., "70253400879283@lid" or "1234567890@s.whatsapp.net")
    - `message`: User's message text

    **Response:**
    - `response`: Complete AI-generated response text
    """
    logger.info(f"Received chat request from {chat_request.whatsapp_jid}")

    if not _is_allowed(request, chat_request.whatsapp_jid, chat_request.phone):
        logger.warning(f"Blocked non-whitelisted JID: {chat_request.whatsapp_jid}")
        raise HTTPException(status_code=403, detail="Not authorized")

    # Plugin chat interceptors: `before_commands` may rewrite the message or
    # answer on its own (e.g. a natural-language login).
    turn = ChatTurn(
        request=chat_request,
        db=db,
        redis=None,
        surface="chat_sync",
        message=chat_request.message,
    )
    async with get_redis_client() as redis_client:
        turn.redis = redis_client
        for fn, _keys in interceptors("before_commands"):
            response = await fn(turn)
            if response is not None:
                return ChatResponse(
                    response=response.response,
                    contained_credentials=(
                        response.contained_credentials or turn.contained_credentials
                    ),
                )
    if turn.message != chat_request.message:
        chat_request = chat_request.model_copy(update={"message": turn.message})
        turn.request = chat_request

    try:
        # Get conversation history with type-specific limit
        history = get_conversation_history(
            db, chat_request.whatsapp_jid, chat_request.conversation_type
        )
        message_history = format_message_history(history) if history else None
        # Snapshot of the history handed to the run, for plugin reply drafts.
        run_history_text = " ".join(m.content for m in history or [])

        # Format message with sender name if provided (group message)
        content = (
            f"{chat_request.sender_name}: {chat_request.message}"
            if chat_request.sender_name
            else chat_request.message
        )
        marker = _location_marker(chat_request.location)
        if marker:
            content = f"{content}\n{marker}"
        content = apply_redactors(content)

        # Generate embedding for user message using embedding service
        user_embedding = None
        embedding_service_for_save = create_embedding_service(settings.gemini_api_key)
        if embedding_service_for_save:
            try:
                user_embedding = await embedding_service_for_save.generate(content)
                if user_embedding:
                    logger.info("Generated embedding for user message")
                else:
                    logger.warning("Failed to generate embedding (graceful degradation)")
            except Exception as e:
                logger.error(f"Embedding generation error (continuing anyway): {str(e)}")

        # Save user message with group context and embedding
        user_msg = save_message(
            db,
            chat_request.whatsapp_jid,
            "user",
            content,
            chat_request.conversation_type,
            sender_jid=chat_request.sender_jid,
            sender_name=chat_request.sender_name,
            embedding=user_embedding,
            phone=chat_request.phone,
            whatsapp_lid=chat_request.whatsapp_lid,
            name=_display_name(chat_request),
            whatsapp_message_id=chat_request.whatsapp_message_id,
        )

        # Prepare agent dependencies for semantic search tool (dependency injection)
        user = get_or_create_user(
            db,
            chat_request.whatsapp_jid,
            chat_request.conversation_type,
            phone=chat_request.phone,
            whatsapp_lid=chat_request.whatsapp_lid,
            name=_display_name(chat_request),
        )

        # `after_save` interceptors see the saved row; a returned response
        # replaces the AI answer for this synchronous call.
        turn.user = user
        turn.user_message_id = str(user_msg.id)
        async with get_redis_client() as redis_client:
            turn.redis = redis_client
            for fn, _keys in interceptors("after_save"):
                response = await fn(turn)
                if response is not None:
                    return ChatResponse(
                        response=response.response,
                        contained_credentials=(
                            response.contained_credentials or turn.contained_credentials
                        ),
                    )

        # Initialize embedding service following Pydantic AI best practices
        embedding_service = create_embedding_service(settings.gemini_api_key)

        # Initialize HTTP client and WhatsApp client for agent tools
        whatsapp_base_url = get_whatsapp_client_url(chat_request.client_id)
        async with httpx.AsyncClient(timeout=settings.whatsapp_client_timeout) as http_client:
            whatsapp_client = create_whatsapp_client(
                http_client=http_client,
                base_url=whatsapp_base_url,
                api_key=get_whatsapp_api_key(chat_request.client_id),
            )

            agent_deps = AgentDeps(
                db=db,
                user_id=str(user.id),
                whatsapp_jid=chat_request.whatsapp_jid,
                # The current message too, so semantic search never returns it
                recent_message_ids=[str(msg.id) for msg in history or []] + [str(user_msg.id)],
                embedding_service=embedding_service,
                http_client=http_client,
                whatsapp_client=whatsapp_client,
                current_message_id=chat_request.whatsapp_message_id,
                client_id=chat_request.client_id,
                user_text=chat_request.message,
            )
            await run_deps_extenders(turn.job_ext, agent_deps)

            # Get AI response (using formatted content) - consume stream into complete response
            ai_response = ""
            async for token in get_ai_response(content, message_history, agent_deps=agent_deps):
                ai_response += token

            # Plugin reply post-processors run before Markdown conversion.
            saved_tool_calls = agent_deps.tool_trace
            draft = ReplyDraft(
                text=ai_response,
                media=[],
                tool_calls=saved_tool_calls,
                deps=agent_deps,
                job_ext=turn.job_ext,
                history_text=run_history_text,
            )
            for postprocess in reply_postprocessors():
                try:
                    # Hand it a copy: a plugin that mutates the draft and then
                    # raises must not leave partial edits in the one we keep.
                    draft = await postprocess(dataclasses.replace(draft, media=list(draft.media)))
                except Exception:
                    # A failing plugin must never lose the reply: log it and keep
                    # the draft from before it ran.
                    logger.error("Reply post-processor failed", exc_info=True)
            ai_response = draft.text
            saved_tool_calls = draft.tool_calls

            # A plugin checks the final text against this run's real tool
            # returns. Core only logs here: a written reply must still reach
            # the user, and a plugin that wants to change it registers a reply
            # post-processor (they ran above). A problem on the scheduled-send
            # path, which has no post-processor, does reject and rewrite the text.
            text_problems = run_generated_text_checks(
                TextCheck(
                    text=ai_response,
                    surface="reply",
                    tool_returns=list(agent_deps.tool_returns),
                    deps=agent_deps,
                )
            )
            if text_problems:
                logger.warning(f"Generated-text check reported: {'; '.join(text_problems)}")

            # Same backstop as streams/processor.py: the model drifts into Markdown.
            ai_response = markdown_to_whatsapp(ai_response)

        # Generate embedding for assistant response using embedding service
        assistant_embedding = None
        if embedding_service_for_save:
            try:
                assistant_embedding = await embedding_service_for_save.generate(ai_response)
            except Exception as e:
                logger.error(f"Error generating assistant embedding: {str(e)}")

        # Save assistant response (no sender info for bot) with embedding
        save_message(
            db,
            chat_request.whatsapp_jid,
            "assistant",
            ai_response,
            chat_request.conversation_type,
            embedding=assistant_embedding,
            tool_calls=saved_tool_calls,
        )

        return ChatResponse(response=ai_response, contained_credentials=turn.contained_credentials)

    except (*MODEL_ERRORS, UsageLimitExceeded) as e:
        # Same classification as streams/processor.py: the model chain failed
        # (transient provider outage, both DeepSeek and Gemini down, exhausted
        # retries). 503 tells the caller it is retryable; nothing is saved as the
        # assistant turn and no provider detail leaks into the response.
        logger.error(f"AI model error in /chat: {e}", exc_info=True)
        raise HTTPException(status_code=503, detail="AI model temporarily unavailable") from e
    except Exception as e:
        logger.error(f"Error processing chat: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error")
