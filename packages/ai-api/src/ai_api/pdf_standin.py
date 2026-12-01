"""Stand-in PDF reader for chat PDFs: poppler's ``pdftotext`` / ``pdfinfo``.

A conversation-scoped (chat) PDF normally goes to LlamaParse. When LlamaParse
cannot or should not read it (too many pages or MB, or it is failing / out of
credits) ``processing.py`` reads it here instead: free, text layer only (no OCR,
tables come out as spaced text, not Markdown), and only the first pages. The
knowledge base never uses this module (``processing.py`` gates on
``document.is_conversation_scoped``).

The PDF is untrusted input, so the parser never runs in the worker's process:

- a child process (``pdfinfo`` / ``pdftotext``, no shell parsing of the path) under
  ``RLIMIT_AS`` and ``RLIMIT_CPU`` (set by ``ulimit`` in a tiny ``sh`` wrapper, so
  no ``preexec_fn`` runs in this threaded process), a wall-clock timeout and a cap
  on the stdout bytes read, so a hostile file can neither exhaust memory nor
  pipe an endless text into Python;
- one local parse at a time per worker (a lock), whatever
  ``KB_MAX_CONCURRENT_PROCESSING`` allows for the I/O-bound cloud parses.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from .logger import logger

# Child limits. Virtual memory, not resident: poppler maps its libraries, fonts
# and the file, so this is far above the ~20-70 MB it actually uses.
CHILD_MAX_VIRTUAL_MB = 384
CHILD_MAX_CPU_SECONDS = 20
# Wall-clock budget for one child (a blocked read on a slow disk, not CPU).
CHILD_TIMEOUT_SECONDS = 40.0
# pdfinfo prints a few KB; never read more.
PDFINFO_MAX_BYTES = 64 * 1024

# A text layer needs at least this much: fewer non-blank characters per page on
# average is a scan whatever the total, and fewer than SCAN_MIN_TOTAL_CHARS in
# all with under SCAN_MIN_CHARS_PER_PAGE a page is one too (a one-page note of
# 150 characters is real text, a 100-page file with 150 is not).
SCAN_MIN_CHARS_PER_PAGE_HARD = 10
SCAN_MIN_CHARS_PER_PAGE = 50
SCAN_MIN_TOTAL_CHARS = 200

# A block of text longer than this is split at a line break, so the chunker (it
# splits on blank lines) never gets a whole page as one oversized paragraph.
_MAX_BLOCK_CHARS = 1500

_PAGES_RE = re.compile(rb"^Pages:\s+(\d+)\s*$", re.MULTILINE)


class StandinError(Exception):
    """The local reader could not read the PDF (corrupt, encrypted, killed by a
    limit, binary missing). The caller falls back to its own error handling."""


class NoTextLayerError(StandinError):
    """The PDF has (almost) no selectable text: a scan or a photo of pages."""


@dataclass(frozen=True)
class StandinResult:
    pages: list[tuple[int, str]]  # (page number from 1, text), blank pages dropped
    total_pages: int | None  # pages in the file, when pdfinfo could say
    truncated: bool  # the file has more than was read (page or character cap)
    page_count: int  # pages actually read (the first ones)
    chars: int


_lock: asyncio.Lock | None = None
_lock_loop: asyncio.AbstractEventLoop | None = None


def _local_parse_lock() -> asyncio.Lock:
    """The one-at-a-time lock, made per event loop (a loop-bound lock would
    break the tests, which each run their own loop)."""
    global _lock, _lock_loop
    loop = asyncio.get_running_loop()
    if _lock is None or _lock_loop is not loop:
        _lock, _lock_loop = asyncio.Lock(), loop
    return _lock


def _wrapped(argv: list[str]) -> list[str]:
    """``argv`` run under ulimit -v (RLIMIT_AS) and -t (RLIMIT_CPU), exec'd so the
    limits belong to the parser itself. Arguments are passed as positionals,
    never interpolated into the script."""
    return [
        "/bin/sh",
        "-c",
        'ulimit -v "$1"; ulimit -t "$2"; shift 2; exec "$@"',
        "sh",
        str(CHILD_MAX_VIRTUAL_MB * 1024),
        str(CHILD_MAX_CPU_SECONDS),
        *argv,
    ]


async def _kill_and_reap(proc: asyncio.subprocess.Process) -> None:
    """Kill the child and wait for it. Its stdout is drained first: asyncio only
    reports the exit once the pipe reached EOF, and a paused reader with unread
    output never does (``wait()`` would hang)."""
    if proc.returncode is None:
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    assert proc.stdout is not None
    try:
        while await asyncio.wait_for(proc.stdout.read(65536), timeout=5):
            pass
    except TimeoutError:
        pass
    await proc.wait()


async def _run_capped(argv: list[str], *, max_bytes: int) -> tuple[bytes, bool, int | None]:
    """Run ``argv`` capped; returns (stdout, hit_the_byte_cap, exit code).

    Reads at most ``max_bytes`` of stdout: past it the child is killed and the
    flag is set (its exit code is then meaningless, returned as None).
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            *_wrapped(argv),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as e:
        raise StandinError(f"could not start {argv[0]}: {e}") from e

    async def read() -> tuple[bytes, bool]:
        assert proc.stdout is not None
        buf = bytearray()
        while len(buf) < max_bytes:
            block = await proc.stdout.read(min(65536, max_bytes - len(buf)))
            if not block:
                return bytes(buf), False
            buf += block
        # Cap reached: more output means truncated, none means it ended exactly here.
        return bytes(buf), bool(await proc.stdout.read(1))

    try:
        out, capped = await asyncio.wait_for(read(), timeout=CHILD_TIMEOUT_SECONDS)
        if capped:
            await _kill_and_reap(proc)
            return out, True, None
        await asyncio.wait_for(proc.wait(), timeout=CHILD_TIMEOUT_SECONDS)
    except TimeoutError as e:
        await _kill_and_reap(proc)
        raise StandinError(f"{argv[0]} timed out after {CHILD_TIMEOUT_SECONDS:.0f}s") from e
    except BaseException:
        # Cancelled (the document's processing timeout): never leave the child running.
        if proc.returncode is None:
            await _kill_and_reap(proc)
        raise
    return out, False, proc.returncode


async def pdf_page_count(path: str) -> int | None:
    """Pages in the PDF from ``pdfinfo``; None when it cannot tell (unreadable,
    encrypted, binary missing, killed). Never raises: the caller then decides
    without it."""
    async with _local_parse_lock():
        try:
            out, _, code = await _run_capped(
                ["pdfinfo", "-enc", "UTF-8", path], max_bytes=PDFINFO_MAX_BYTES
            )
        except StandinError:
            logger.warning(f"[standin] pdfinfo failed for {path}", exc_info=True)
            return None
    if code != 0:
        return None
    match = _PAGES_RE.search(out)
    return int(match.group(1)) if match else None


def _paragraphize(text: str) -> str:
    """Tidy one page of ``pdftotext -layout`` output for the chunker: trailing
    blanks and wide runs of spaces (column padding) shrunk, and a block of text
    with no blank line split every ~1500 characters at a line break."""
    lines = [re.sub(r" {3,}", "  ", line.rstrip()) for line in text.split("\n")]
    blocks: list[str] = []
    current: list[str] = []
    size = 0

    def flush() -> None:
        nonlocal current, size
        if current:
            blocks.append("\n".join(current))
        current, size = [], 0

    for line in lines:
        if not line.strip():
            flush()
            continue
        if size and size + len(line) > _MAX_BLOCK_CHARS:
            flush()
        current.append(line)
        size += len(line) + 1
    flush()
    return "\n\n".join(blocks)


def _non_blank(text: str) -> int:
    return sum(1 for c in text if not c.isspace())


def looks_scanned(pages: list[tuple[int, str]], pages_read: int) -> bool:
    """True when the pages read hold too little text to be a real text layer."""
    total = sum(_non_blank(text) for _, text in pages)
    per_page = total / max(1, pages_read)
    if per_page < SCAN_MIN_CHARS_PER_PAGE_HARD:
        return True
    return per_page < SCAN_MIN_CHARS_PER_PAGE and total < SCAN_MIN_TOTAL_CHARS


async def extract_text_pages(
    path: str,
    *,
    max_pages: int,
    max_chars: int,
    total_pages: int | None = None,
) -> StandinResult:
    """Text of the first ``max_pages`` pages, at most ``max_chars`` characters,
    cut at a page boundary (a page that would pass the cap is dropped, except a
    first page alone over it, which is cut), so a citation's page is exact.

    Raises:
        NoTextLayerError: a scan (see ``looks_scanned``).
        StandinError: anything else that stops the reader.
    """
    # 4 bytes per character is UTF-8's worst case; the extra pages' worth of
    # slack lets the page loop below, not the byte cap, decide the cut.
    max_bytes = (max_chars + 20_000) * 4
    async with _local_parse_lock():
        out, byte_capped, code = await _run_capped(
            [
                "pdftotext",
                "-layout",
                "-enc",
                "UTF-8",
                "-f",
                "1",
                "-l",
                str(max_pages),
                path,
                "-",
            ],
            max_bytes=max_bytes,
        )
    if not byte_capped and code != 0:
        raise StandinError(f"pdftotext exited with code {code}")

    raw_pages = out.decode("utf-8", errors="replace").split("\f")
    if raw_pages and not raw_pages[-1].strip():
        raw_pages.pop()  # the form feed pdftotext ends the last page with
    if byte_capped and len(raw_pages) > 1:
        raw_pages.pop()  # cut mid-page by the byte cap: never use a partial page

    kept: list[tuple[int, str]] = []
    chars = 0
    char_capped = False
    pages_read = 0
    for number, raw in enumerate(raw_pages, start=1):
        text = _paragraphize(raw)
        if chars + len(text) > max_chars:
            char_capped = True
            if not kept and text:
                text = text[:max_chars]  # one giant first text page: keep what fits
                pages_read, chars = number, len(text)
                kept.append((number, text))
            break
        pages_read = number
        chars += len(text)
        if text.strip():
            kept.append((number, text))

    if looks_scanned(kept, pages_read):
        raise NoTextLayerError("the PDF has no selectable text (a scan)")

    truncated = (
        byte_capped
        or char_capped
        or (total_pages is not None and pages_read < total_pages)
        or (total_pages is None and len(raw_pages) >= max_pages)
    )
    return StandinResult(
        pages=kept,
        total_pages=total_pages,
        truncated=truncated,
        page_count=pages_read,
        chars=chars,
    )
