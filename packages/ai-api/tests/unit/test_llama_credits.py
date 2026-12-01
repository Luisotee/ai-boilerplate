"""Tests for llama_credits.py: tier rates, the credit rule, balance parsing and reading."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from ai_api import llama_credits
from ai_api.config import settings
from ai_api.llama_credits import (
    CREDITS_PER_PAGE,
    Balance,
    check_kb_credits,
    count_pdf_pages,
    credits_overview,
    parse_balance,
    read_balance,
)

# The real fetcher: conftest replaces ``llama_credits._fetch_balance`` for every test.
REAL_FETCH = llama_credits._fetch_balance

NOW = datetime(2026, 12, 1, tzinfo=UTC)


def _usage(*grants, **extra):
    return {
        "plan": {"current_billing_period": {"end_date": "2027-01-01T00:00:00Z"}},
        "usage": {"active_free_credits_usage": list(grants), **extra},
    }


def _grant(left, expires="2026-12-25T15:00:00Z"):
    return {
        "grant_name": "free",
        "starting_balance": 10000,
        "remaining_balance": left,
        "expires_at": expires,
    }


@pytest.fixture
def balance(monkeypatch):
    """Set the balance ``read_balance`` sees (None = unknown)."""

    def _set(remaining, resets_at=None):
        value = None if remaining is None else Balance(remaining, resets_at)
        monkeypatch.setattr(llama_credits, "_fetch_balance", AsyncMock(return_value=value))
        llama_credits.reset_cache()

    return _set


@pytest.fixture
def reserve(llamaparse_parser):
    """LlamaParse runs (key set, ``PDF_PARSER=llamaparse``); sets the reserve."""

    def _set(value):
        llamaparse_parser["llama_credits_reserve"] = value

    return _set


class TestRates:
    def test_rate_table(self):
        assert CREDITS_PER_PAGE == {
            "fast": 1,
            "cost_effective": 3,
            "agentic": 10,
            "agentic_plus": 45,
        }

    def test_default_tier_is_cost_effective(self):
        assert settings.llamaparse_tier == "cost_effective"
        assert llama_credits.credits_per_page() == 3


class TestCheckKbCredits:
    async def test_fits_exactly_up_to_the_reserve(self, balance, reserve):
        balance(130)
        reserve(100)
        assert (await check_kb_credits(10)).ok  # 30 needed, 130 - 30 == 100
        assert not (await check_kb_credits(11)).ok  # 33 needed, 97 < 100

    async def test_refusal_reports_the_numbers_in_portuguese(self, balance, reserve):
        balance(50, "2026-12-25T15:00:00Z")
        reserve(10)
        verdict = await check_kb_credits(20)
        assert (verdict.ok, verdict.needed, verdict.remaining, verdict.reserve) == (
            False,
            60,
            50,
            10,
        )
        assert "precisa de 60 créditos, restam 50 (reserva de 10)" in verdict.message_pt
        assert "25/12/2026" in verdict.message_pt

    async def test_refusal_without_a_known_date(self, balance, reserve):
        balance(0)
        verdict = await check_kb_credits(1)
        assert not verdict.ok and "renovação" not in verdict.message_pt

    async def test_already_needed_counts_against_the_balance(self, balance, reserve):
        balance(100)
        assert (await check_kb_credits(10)).ok  # 30 of 100
        verdict = await check_kb_credits(10, already_needed=75)  # 75 + 30 > 100
        assert not verdict.ok and verdict.remaining == 25

    async def test_unknown_balance_is_fail_open(self, balance, reserve):
        balance(None)
        verdict = await check_kb_credits(10_000)
        assert verdict.ok and verdict.remaining is None and verdict.needed == 30_000

    async def test_unknown_pages_is_fail_open(self, balance, reserve):
        balance(0)
        verdict = await check_kb_credits(None)
        assert verdict.ok and verdict.needed is None

    async def test_tier_sets_the_rate(self, balance, reserve, llamaparse_parser):
        balance(100)
        llamaparse_parser["llamaparse_tier"] = "agentic"
        assert (await check_kb_credits(10)).ok  # 100 credits needed
        assert not (await check_kb_credits(11)).ok


class TestParseBalance:
    def test_free_grant(self):
        assert parse_balance(_usage(_grant(7516)), now=NOW) == Balance(7516, "2026-12-25T15:00:00Z")

    def test_sums_every_list_with_a_remaining_balance(self):
        payload = _usage(_grant(100), paid_packs=[{"remaining_balance": 400.0}], other=[{"x": 1}])
        assert parse_balance(payload, now=NOW).remaining == 500

    def test_expired_grants_are_skipped(self):
        payload = _usage(_grant(900, "2026-11-01T00:00:00Z"), _grant(100))
        assert parse_balance(payload, now=NOW).remaining == 100

    def test_reset_falls_back_to_the_billing_period(self):
        payload = _usage({"remaining_balance": 5})
        assert parse_balance(payload, now=NOW) == Balance(5, "2027-01-01T00:00:00Z")

    def test_zero_left_is_a_balance_not_unknown(self):
        assert parse_balance(_usage(_grant(0)), now=NOW).remaining == 0

    @pytest.mark.parametrize(
        "payload",
        [
            None,
            [],
            {},
            {"usage": []},
            {"usage": {}},
            {"usage": {"active_free_credits_usage": []}},
            {"usage": {"active_free_credits_usage": [{"grant_name": "x"}]}},
            {"usage": {"active_free_credits_usage": [{"remaining_balance": "100"}]}},
            {"usage": {"active_free_credits_usage": [{"remaining_balance": True}]}},
        ],
    )
    def test_odd_shapes_are_unknown(self, payload):
        assert parse_balance(payload, now=NOW) is None


def _http_mock(routes):
    """Patch ``httpx.AsyncClient`` so GETs answer from ``routes`` ({path: response})."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("authorization")))
        answer = routes[request.url.path]
        if isinstance(answer, Exception):
            raise answer
        return answer

    transport = httpx.MockTransport(handler)
    real = httpx.AsyncClient

    def factory(**kwargs):
        return real(transport=transport, **kwargs)

    return patch.object(llama_credits.httpx, "AsyncClient", factory), calls


class TestFetchBalance:
    @pytest.fixture(autouse=True)
    def _key(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-secret")

    async def test_reads_the_organization_usage(self):
        routes = {
            "/api/v1/organizations": httpx.Response(200, json=[{"id": "org-1"}]),
            "/api/v1/organizations/org-1/usage": httpx.Response(200, json=_usage(_grant(7516))),
        }
        patcher, calls = _http_mock(routes)
        with patcher:
            balance = await REAL_FETCH()
        assert balance.remaining == 7516
        assert calls[0] == ("/api/v1/organizations", "Bearer llx-secret")

    async def test_organization_is_resolved_once(self):
        routes = {
            "/api/v1/organizations": httpx.Response(200, json=[{"id": "org-1"}]),
            "/api/v1/organizations/org-1/usage": httpx.Response(200, json=_usage(_grant(1))),
        }
        patcher, calls = _http_mock(routes)
        with patcher:
            await REAL_FETCH()
            await REAL_FETCH()
        assert [c[0] for c in calls].count("/api/v1/organizations") == 1

    @pytest.mark.parametrize(
        "routes",
        [
            {"/api/v1/organizations": httpx.Response(401, json={"detail": "no"})},
            {"/api/v1/organizations": httpx.Response(200, json=[])},
            {"/api/v1/organizations": httpx.Response(200, text="<html>")},
            {"/api/v1/organizations": httpx.ConnectError("down")},
            {
                "/api/v1/organizations": httpx.Response(200, json=[{"id": "o"}]),
                "/api/v1/organizations/o/usage": httpx.Response(500),
            },
            {
                "/api/v1/organizations": httpx.Response(200, json=[{"id": "o"}]),
                "/api/v1/organizations/o/usage": httpx.Response(200, json={"usage": {}}),
            },
        ],
    )
    async def test_any_failure_reads_as_unknown(self, routes):
        patcher, _ = _http_mock(routes)
        with patcher:
            assert await REAL_FETCH() is None

    async def test_no_key_makes_no_call(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        patcher, calls = _http_mock({})
        with patcher:
            assert await REAL_FETCH() is None
        assert calls == []


class TestReadBalance:
    async def test_cached_for_a_minute(self, monkeypatch):
        fetch = AsyncMock(return_value=Balance(10))
        monkeypatch.setattr(llama_credits, "_fetch_balance", fetch)
        llama_credits.reset_cache()
        assert (await read_balance()).remaining == 10
        assert (await read_balance()).remaining == 10
        assert fetch.await_count == 1

    async def test_unknown_is_cached_too(self, monkeypatch):
        fetch = AsyncMock(return_value=None)
        monkeypatch.setattr(llama_credits, "_fetch_balance", fetch)
        llama_credits.reset_cache()
        await read_balance()
        await read_balance()
        assert fetch.await_count == 1

    async def test_concurrent_reads_share_one_call(self, monkeypatch):
        import asyncio

        async def slow():
            await asyncio.sleep(0.01)
            return Balance(7)

        fetch = AsyncMock(side_effect=slow)
        monkeypatch.setattr(llama_credits, "_fetch_balance", fetch)
        llama_credits.reset_cache()
        results = await asyncio.gather(*(read_balance() for _ in range(5)))
        assert {r.remaining for r in results} == {7}
        assert fetch.await_count == 1

    async def test_unexpected_error_is_unknown(self, monkeypatch):
        monkeypatch.setattr(llama_credits, "_fetch_balance", AsyncMock(side_effect=RuntimeError))
        llama_credits.reset_cache()
        assert await read_balance() is None


class TestCreditsOverview:
    async def test_shape(self, balance, reserve):
        balance(7516, "2026-12-25T15:00:00Z")
        reserve(500)
        assert await credits_overview() == {
            "remaining": 7516,
            "reserve": 500,
            "resets_at": "2026-12-25T15:00:00Z",
            "tier": "cost_effective",
        }

    async def test_none_when_unknown_or_unconfigured(self, balance, llamaparse_parser, monkeypatch):
        balance(None)
        assert await credits_overview() is None
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        balance(10)
        assert await credits_overview() is None

    async def test_none_when_the_parser_is_docling(self, balance, llamaparse_parser):
        balance(10)
        llamaparse_parser["pdf_parser"] = "docling"
        assert await credits_overview() is None

    async def test_shown_in_auto_mode_even_with_docling(self, balance, llamaparse_parser):
        balance(10)
        llamaparse_parser["pdf_parser"] = "auto"
        assert (await credits_overview())["remaining"] == 10


class TestCountPdfPages:
    def test_counts_pages(self, tmp_path):
        from pypdf import PdfWriter

        writer = PdfWriter()
        for _ in range(3):
            writer.add_blank_page(width=72, height=72)
        path = tmp_path / "a.pdf"
        with open(path, "wb") as f:
            writer.write(f)
        assert count_pdf_pages(path) == 3

    def test_unreadable_is_none(self, tmp_path):
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"not a pdf")
        assert count_pdf_pages(bad) is None
        assert count_pdf_pages(tmp_path / "missing.pdf") is None


class TestCheckApplies:
    """The check runs only where a LlamaParse refusal has no Docling fallback."""

    @pytest.mark.parametrize(
        ("parser", "docling", "expected"),
        [
            ("llamaparse", True, True),
            ("llamaparse", False, True),
            ("auto", False, True),
            ("auto", True, False),  # a 402 falls back to Docling
            ("docling", False, False),
            ("docling", True, False),
        ],
    )
    def test_by_parser(self, llamaparse_parser, monkeypatch, parser, docling, expected):
        llamaparse_parser["pdf_parser"] = parser
        monkeypatch.setattr(llama_credits, "_docling_available", lambda: docling)
        assert llama_credits.check_applies() is expected

    def test_never_without_a_key(self, llamaparse_parser, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        assert llama_credits.check_applies() is False

    async def test_a_refusal_is_skipped_when_it_does_not_apply(
        self, balance, llamaparse_parser, monkeypatch
    ):
        balance(0)
        llamaparse_parser["pdf_parser"] = "auto"
        monkeypatch.setattr(llama_credits, "_docling_available", lambda: True)
        verdict = await check_kb_credits(100)
        assert verdict.ok and verdict.remaining is None
