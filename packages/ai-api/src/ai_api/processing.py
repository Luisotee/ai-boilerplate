"""
PDF processing module with pluggable parser (LlamaParse primary, Docling fallback).

Handles background processing of uploaded PDFs: cloud-based parsing via LlamaParse
by default, local Docling fallback when installed, token-aware chunking with
tiktoken, embedding generation, and storage in the database.
"""

import asyncio
import importlib.util
import os
import re
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx
import tiktoken
from google.genai import errors as genai_errors

from .config import settings
from .database import SessionLocal
from .embeddings import EMBED_BATCH_SIZE, create_embedding_service
from .kb_models import KB_EMBEDDING_FORMAT, KnowledgeBaseChunk, KnowledgeBaseDocument
from .logger import logger
from .pdf_standin import NoTextLayerError, StandinError, extract_text_pages, pdf_page_count
from .runtime_config import runtime_config

# (page_number, markdown_text) — the intermediate representation both parsers emit.
PageContent = tuple[int, str]


SCANNED_PDF_NOTICE = (
    "I couldn't read the PDF '{filename}': it looks like a scanned document with no "
    "selectable text. If you can, send a version with text (not scanned) or a shorter excerpt."
)


class ScannedPDFError(Exception):
    """A chat PDF read by the local stand-in has no text layer (a scan). Never
    retried (`is_retriable_error` is False for it); the user gets `notice` instead
    of the bare ❌, and it is not a bug worth a report."""

    def __init__(self, filename: str | None = None):
        super().__init__("PDF has no selectable text (scanned document)")
        self.notice = SCANNED_PDF_NOTICE.format(filename=filename or "PDF")


# Regex for markdown headings (ATX style): `# Heading`, `## Subheading`, etc.
_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", re.MULTILINE)

# A fenced code block opens with up to three spaces then ``` or ~~~.
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(```|~~~)")

#: Cap on the text one page contributes to heading/fence scanning. A parser can
#: return a very large page from attacker bytes, and the scan is linear but the
#: work still grows with it.
_MAX_PAGE_SCAN_CHARS = 400_000


def _strip_code_fences(md: str) -> str:
    """Remove fenced code blocks so `# comments` inside code aren't treated as headings.

    A single linear pass over lines: the previous non-greedy DOTALL regex
    rescanned toward the end of the page for every unmatched opener, so a page
    full of lone ``` lines was quadratic.
    """
    out: list[str] = []
    open_fence: str | None = None
    for line in md.splitlines(keepends=True):
        if open_fence is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                open_fence = match.group(1)
                continue
            out.append(line)
        elif line.lstrip(" \t").startswith(open_fence):
            open_fence = None
    return "".join(out)


# Errors the auto-mode dispatcher will recover from by falling back to Docling.
# Programming errors (TypeError, AttributeError, ImportError, KeyError) propagate
# so SDK signature drift surfaces as a real bug instead of a silent reroute.
_PARSER_RECOVERABLE_BASES: list[type[BaseException]] = [
    httpx.HTTPError,
    asyncio.TimeoutError,
    TimeoutError,
    ConnectionError,
    OSError,
    ValueError,
]
try:
    # Public re-export in llama-cloud>=2.4. Base class for APIStatusError,
    # APIConnectionError, APITimeoutError — covers HTTP 4xx/5xx responses
    # plus transport errors the SDK wraps.
    from llama_cloud import APIError as _LlamaApiError

    _PARSER_RECOVERABLE_BASES.append(_LlamaApiError)
except ImportError:
    pass

_RECOVERABLE_PARSER_ERRORS: tuple[type[BaseException], ...] = tuple(_PARSER_RECOVERABLE_BASES)


@dataclass
class ParsedChunk:
    """Parser-agnostic chunk consumed by `_generate_and_store_embeddings`."""

    text: str
    token_count: int
    page_numbers: list[int] = field(default_factory=list)
    headings: list[str] = field(default_factory=list)
    doc_item_count: int = 0
    # Enclosing section headings, outermost first, carried across pages (a
    # section that continues onto the next page keeps its path).
    heading_path: list[str] = field(default_factory=list)


def _update_heading_stack(stack: list[tuple[int, str]], level: int, title: str) -> None:
    """Apply one Markdown heading to the open-section stack (level 1 = `#`)."""
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, title))


def document_title(original_filename: str | None) -> str | None:
    """Readable document title for embeddings: the filename without extension."""
    if not original_filename:
        return None
    title = re.sub(r"[_\s]+", " ", Path(original_filename).stem.replace("-", " ")).strip()
    return title or None


def embedding_text(content: str, heading_path: list[str] | None) -> str:
    """What a chunk's embedding is computed from: heading path + chunk text.

    The document title goes separately, as Gemini's ``title`` for
    RETRIEVAL_DOCUMENT. Used for new chunks and by scripts/reembed_kb.py.
    """
    path = " > ".join(h for h in (heading_path or []) if h)
    return f"{path}\n\n{content}" if path else content


def _docling_available() -> bool:
    """Check whether the optional `docling` extra is installed."""
    return importlib.util.find_spec("docling") is not None


async def _parse_pdf_with_llamaparse(file_path: str) -> list[PageContent]:
    """Parse a PDF via the LlamaParse cloud API (llama-cloud SDK, Parse API v2)."""
    from llama_cloud import AsyncLlamaCloud

    from .llama_credits import LLAMA_CLOUD_DEFAULT_BASE_URL

    if not settings.llama_cloud_api_key:
        raise ValueError(
            "LLAMA_CLOUD_API_KEY not configured — cannot parse via LlamaParse. "
            "Get a key at https://cloud.llamaindex.ai or set PDF_PARSER=docling."
        )

    async with AsyncLlamaCloud(
        api_key=settings.llama_cloud_api_key,
        base_url=settings.llama_cloud_base_url or LLAMA_CLOUD_DEFAULT_BASE_URL,
    ) as client:
        file_obj = await client.files.create(file=Path(file_path), purpose="parse")
        try:
            result = await client.parsing.parse(
                file_id=file_obj.id,
                tier=runtime_config.get("llamaparse_tier"),
                version="latest",
                expand=["markdown"],
            )
        finally:
            # LlamaCloud retains uploaded files indefinitely; always clean up so
            # a parsing loop doesn't eventually hit account storage limits.
            try:
                await client.files.delete(file_obj.id)
            except Exception as delete_err:
                logger.warning(
                    f"Failed to delete uploaded LlamaCloud file {file_obj.id}: {delete_err}"
                )

    if result.markdown is None or not result.markdown.pages:
        raise ValueError("LlamaParse returned an empty result (no markdown pages).")

    pages: list[PageContent] = []
    skipped_blank = 0
    skipped_failed = 0
    for i, page in enumerate(result.markdown.pages):
        # `MarkdownPage` is a union: success pages have `.markdown`, failed pages
        # have `.error` and no `.markdown` attribute. Handle both safely.
        page_no = getattr(page, "page_number", i + 1)
        if getattr(page, "success", True) is False:
            skipped_failed += 1
            logger.warning(
                f"LlamaParse failed page {page_no}: {getattr(page, 'error', 'unknown error')}"
            )
            continue
        md = getattr(page, "markdown", None)
        if md is None:
            skipped_blank += 1
            continue
        pages.append((page_no, md))
    if skipped_blank:
        logger.warning(f"LlamaParse returned None markdown for {skipped_blank} page(s); skipped.")
    if skipped_failed:
        logger.warning(f"LlamaParse reported {skipped_failed} failed page(s); skipped.")
    return pages


# Docling conversion runs in native code that can't be cancelled from Python.
# One dedicated thread: concurrent documents wait here, in the event loop, for
# the one conversion to finish instead of queueing inside the executor, where
# their parse deadline would include the wait. After a timeout the abandoned
# future is remembered: further conversions are refused (retriably) until it
# exits.
_docling_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="docling")
_docling_abandoned: Future | None = None
_docling_lock: asyncio.Lock | None = None
_docling_lock_loop: asyncio.AbstractEventLoop | None = None


def _docling_lock_for_loop() -> asyncio.Lock:
    """The running loop's Docling guard (one per loop: tests use several)."""
    global _docling_lock, _docling_lock_loop
    loop = asyncio.get_running_loop()
    if _docling_lock is None or _docling_lock_loop is not loop:
        _docling_lock = asyncio.Lock()
        _docling_lock_loop = loop
    return _docling_lock


async def _parse_pdf_with_docling(file_path: str) -> list[PageContent]:
    """Parse a PDF with the local Docling pipeline and flatten to per-page markdown."""
    if not _docling_available():
        raise RuntimeError(
            "Docling is not installed. Install the optional extra with "
            "`uv sync --extra docling` (also requires poppler-utils + tesseract-ocr) "
            "or configure LLAMA_CLOUD_API_KEY to use LlamaParse."
        )

    from docling.document_converter import DocumentConverter

    def _convert() -> list[PageContent]:
        result = DocumentConverter().convert(file_path)
        doc = result.document
        page_count = getattr(result.input, "page_count", None) or 1

        # Probe per-page export support once. Older docling versions don't accept
        # the page_no kwarg — degrade to whole-doc dump and warn loudly so
        # operators know citations are now inaccurate.
        try:
            first = doc.export_to_markdown(page_no=1)
        except TypeError:
            logger.warning(
                "Docling lacks per-page export (page_no kwarg unsupported). "
                "Returning whole document as page 1 — citations will be inaccurate. "
                "Upgrade docling or set PDF_PARSER=llamaparse to fix."
            )
            return [(1, doc.export_to_markdown())]

        pages: list[PageContent] = [(1, first)]
        for page_no in range(2, page_count + 1):
            pages.append((page_no, doc.export_to_markdown(page_no=page_no)))
        return pages

    # Docling runs on one worker thread; the guard makes concurrent documents
    # wait their turn here rather than inside the executor, so the parse timeout
    # bounds the conversion and not the time queued behind another document.
    # Only a conversion that timed out blocks the next one (retriably, with a
    # TimeoutError the consumer retries instead of dead-lettering): its thread
    # still holds the worker. The guard makes the executor idle on submit, so a
    # future is remembered as abandoned only if it was actually running.
    global _docling_abandoned
    async with _docling_lock_for_loop():
        if _docling_abandoned is not None:
            if not _docling_abandoned.done():
                raise TimeoutError(
                    "Docling is still finishing a timed-out conversion; retry this document later"
                )
            _docling_abandoned = None
        future = _docling_executor.submit(_convert)
        try:
            return await asyncio.wait_for(
                asyncio.wrap_future(future),
                timeout=settings.kb_parse_timeout_seconds,
            )
        except TimeoutError:
            # The thread keeps running; remember it so the next conversion is
            # refused until it returns instead of starting on top of it.
            _docling_abandoned = future
            logger.error(
                f"Docling conversion timed out after {settings.kb_parse_timeout_seconds}s; "
                "its thread is still running and further conversions are held"
            )
            raise


def _standin_reason_for(error: BaseException) -> str | None:
    """Why a failed LlamaParse call lets a chat PDF fall back to the local reader,
    or None when it must fail as before: out of credits (402), or what
    `is_retriable_error` would retry (408/429/5xx, timeouts, connection)."""
    try:
        from llama_cloud import APIStatusError
    except ImportError:  # pragma: no cover - llama-cloud is a hard dependency
        APIStatusError = None  # noqa: N806
    if APIStatusError is not None and isinstance(error, APIStatusError):
        if error.status_code == 402:
            return "llamaparse_no_credits"
    return "llamaparse_failed" if is_retriable_error(error) else None


async def _parse_pdf_with_standin(
    file_path: str, reason: str, total_pages: int | None
) -> tuple[list[PageContent], dict]:
    """Read the first pages of a chat PDF with the local pdftotext reader.

    Raises:
        NoTextLayerError: a scan. StandinError: the reader failed.
    """
    if total_pages is None:
        total_pages = await pdf_page_count(file_path)
    result = await extract_text_pages(
        file_path,
        max_pages=int(runtime_config.get("chat_pdf_standin_max_pages")),
        max_chars=int(runtime_config.get("chat_pdf_standin_max_chars")),
        total_pages=total_pages,
    )
    metadata = {
        "parser": "pdftotext",
        "parser_mode": "standin",
        "fallback_reason": reason,
        "page_count": result.page_count,
        "total_pages": result.total_pages,
        "truncated": result.truncated,
    }
    logger.info(
        f"[standin] Read {result.page_count}/{result.total_pages or '?'} pages "
        f"({result.chars} chars, truncated={result.truncated}) of {file_path}: {reason}"
    )
    return result.pages, metadata


async def _too_big_for_llamaparse(file_path: str) -> tuple[str | None, int | None]:
    """(reason, page count): "size_limit" / "page_limit" when a chat PDF is over
    the LlamaParse caps, so it is never uploaded (no credits spent). The page
    count is None when it was not needed or pdfinfo could not tell (then only
    the size decides)."""
    max_bytes = int(runtime_config.get("chat_pdf_llamaparse_max_mb")) * 1024 * 1024
    if os.path.getsize(file_path) > max_bytes:
        return "size_limit", None
    pages = await pdf_page_count(file_path)
    if pages is not None and pages > int(runtime_config.get("chat_pdf_llamaparse_max_pages")):
        return "page_limit", pages
    return None, pages


async def _parse_pdf(
    file_path: str, *, standin_allowed: bool = False, filename: str | None = None
) -> tuple[list[PageContent], dict]:
    """
    Dispatch PDF parsing based on `settings.pdf_parser`.

    ``standin_allowed`` is True for a CHAT PDF only (never a KB document, never
    when disabled): then, where LlamaParse is the parser that would run, the
    local pdftotext reader takes over when the PDF is too big for LlamaParse
    (checked before any credit is spent), when there is no LlamaParse key, or
    when LlamaParse fails recoverably (402, 408/429/5xx, timeout, connection).
    Docling's paths are untouched: ``PDF_PARSER=docling`` and auto's Docling
    fallback behave as ever.

    A stand-in failure after a LlamaParse failure re-raises that failure, so the
    queue's retry stays the fallback of the fallback. A scan after a *retriable*
    LlamaParse failure does the same (LlamaParse reads scans, so a retry may
    work); after a 402 or a too-big PDF nothing will, so it is a ScannedPDFError.

    Returns:
        Tuple of (pages, metadata). Metadata includes `parser` (the one that
        actually succeeded); the stand-in adds `parser_mode`, `fallback_reason`,
        `total_pages`, `truncated` and its own `page_count`.
    """
    choice = runtime_config.get("pdf_parser")
    has_key = bool(settings.llama_cloud_api_key)
    docling_ready = _docling_available()

    async def _run_llamaparse(
        timeout: float | None = None,
    ) -> tuple[list[PageContent], dict]:
        pages = await asyncio.wait_for(
            _parse_pdf_with_llamaparse(file_path),
            timeout=timeout or runtime_config.get("llamaparse_timeout_seconds"),
        )
        return pages, {"parser": "llamaparse"}

    async def _run_docling() -> tuple[list[PageContent], dict]:
        pages = await _parse_pdf_with_docling(file_path)
        return pages, {"parser": "docling"}

    async def _docling_fallback(llama_err: BaseException) -> tuple[list[PageContent], dict]:
        if docling_ready:
            logger.warning("LlamaParse failed; falling back to Docling.", exc_info=True)
            try:
                return await _run_docling()
            except Exception as docling_err:
                raise docling_err from llama_err
        logger.error("LlamaParse failed and Docling extra is not installed.", exc_info=True)
        raise llama_err

    # Does LlamaParse (rather than Docling) decide this PDF? Then the stand-in may.
    llamaparse_decides = choice == "llamaparse" or (
        choice == "auto" and (has_key or not docling_ready)
    )
    if standin_allowed and llamaparse_decides:
        reason, total_pages = await _too_big_for_llamaparse(file_path)
        if has_key and reason is None:
            try:
                # Leaves the rest of the document's budget to the stand-in and embeddings.
                return await _run_llamaparse(
                    min(
                        runtime_config.get("llamaparse_timeout_seconds"),
                        max(30, settings.kb_processing_timeout_seconds // 2),
                    )
                )
            except Exception as llamaparse_error:
                if choice == "auto" and docling_ready:
                    # Docling's own fallback, as without the stand-in.
                    if not isinstance(llamaparse_error, _RECOVERABLE_PARSER_ERRORS):
                        raise
                    return await _docling_fallback(llamaparse_error)
                reason = _standin_reason_for(llamaparse_error)
                if reason is None:
                    raise
                logger.warning(
                    f"[standin] LlamaParse failed ({type(llamaparse_error).__name__}); "
                    f"reading {file_path} locally: {reason}"
                )
                try:
                    return await _parse_pdf_with_standin(file_path, reason, total_pages)
                except NoTextLayerError:
                    if reason == "llamaparse_no_credits":
                        raise ScannedPDFError(filename) from None
                    raise llamaparse_error from None
                except StandinError:
                    logger.warning("[standin] The local reader failed too", exc_info=True)
                    raise llamaparse_error from None
        try:
            return await _parse_pdf_with_standin(
                file_path, reason or "no_llamaparse_key", total_pages
            )
        except NoTextLayerError:
            raise ScannedPDFError(filename) from None
        except StandinError as e:
            raise ValueError(f"Could not read the PDF locally: {e}") from e

    if choice == "llamaparse":
        return await _run_llamaparse()

    if choice == "docling":
        return await _run_docling()

    # auto
    if has_key:
        try:
            return await _run_llamaparse()
        except _RECOVERABLE_PARSER_ERRORS as llama_err:
            return await _docling_fallback(llama_err)

    # auto + no key
    if docling_ready:
        logger.info("No LLAMA_CLOUD_API_KEY set — using Docling fallback.")
        return await _run_docling()

    raise ValueError(
        "No PDF parser is available. Set LLAMA_CLOUD_API_KEY or install the "
        "`docling` extra (`uv sync --extra docling`)."
    )


def _chunk_pages_tiktoken(
    pages: list[PageContent],
    max_tokens: int,
    encoder: "tiktoken.Encoding",
) -> list[ParsedChunk]:
    """
    Split per-page markdown into token-limited chunks via paragraph-greedy packing.

    Paragraphs (split on blank lines) are packed into chunks up to `max_tokens`.
    Pages are chunked independently — we don't merge across page boundaries, which
    keeps `page_number` authoritative for citations.

    Oversized single paragraphs fall back to byte-level token-window splitting,
    decoded with `errors="ignore"` so multi-byte UTF-8 characters that span a
    BPE token boundary don't produce U+FFFD garbage in the stored text.
    """
    chunks: list[ParsedChunk] = []
    # Open sections (level, title), carried across pages for heading_path.
    stack: list[tuple[int, str]] = []

    for page_no, md in pages:
        if not md or not md.strip():
            continue
        if len(md) > _MAX_PAGE_SCAN_CHARS:
            md = md[:_MAX_PAGE_SCAN_CHARS]

        page_heading_matches = list(_HEADING_RE.finditer(_strip_code_fences(md)))
        page_headings = [m.group(2).strip() for m in page_heading_matches]
        # Real headings on this page (outside code fences), to tell them apart
        # from `# comments` when walking paragraph by paragraph.
        real_headings = {(len(m.group(1)), m.group(2).strip()) for m in page_heading_matches}
        paragraphs = [p for p in md.split("\n\n") if p.strip()]
        buf: list[str] = []
        buf_tokens = 0
        buf_path: list[str] = []

        def _apply_headings(para: str) -> None:
            for m in _HEADING_RE.finditer(para):
                key = (len(m.group(1)), m.group(2).strip())
                if key in real_headings:
                    _update_heading_stack(stack, *key)

        def _flush() -> None:
            nonlocal buf, buf_tokens
            if not buf:
                return
            text = "\n\n".join(buf)
            inner_headings = [
                m.group(2).strip() for m in _HEADING_RE.finditer(_strip_code_fences(text))
            ]
            chunks.append(
                ParsedChunk(
                    text=text,
                    token_count=buf_tokens,
                    page_numbers=[page_no],
                    headings=inner_headings or page_headings[:1],
                    doc_item_count=1,
                    heading_path=buf_path,
                )
            )
            buf = []
            buf_tokens = 0

        for para in paragraphs:
            tokens = encoder.encode(para)
            if len(tokens) > max_tokens:
                _flush()
                _apply_headings(para)
                para_path = [title for _, title in stack]
                # Token-window split for a single oversized paragraph. Decode via
                # bytes so split-codepoint sequences don't surface as U+FFFD.
                for start in range(0, len(tokens), max_tokens):
                    window = tokens[start : start + max_tokens]
                    text = encoder.decode_bytes(window).decode("utf-8", errors="ignore")
                    chunks.append(
                        ParsedChunk(
                            text=text,
                            token_count=len(window),
                            page_numbers=[page_no],
                            headings=page_headings[:1],
                            doc_item_count=1,
                            heading_path=para_path,
                        )
                    )
                continue

            if buf_tokens + len(tokens) > max_tokens:
                _flush()
            _apply_headings(para)
            if not buf:
                # A chunk's path is the open sections at its first paragraph,
                # including a heading that paragraph opens.
                buf_path = [title for _, title in stack]
            buf.append(para)
            buf_tokens += len(tokens)

        _flush()

    return chunks


async def process_pdf_document(
    document_id: str,
    file_path: str,
    whatsapp_jid: str | None = None,
    *,
    raise_on_failure: bool = False,
) -> str | None:
    """
    Process an uploaded PDF document with timeout constraints.

    Called by the PDF stream consumer (`streams/pdf_consumer.py`) in the worker.

    Applies multi-level timeouts:
    - Overall processing timeout (KB_PROCESSING_TIMEOUT_SECONDS)
    - Parser timeout (LLAMAPARSE_TIMEOUT_SECONDS / KB_PARSE_TIMEOUT_SECONDS)
    - Per-embedding timeout (KB_EMBEDDING_TIMEOUT_SECONDS)
    - Batch embedding timeout (KB_EMBEDDING_BATCH_TIMEOUT_SECONDS)

    Failures are always recorded on the document row (status + error_message).
    With ``raise_on_failure=True`` the exception is re-raised afterwards so the
    caller can decide whether to retry (see ``is_retriable_error``).

    Re-running it for the same document is safe: chunks left by an earlier
    attempt are deleted once the new parse succeeded, just before the new ones
    are stored (a failed parse leaves them).

    Returns:
        The document's final status (``completed`` / ``partial`` / ``failed``),
        or None when the document row no longer exists.
    """
    try:
        return await asyncio.wait_for(
            _process_pdf_document_impl(
                document_id, file_path, whatsapp_jid, raise_on_failure=raise_on_failure
            ),
            timeout=settings.kb_processing_timeout_seconds,
        )
    except TimeoutError:
        logger.error(
            f"❌ Document processing timeout after {settings.kb_processing_timeout_seconds}s: {document_id}"
        )
        db = SessionLocal()
        try:
            document = db.query(KnowledgeBaseDocument).filter_by(id=document_id).first()
            if document:
                document.status = "failed"
                document.error_message = (
                    f"Processing timeout after {settings.kb_processing_timeout_seconds} seconds"
                )
                document.processed_date = datetime.now(UTC)
                db.commit()
        except Exception as update_error:
            logger.error(f"Failed to update document status after timeout: {update_error}")
        finally:
            db.close()
        if raise_on_failure:
            raise
        return "failed"


async def _process_pdf_document_impl(
    document_id: str,
    file_path: str,
    whatsapp_jid: str | None = None,
    *,
    raise_on_failure: bool = False,
) -> str | None:
    """Internal implementation of PDF processing with individual timeouts."""
    db = SessionLocal()
    encoder = tiktoken.get_encoding("cl100k_base")

    try:
        logger.info(f"Starting processing for document {document_id}")

        document = db.query(KnowledgeBaseDocument).filter_by(id=document_id).first()
        if not document:
            logger.error(f"Document {document_id} not found in database")
            return None

        document.status = "processing"
        document.error_message = None  # a retry must not keep an earlier attempt's error
        db.commit()
        logger.info(f"Document status updated to 'processing': {document.original_filename}")

        if not Path(file_path).exists():
            raise FileNotFoundError(f"PDF file not found: {file_path}")

        # A chat PDF (never a KB document) may be read by the local stand-in
        standin_allowed = document.is_conversation_scoped is True and bool(
            runtime_config.get("chat_pdf_standin_enabled")
        )

        # Step 1: Parse PDF (LlamaParse primary, Docling fallback; chat PDFs
        # LlamaParse cannot read go to the local stand-in)
        logger.info(
            f"Parsing PDF (mode: {settings.pdf_parser}, stand-in allowed: {standin_allowed}): "
            f"{file_path}"
        )
        try:
            pages, parser_metadata = await _parse_pdf(
                file_path, standin_allowed=standin_allowed, filename=document.original_filename
            )
        except TimeoutError:
            raise ValueError(
                "PDF parsing timeout. PDF may be corrupt, too large, or the parser is unreachable."
            )

        if not pages:
            raise ValueError("Parser returned no pages")

        logger.info(f"Parsed {len(pages)} pages via {parser_metadata['parser']}")

        # Step 2: Record metadata
        metadata = {
            "page_count": len(pages),
            **parser_metadata,
            "processing_date": datetime.now(UTC).isoformat(),
        }
        document.doc_metadata = metadata
        db.commit()
        logger.info(f"Updated document metadata: {metadata}")

        # Step 3: Embedding service
        embedding_service = create_embedding_service(settings.gemini_api_key)
        if not embedding_service:
            raise ValueError("GEMINI_API_KEY not configured - cannot generate embeddings")

        # Step 4: Chunk pages with tiktoken
        logger.info(f"Chunking document by page (max_tokens: {settings.kb_max_chunk_tokens})")
        # Off the event loop: a stand-in reading can be 400k characters, and the
        # worker's other consumers and heartbeat share this loop.
        chunks = await asyncio.to_thread(
            _chunk_pages_tiktoken, pages, settings.kb_max_chunk_tokens, encoder
        )
        logger.info(f"Generated {len(chunks)} chunks from document")

        if not chunks:
            raise ValueError("Chunker produced no valid chunks")

        # A retry (or a job reclaimed from a crashed worker) may find chunks stored
        # by an earlier attempt. Drop them only now, with a fresh parse in hand:
        # deleting before the parse left a document with 0 chunks whenever the
        # parser refused it (LlamaParse 402, outage).
        db.query(KnowledgeBaseChunk).filter_by(document_id=document_id).delete(
            synchronize_session=False
        )
        db.commit()

        # Step 5: Generate embeddings with batch timeout
        logger.info("Generating embeddings and storing chunks...")
        try:
            stored_count, failure_metadata = await asyncio.wait_for(
                _generate_and_store_embeddings(
                    chunks=chunks,
                    embedding_service=embedding_service,
                    document_id=document_id,
                    db=db,
                    title=document_title(document.original_filename),
                ),
                timeout=settings.kb_embedding_batch_timeout_seconds,
            )
        except TimeoutError:
            actual_count = db.query(KnowledgeBaseChunk).filter_by(document_id=document_id).count()
            logger.warning(
                f"Embedding timeout after {settings.kb_embedding_batch_timeout_seconds}s. "
                f"Committed {actual_count}/{len(chunks)} chunks."
            )
            raise ValueError(
                f"Embedding generation timeout after {settings.kb_embedding_batch_timeout_seconds} seconds. "
                f"Successfully committed {actual_count} of {len(chunks)} chunks."
            )

        logger.info(
            f"Stored {stored_count}/{failure_metadata['total_chunks_parsed']} chunks "
            f"(skipped: {failure_metadata['chunks_skipped']})"
        )

        # Step 6: Update document status based on completeness
        if stored_count == 0:
            document.status = "failed"
            document.error_message = (
                f"No chunk could be embedded ({failure_metadata['chunks_skipped']} skipped); "
                "the embedding service may be unavailable"
            )
        elif failure_metadata["chunks_skipped"] > 0:
            document.status = "partial"
            logger.warning(
                f"Document {document_id} partially processed: "
                f"{stored_count}/{failure_metadata['total_chunks_parsed']} chunks. "
                f"Skipped {failure_metadata['chunks_skipped']} chunks due to errors."
            )
        else:
            document.status = "completed"

        document.processed_date = datetime.now(UTC)
        document.chunk_count = stored_count

        if failure_metadata["chunks_skipped"] > 0:
            # Assign a NEW dict: an in-place mutation of a JSON column is invisible
            # to SQLAlchemy's change tracking, so it was silently never persisted.
            document.doc_metadata = {
                **(document.doc_metadata or {}),
                "processing_errors": {
                    "total_chunks_parsed": failure_metadata["total_chunks_parsed"],
                    "chunks_stored": stored_count,
                    "chunks_skipped": failure_metadata["chunks_skipped"],
                    "skipped_chunk_indices": failure_metadata["skipped_chunk_indices"],
                    "failure_summary": {
                        "embedding_timeout": sum(
                            1
                            for r in failure_metadata["failure_reasons"].values()
                            if r == "embedding_timeout"
                        ),
                        "embedding_generation_failed": sum(
                            1
                            for r in failure_metadata["failure_reasons"].values()
                            if r == "embedding_generation_failed"
                        ),
                    },
                },
            }

        db.commit()

        logger.info(
            f"✅ Processed document {document_id}: {document.original_filename} "
            f"({stored_count} chunks, status: {document.status})"
        )
        return document.status

    except Exception as e:
        logger.error(f"❌ Error processing document {document_id}: {str(e)}", exc_info=True)

        final_status = "failed"
        try:
            document = db.query(KnowledgeBaseDocument).filter_by(id=document_id).first()
            if document:
                actual_chunk_count = (
                    db.query(KnowledgeBaseChunk).filter_by(document_id=document_id).count()
                )
                if actual_chunk_count > 0:
                    document.status = "partial"
                    logger.info(
                        f"Document {document_id} partially processed: "
                        f"{actual_chunk_count} chunks committed before failure"
                    )
                else:
                    document.status = "failed"

                document.chunk_count = actual_chunk_count
                document.error_message = str(e)
                document.processed_date = datetime.now(UTC)
                db.commit()

                final_status = document.status
                logger.info(
                    f"Document {document_id} marked as {document.status} "
                    f"with {actual_chunk_count} chunks"
                )
        except Exception as update_error:
            logger.error(f"Failed to update document status: {str(update_error)}")
            db.rollback()

        if raise_on_failure:
            raise
        return final_status

    finally:
        db.close()
        logger.info(f"Processing completed for document {document_id}")


def embedding_batch_timeout(batch_size: int) -> float:
    """Timeout for one batch embedding call: the per-call timeout, scaled up to 4x."""
    return settings.kb_embedding_timeout_seconds * max(1, min(batch_size, 4))


async def _embed_one(embedding_service, text: str, title: str | None) -> list[float] | None:
    """Single-chunk embedding call (the fallback path) under the per-call timeout."""
    return await asyncio.wait_for(
        embedding_service.generate(text, task_type="RETRIEVAL_DOCUMENT", title=title),
        timeout=settings.kb_embedding_timeout_seconds,
    )


async def _generate_and_store_embeddings(
    chunks: list[ParsedChunk],
    embedding_service,
    document_id: str,
    db,
    title: str | None = None,
) -> tuple[int, dict]:
    """Embed parsed chunks in batches and store them.

    Each batch of EMBED_BATCH_SIZE chunks is one embedding call (title +
    heading path + chunk, see ``embedding_text``), under
    ``embedding_batch_timeout``. A retriable failure (timeout, 429, 5xx; see
    ``is_retriable_error``) is raised, so the PDF queue retries the document
    later instead of firing one call per chunk at a rate-limited API. Any
    other batch failure falls back to one call per chunk, so a single bad
    chunk only skips itself.
    """
    stored_count = 0
    skipped_chunks: list[int] = []
    failure_reasons: dict[int, str] = {}

    for start in range(0, len(chunks), EMBED_BATCH_SIZE):
        batch = chunks[start : start + EMBED_BATCH_SIZE]
        texts = [embedding_text(chunk.text, chunk.heading_path) for chunk in batch]

        vectors: list[list[float]] | None
        try:
            vectors = await asyncio.wait_for(
                embedding_service.embed_documents(texts, title=title),
                timeout=embedding_batch_timeout(len(batch)),
            )
        except Exception as e:
            if is_retriable_error(e):
                logger.warning(
                    f"Batch embedding failed for chunks {start}-{start + len(batch) - 1} "
                    f"({type(e).__name__}); leaving the document to the queue's retry"
                )
                raise
            logger.warning(
                f"Batch embedding failed for chunks {start}-{start + len(batch) - 1} "
                f"({type(e).__name__}); embedding them one by one"
            )
            vectors = None

        for offset, chunk in enumerate(batch):
            i = start + offset
            primary_page = chunk.page_numbers[0] if chunk.page_numbers else None
            primary_heading = chunk.headings[0] if chunk.headings else None
            chunk_metadata = {
                "all_page_numbers": chunk.page_numbers,
                "all_headings": chunk.headings,
                "heading_path": chunk.heading_path,
                "doc_item_count": chunk.doc_item_count,
            }

            logger.debug(
                f"Chunk {i}: page={primary_page}, heading={primary_heading}, tokens={chunk.token_count}"
            )

            if vectors is not None:
                chunk_embedding = vectors[offset]
            else:
                try:
                    chunk_embedding = await _embed_one(embedding_service, texts[offset], title)
                except TimeoutError:
                    logger.warning(
                        f"Embedding timeout for chunk {i} after {settings.kb_embedding_timeout_seconds}s - skipping"
                    )
                    skipped_chunks.append(i)
                    failure_reasons[i] = "embedding_timeout"
                    continue

            if not chunk_embedding:
                logger.warning(f"Failed to generate embedding for chunk {i} - skipping")
                skipped_chunks.append(i)
                failure_reasons[i] = "embedding_generation_failed"
                continue

            db.add(
                KnowledgeBaseChunk(
                    document_id=document_id,
                    chunk_index=i,
                    content=chunk.text,
                    content_type="text",
                    page_number=primary_page,
                    heading=primary_heading,
                    embedding=chunk_embedding,
                    embedding_generated_at=datetime.now(UTC),
                    embedding_format=KB_EMBEDDING_FORMAT,
                    token_count=chunk.token_count,
                    chunk_metadata=chunk_metadata,
                )
            )
            stored_count += 1

        db.commit()
        logger.debug(f"Committed chunks up to {start + len(batch)}")

    failure_metadata = {
        "total_chunks_parsed": len(chunks),
        "chunks_stored": stored_count,
        "chunks_skipped": len(skipped_chunks),
        "skipped_chunk_indices": skipped_chunks,
        "failure_reasons": failure_reasons,
    }

    return stored_count, failure_metadata


# HTTP statuses worth retrying: rate limiting and upstream/server failures.
_RETRIABLE_HTTP_STATUSES = frozenset({408, 429, 500, 502, 503, 504})


def _is_retriable_single(error: BaseException) -> bool:
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return True
    if isinstance(error, httpx.TransportError):  # connect/read/write errors + timeouts
        return True
    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code in _RETRIABLE_HTTP_STATUSES
    if isinstance(error, ConnectionError):
        return True
    if isinstance(error, genai_errors.APIError):  # Gemini embeddings
        return error.code in _RETRIABLE_HTTP_STATUSES
    try:
        from llama_cloud import APIConnectionError, APIStatusError
    except ImportError:  # pragma: no cover - llama-cloud is a hard dependency
        return False
    if isinstance(error, APIConnectionError):  # includes APITimeoutError
        return True
    if isinstance(error, APIStatusError):
        return error.status_code in _RETRIABLE_HTTP_STATUSES
    return False


def is_retriable_error(error: BaseException) -> bool:
    """
    Decide whether a failed PDF processing attempt is worth retrying.

    Retriable: timeouts (parser, embeddings, overall), network/transport errors,
    and HTTP 408/429/5xx from LlamaParse, Gemini or other HTTP calls.
    Not retriable: everything else — missing API key / parser, file not found,
    empty parse result, programming errors — because a retry would fail the same
    way.

    Walks the exception chain (``__cause__`` / ``__context__``): the pipeline
    wraps some timeouts in a friendlier ``ValueError`` (e.g. "PDF parsing
    timeout"), and auto-mode re-raises a Docling error ``from`` the LlamaParse
    error that triggered the fallback.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if _is_retriable_single(current):
            return True
        current = current.__cause__ or current.__context__
    return False
