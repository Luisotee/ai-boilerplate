"""LlamaParse credit check for knowledge-base (KB) PDFs.

A KB document is parsed by LlamaParse, which bills ``pages x credits per page``
of the configured tier. When the organization runs out, LlamaParse answers
``402 exceeded the maximum number of credits``. This module reads what is left
(live, from the LlamaCloud organization usage API) so a KB upload that would
not fit is refused, or held, *before* anything is parsed.

Design rules:

- **Fail-open.** Any error, odd response shape or missing key means "balance
  unknown": the check is skipped (logged once), never blocks a PDF. A real 402
  from LlamaParse stays the backstop.
- **KB documents only.** Chat (conversation-scoped) PDFs never call
  :func:`check_kb_credits`; they may spend credits the KB needs.
- **One pool.** The organization is shared by every bot on the host that uses
  the same key, so the balance is not this bot's alone.
- ``LLAMA_CREDITS_RESERVE`` is a floor KB uploads may not take the balance
  below: the last R credits stay for chat PDFs and sibling bots.
- **Only when LlamaParse is the parser that will run** (:func:`check_applies`):
  ``PDF_PARSER=docling``, or ``auto`` where Docling is installed to take over
  from a LlamaParse refusal, never refuse or hold a PDF.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from .config import settings
from .logger import logger
from .processing import _docling_available
from .runtime_config import runtime_config

# The llama-cloud SDK's default (US) endpoint: processing.py passes no base URL.
LLAMA_CLOUD_DEFAULT_BASE_URL = "https://api.cloud.llamaindex.ai"

# LlamaParse bills per page; credits per page by tier.
CREDITS_PER_PAGE: dict[str, int] = {
    "fast": 1,
    "cost_effective": 3,
    "agentic": 10,
    "agentic_plus": 45,
}

# The balance is cached for this long (with one call in flight at a time), so an
# upload burst or the dashboard overview never turns into a call per request.
BALANCE_CACHE_SECONDS = 60.0
# Short: an unreadable balance must never hold up an upload or the overview.
BALANCE_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class Balance:
    remaining: int
    resets_at: str | None = None  # earliest expiry of the credits left, ISO 8601


@dataclass(frozen=True)
class CreditVerdict:
    """Outcome of :func:`check_kb_credits`. ``ok`` is also True when unknown."""

    ok: bool
    needed: int | None
    remaining: int | None
    reserve: int
    message_pt: str | None = None  # why it was refused; None when ok
    detail_pt: str | None = None  # "precisa de N créditos, restam M (reserva R)"


def credits_per_page() -> int:
    return CREDITS_PER_PAGE[runtime_config.get("llamaparse_tier")]


def check_applies() -> bool:
    """True when a KB PDF will be parsed by LlamaParse with no fallback.

    ``llamaparse`` always; ``auto`` only without Docling (with it, a LlamaParse
    402 falls back to Docling, so refusing or holding the PDF would block a
    parse that works). ``docling``, or no ``LLAMA_CLOUD_API_KEY``: never.
    """
    if not settings.llama_cloud_api_key:
        return False
    choice = runtime_config.get("pdf_parser")
    return choice == "llamaparse" or (choice == "auto" and not _docling_available())


def count_pdf_pages(path: str | Path) -> int | None:
    """Page count read locally (no credits); None when the file is unreadable.

    An encrypted PDF whose pages cannot be walked counts as unreadable too.
    """
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError

    try:
        return len(PdfReader(str(path)).pages)
    except (PyPdfError, OSError, ValueError, KeyError, TypeError, RecursionError):
        logger.warning(f"[credits] Could not count the pages of {path}", exc_info=True)
        return None


# --- Reading the balance ---------------------------------------------------


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def parse_balance(payload: Any, *, now: datetime | None = None) -> Balance | None:
    """Credits left in an ``/organizations/{id}/usage`` response, or None.

    Sums ``remaining_balance`` over the items of every list under ``usage`` whose
    items carry that field (today ``active_free_credits_usage``; a paid pack list
    would be picked up too). Items already expired are skipped. None when no such
    list exists, so an unexpected shape never reads as "0 credits left".
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
        return None
    now = now or datetime.now(UTC)
    total = 0.0
    found = False
    earliest: datetime | None = None
    for items in payload["usage"].values():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            left = item.get("remaining_balance")
            if isinstance(left, bool) or not isinstance(left, int | float):
                continue
            expires = _parse_time(item.get("expires_at"))
            if expires is not None and expires <= now:
                continue
            found = True
            total += left
            if left > 0 and expires is not None and (earliest is None or expires < earliest):
                earliest = expires
    if not found:
        return None
    resets_at = earliest.isoformat().replace("+00:00", "Z") if earliest else None
    if resets_at is None:
        period = payload.get("plan")
        period = period.get("current_billing_period") if isinstance(period, dict) else None
        end = period.get("end_date") if isinstance(period, dict) else None
        resets_at = end if _parse_time(end) else None
    return Balance(remaining=int(total), resets_at=resets_at)


def _organization_id(payload: Any) -> str | None:
    items = payload.get("items") if isinstance(payload, dict) else payload
    if isinstance(items, list) and items and isinstance(items[0], dict):
        org_id = items[0].get("id")
        return org_id if isinstance(org_id, str) and org_id else None
    return None


_org_id: str | None = None
_cache: tuple[float, Balance | None] | None = None
_inflight: asyncio.Task[Balance | None] | None = None
_warned = False


def reset_cache() -> None:
    """Forget the cached balance and organization (tests, key changes)."""
    global _org_id, _cache, _inflight, _warned
    _org_id = _cache = _inflight = None
    _warned = False


def _warn_once(message: str) -> None:
    global _warned
    if not _warned:
        _warned = True
        logger.warning(f"[credits] {message}; the LlamaParse credit check is skipped (fail-open)")


async def _fetch_balance() -> Balance | None:
    global _org_id, _warned
    api_key = settings.llama_cloud_api_key
    if not api_key:
        return None
    try:
        async with httpx.AsyncClient(
            base_url=(settings.llama_cloud_base_url or LLAMA_CLOUD_DEFAULT_BASE_URL).rstrip("/"),
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=BALANCE_TIMEOUT_SECONDS,
        ) as http:
            if _org_id is None:
                resp = await http.get("/api/v1/organizations")
                resp.raise_for_status()
                _org_id = _organization_id(resp.json())
                if _org_id is None:
                    _warn_once("LlamaCloud returned no organization")
                    return None
            resp = await http.get(f"/api/v1/organizations/{_org_id}/usage")
            resp.raise_for_status()
            balance = parse_balance(resp.json())
    except (httpx.HTTPError, ValueError) as e:
        _org_id = None  # a stale id is re-resolved next time
        _warn_once(f"Could not read the LlamaCloud balance ({type(e).__name__}: {e})")
        return None
    if balance is None:
        _warn_once("The LlamaCloud usage response has no credit balance")
        return None
    _warned = False  # readable again: warn again if it breaks later
    return balance


async def read_balance() -> Balance | None:
    """Credits left in the LlamaCloud organization, cached; None when unknown."""
    global _cache, _inflight
    if _cache is not None and time.monotonic() - _cache[0] < BALANCE_CACHE_SECONDS:
        return _cache[1]
    if _inflight is None or _inflight.done():
        _inflight = asyncio.ensure_future(_fetch_balance())
    try:
        balance = await asyncio.shield(_inflight)
    except Exception:
        logger.warning("[credits] Unexpected error reading the balance", exc_info=True)
        balance = None
    _cache = (time.monotonic(), balance)
    return balance


# --- The check -------------------------------------------------------------


def _format_date(iso: str | None) -> str | None:
    parsed = _parse_time(iso)
    return parsed.strftime("%d/%m/%Y") if parsed else None


async def check_kb_credits(pages: int | None, *, already_needed: int = 0) -> CreditVerdict:
    """Would parsing ``pages`` pages of a KB PDF leave the reserve intact?

    ``already_needed`` is what jobs accepted earlier in the same batch or run
    will still spend (credits are billed with a delay, so the balance does not
    show them yet). Unknown pages or balance, or a parser that is not LlamaParse
    (:func:`check_applies`) → ``ok`` (fail-open).
    """
    reserve = max(0, int(runtime_config.get("llama_credits_reserve") or 0))
    if pages is None or not check_applies():
        return CreditVerdict(ok=True, needed=None, remaining=None, reserve=reserve)
    needed = pages * credits_per_page()
    balance = await read_balance()
    if balance is None:
        return CreditVerdict(ok=True, needed=needed, remaining=None, reserve=reserve)
    if balance.remaining - already_needed - needed >= reserve:
        return CreditVerdict(ok=True, needed=needed, remaining=balance.remaining, reserve=reserve)
    available = max(0, balance.remaining - already_needed)
    detail = f"precisa de {needed} créditos, restam {available} (reserva de {reserve})"
    date = _format_date(balance.resets_at)
    message = (
        f"Sem créditos do LlamaParse suficientes: este PDF {detail}. "
        "Tente de novo depois que os créditos forem repostos"
        + (f" (renovação ou vencimento em {date})." if date else ".")
    )
    return CreditVerdict(
        ok=False,
        needed=needed,
        remaining=available,
        reserve=reserve,
        message_pt=message,
        detail_pt=detail,
    )


async def credits_overview() -> dict[str, Any] | None:
    """The ``llama_credits`` field of ``GET /admin/overview``; None when unknown or
    when ``PDF_PARSER=docling`` (LlamaParse is not used)."""
    if not settings.llama_cloud_api_key or runtime_config.get("pdf_parser") == "docling":
        return None
    balance = await read_balance()
    if balance is None:
        return None
    return {
        "remaining": balance.remaining,
        "reserve": max(0, int(runtime_config.get("llama_credits_reserve") or 0)),
        "resets_at": balance.resets_at,
        "tier": runtime_config.get("llamaparse_tier"),
    }
