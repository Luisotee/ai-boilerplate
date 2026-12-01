"""Tests for the PDF parser dispatcher, LlamaParse/Docling adapters, and chunker."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import llama_cloud
import pytest
import tiktoken
from pydantic import ValidationError

from ai_api import processing
from ai_api.config import Settings, settings
from ai_api.pdf_standin import NoTextLayerError, StandinError, StandinResult
from ai_api.processing import (
    ParsedChunk,
    ScannedPDFError,
    _chunk_pages_tiktoken,
    _generate_and_store_embeddings,
    _parse_pdf,
    _parse_pdf_with_docling,
    _parse_pdf_with_llamaparse,
    document_title,
    embedding_text,
    is_retriable_error,
    process_pdf_document,
)


def _make_success_page(page_number: int, markdown: str | None) -> MagicMock:
    """Build a mock of `MarkdownPageMarkdownResultPage` (success=True)."""
    return MagicMock(markdown=markdown, page_number=page_number, success=True)


def _make_failed_page(page_number: int, error: str = "ocr failure") -> MagicMock:
    """Build a mock of `MarkdownPageFailedMarkdownPage` — no `.markdown` attribute."""
    page = MagicMock(page_number=page_number, success=False, error=error)
    # `MarkdownPageFailedMarkdownPage` has no `markdown` field. Auto-created
    # MagicMock attrs would lie; force AttributeError on access to match reality.
    del page.markdown
    return page


def _mock_llama_client_cls(pages_text: list[str | None]) -> MagicMock:
    """Build a fake `llama_cloud.AsyncLlamaCloud` class — each item is one success page."""
    page_mocks = [_make_success_page(i + 1, t) for i, t in enumerate(pages_text)]
    return _mock_llama_client_cls_with_pages(page_mocks)


def _mock_llama_client_cls_with_pages(page_mocks: list[MagicMock]) -> MagicMock:
    """Build a fake `AsyncLlamaCloud` class with explicit page objects."""
    result = MagicMock()
    result.markdown.pages = page_mocks

    file_obj = MagicMock(id="fake-file-id")

    instance = MagicMock()
    instance.files.create = AsyncMock(return_value=file_obj)
    instance.files.delete = AsyncMock(return_value=None)
    instance.parsing.parse = AsyncMock(return_value=result)
    instance.__aenter__ = AsyncMock(return_value=instance)
    instance.__aexit__ = AsyncMock(return_value=None)

    cls = MagicMock(return_value=instance)
    cls._instance = instance  # for assertion access
    return cls


def _patch_llama_module(cls: MagicMock):
    """Patch sys.modules so `from llama_cloud import AsyncLlamaCloud` finds our mock."""
    return patch.dict("sys.modules", {"llama_cloud": MagicMock(AsyncLlamaCloud=cls)})


def _mock_docling_module(*, page_count: int, per_page_supported: bool = True) -> MagicMock:
    """Build a fake `docling.document_converter` module with a controllable converter."""
    doc = MagicMock()

    if per_page_supported:
        doc.export_to_markdown = MagicMock(
            side_effect=lambda page_no=None: (
                f"page {page_no}" if page_no is not None else "WHOLE DOC"
            )
        )
    else:
        # Older docling: page_no kwarg unsupported, no-arg export returns whole doc.
        def _export(*args, **kwargs):
            if "page_no" in kwargs:
                raise TypeError("export_to_markdown() got an unexpected keyword 'page_no'")
            return "WHOLE DOC"

        doc.export_to_markdown = MagicMock(side_effect=_export)

    result = MagicMock()
    result.document = doc
    result.input.page_count = page_count

    converter = MagicMock()
    converter.convert = MagicMock(return_value=result)

    converter_cls = MagicMock(return_value=converter)
    return MagicMock(DocumentConverter=converter_cls)


class TestLlamaParseAdapter:
    @pytest.mark.asyncio
    async def test_parses_pages(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["page one", "page two", "page three"])
        with _patch_llama_module(cls):
            pages = await _parse_pdf_with_llamaparse("fake.pdf")
        assert pages == [(1, "page one"), (2, "page two"), (3, "page three")]

    @pytest.mark.asyncio
    async def test_honours_tier_config(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        monkeypatch.setattr(settings, "llamaparse_tier", "agentic")
        cls = _mock_llama_client_cls(["only page"])
        with _patch_llama_module(cls):
            await _parse_pdf_with_llamaparse("fake.pdf")
        call_kwargs = cls._instance.parsing.parse.await_args.kwargs
        assert call_kwargs["tier"] == "agentic"
        assert call_kwargs["version"] == "latest"
        assert call_kwargs["expand"] == ["markdown"]

    @pytest.mark.asyncio
    async def test_raises_without_api_key(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        with pytest.raises(ValueError, match="LLAMA_CLOUD_API_KEY not configured"):
            await _parse_pdf_with_llamaparse("fake.pdf")

    @pytest.mark.asyncio
    async def test_client_closed_on_success(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        with _patch_llama_module(cls):
            await _parse_pdf_with_llamaparse("fake.pdf")
        cls._instance.__aenter__.assert_awaited_once()
        cls._instance.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_client_closed_on_error(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        cls._instance.parsing.parse = AsyncMock(side_effect=httpx.ConnectError("boom"))
        with _patch_llama_module(cls), pytest.raises(httpx.ConnectError):
            await _parse_pdf_with_llamaparse("fake.pdf")
        cls._instance.__aexit__.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_result_raises(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        cls._instance.parsing.parse.return_value.markdown = None
        with _patch_llama_module(cls), pytest.raises(ValueError, match="empty result"):
            await _parse_pdf_with_llamaparse("fake.pdf")

    @pytest.mark.asyncio
    async def test_skips_none_page_markdown_with_warning(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["page 1", None, "page 3"])
        with _patch_llama_module(cls), caplog.at_level("WARNING", logger="ai-api"):
            pages = await _parse_pdf_with_llamaparse("fake.pdf")
        assert pages == [(1, "page 1"), (3, "page 3")]
        assert any("None markdown for 1 page" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_uses_sdk_page_number_when_sparse(self, monkeypatch):
        """Use `page.page_number` from the SDK, not enumerate — pages may be sparse."""
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        # Simulate pages 2, 5, 7 — SDK could legitimately return non-contiguous indices.
        page_mocks = [
            _make_success_page(2, "second"),
            _make_success_page(5, "fifth"),
            _make_success_page(7, "seventh"),
        ]
        cls = _mock_llama_client_cls_with_pages(page_mocks)
        with _patch_llama_module(cls):
            pages = await _parse_pdf_with_llamaparse("fake.pdf")
        assert pages == [(2, "second"), (5, "fifth"), (7, "seventh")]

    @pytest.mark.asyncio
    async def test_skips_failed_pages_without_crashing(self, monkeypatch, caplog):
        """MarkdownPageFailedMarkdownPage has no .markdown attr — must not AttributeError."""
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        page_mocks = [
            _make_success_page(1, "first"),
            _make_failed_page(2, error="bad OCR"),
            _make_success_page(3, "third"),
        ]
        cls = _mock_llama_client_cls_with_pages(page_mocks)
        with _patch_llama_module(cls), caplog.at_level("WARNING", logger="ai-api"):
            pages = await _parse_pdf_with_llamaparse("fake.pdf")
        assert pages == [(1, "first"), (3, "third")]
        assert any("failed page 2" in r.message for r in caplog.records)
        assert any("bad OCR" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_deletes_uploaded_file_on_success(self, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        with _patch_llama_module(cls):
            await _parse_pdf_with_llamaparse("fake.pdf")
        cls._instance.files.delete.assert_awaited_once_with("fake-file-id")

    @pytest.mark.asyncio
    async def test_deletes_uploaded_file_on_parse_error(self, monkeypatch):
        """Even if parse fails, we must still clean up the uploaded file."""
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        cls._instance.parsing.parse = AsyncMock(side_effect=httpx.ConnectError("boom"))
        with _patch_llama_module(cls), pytest.raises(httpx.ConnectError):
            await _parse_pdf_with_llamaparse("fake.pdf")
        cls._instance.files.delete.assert_awaited_once_with("fake-file-id")

    @pytest.mark.asyncio
    async def test_delete_failure_is_logged_not_raised(self, monkeypatch, caplog):
        """A failed cleanup must not mask the successful parse result."""
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        cls = _mock_llama_client_cls(["only"])
        cls._instance.files.delete = AsyncMock(side_effect=RuntimeError("delete failed"))
        with _patch_llama_module(cls), caplog.at_level("WARNING", logger="ai-api"):
            pages = await _parse_pdf_with_llamaparse("fake.pdf")
        assert pages == [(1, "only")]
        assert any("Failed to delete uploaded LlamaCloud file" in r.message for r in caplog.records)


class TestDoclingAdapter:
    @pytest.mark.asyncio
    async def test_raises_without_extra(self, monkeypatch):
        monkeypatch.setattr(processing, "_docling_available", lambda: False)
        with pytest.raises(RuntimeError, match="Docling is not installed"):
            await _parse_pdf_with_docling("fake.pdf")

    @pytest.mark.asyncio
    async def test_extracts_pages_when_supported(self, monkeypatch):
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        mod = _mock_docling_module(page_count=3, per_page_supported=True)
        with patch.dict("sys.modules", {"docling.document_converter": mod}):
            pages = await _parse_pdf_with_docling("fake.pdf")
        assert pages == [(1, "page 1"), (2, "page 2"), (3, "page 3")]

    @pytest.mark.asyncio
    async def test_logs_warning_on_typeerror(self, monkeypatch, caplog):
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        mod = _mock_docling_module(page_count=5, per_page_supported=False)
        with (
            patch.dict("sys.modules", {"docling.document_converter": mod}),
            caplog.at_level("WARNING", logger="ai-api"),
        ):
            pages = await _parse_pdf_with_docling("fake.pdf")
        assert pages == [(1, "WHOLE DOC")]
        assert any("lacks per-page export" in r.message for r in caplog.records)


class TestParsePdfDispatcher:
    @pytest.mark.asyncio
    async def test_auto_prefers_llamaparse_when_key_set(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock(return_value=[(1, "from llamaparse")])
        docling_mock = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        pages, metadata = await _parse_pdf("fake.pdf")

        assert pages == [(1, "from llamaparse")]
        assert metadata["parser"] == "llamaparse"
        llama_mock.assert_awaited_once()
        docling_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_falls_back_on_recoverable_llamaparse_error(self, monkeypatch, caplog):
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock(side_effect=httpx.ConnectError("llamaparse 500"))
        docling_mock = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        with caplog.at_level("WARNING", logger="ai-api"):
            pages, metadata = await _parse_pdf("fake.pdf")

        assert pages == [(1, "from docling")]
        assert metadata["parser"] == "docling"
        llama_mock.assert_awaited_once()
        docling_mock.assert_awaited_once()
        # The fallback warning must include the LlamaParse traceback (exc_info=True).
        warning_records = [r for r in caplog.records if "falling back to Docling" in r.message]
        assert warning_records
        assert warning_records[0].exc_info is not None

    @pytest.mark.asyncio
    async def test_auto_does_not_recover_from_programming_errors(self, monkeypatch):
        """TypeError/AttributeError from SDK drift must propagate, not silently fall back."""
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock(side_effect=TypeError("attribute renamed"))
        docling_mock = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        with pytest.raises(TypeError, match="attribute renamed"):
            await _parse_pdf("fake.pdf")
        docling_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auto_chains_docling_failure_from_llamaparse(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_err = httpx.ConnectError("llamaparse down")
        llama_mock = AsyncMock(side_effect=llama_err)
        docling_mock = AsyncMock(side_effect=RuntimeError("docling died"))
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        with pytest.raises(RuntimeError, match="docling died") as excinfo:
            await _parse_pdf("fake.pdf")
        assert excinfo.value.__cause__ is llama_err

    @pytest.mark.asyncio
    async def test_auto_no_fallback_without_docling_extra(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock(side_effect=httpx.ConnectError("llamaparse down"))
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: False)

        with pytest.raises(httpx.ConnectError, match="llamaparse down"):
            await _parse_pdf("fake.pdf")

    @pytest.mark.asyncio
    async def test_auto_uses_docling_when_no_key(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        llama_mock = AsyncMock()
        docling_mock = AsyncMock(return_value=[(1, "docling page")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        pages, metadata = await _parse_pdf("fake.pdf")

        assert metadata["parser"] == "docling"
        llama_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_docling_only_mode_ignores_llamaparse(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "docling")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock()
        docling_mock = AsyncMock(return_value=[(1, "docling page")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)

        pages, metadata = await _parse_pdf("fake.pdf")

        assert metadata["parser"] == "docling"
        llama_mock.assert_not_awaited()
        docling_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_llamaparse_only_mode_no_fallback(self, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "llamaparse")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        llama_mock = AsyncMock(side_effect=httpx.ConnectError("network down"))
        docling_mock = AsyncMock()
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        with pytest.raises(httpx.ConnectError, match="network down"):
            await _parse_pdf("fake.pdf")

        docling_mock.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_llamaparse_inner_timeout_triggers_fallback_in_auto(self, monkeypatch):
        """The llamaparse_timeout_seconds wrapper must actually fire and trigger fallback."""
        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        monkeypatch.setattr(settings, "llamaparse_timeout_seconds", 0.01)

        async def _slow_llama(_path: str):
            await asyncio.sleep(1)
            return [(1, "never reached")]

        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", _slow_llama)
        docling_mock = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        pages, metadata = await _parse_pdf("fake.pdf")
        assert metadata["parser"] == "docling"
        docling_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auto_falls_back_on_llama_api_error(self, monkeypatch):
        """APIError from the real SDK must be recoverable — locks in the import at module load."""
        from llama_cloud import APIConnectionError

        monkeypatch.setattr(settings, "pdf_parser", "auto")
        monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
        # APIConnectionError is an APIError subclass; constructs with just a request.
        fake_req = httpx.Request("POST", "https://api.cloud.llamaindex.ai/parse")
        llama_mock = AsyncMock(side_effect=APIConnectionError(request=fake_req))
        docling_mock = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama_mock)
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling_mock)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)

        pages, metadata = await _parse_pdf("fake.pdf")

        assert pages == [(1, "from docling")]
        assert metadata["parser"] == "docling"
        docling_mock.assert_awaited_once()


class TestChunkPagesTiktoken:
    @pytest.fixture
    def encoder(self) -> "tiktoken.Encoding":
        return tiktoken.get_encoding("cl100k_base")

    def test_short_page_stays_one_chunk(self, encoder):
        pages = [(1, "Hello world, this is a short page.")]
        chunks = _chunk_pages_tiktoken(pages, max_tokens=512, encoder=encoder)
        assert len(chunks) == 1
        assert chunks[0].page_numbers == [1]
        assert chunks[0].token_count > 0

    def test_respects_max_tokens(self, encoder):
        long_text = ("the quick brown fox jumps over the lazy dog\n\n" * 400).strip()
        pages = [(1, long_text)]
        chunks = _chunk_pages_tiktoken(pages, max_tokens=512, encoder=encoder)
        assert len(chunks) >= 3
        for c in chunks:
            assert c.token_count <= 512
            assert c.page_numbers == [1]

    def test_extracts_headings(self, encoder):
        md = "# Main Title\n\nSome intro text.\n\n## Section One\n\nBody of section one."
        chunks = _chunk_pages_tiktoken([(3, md)], max_tokens=512, encoder=encoder)
        assert len(chunks) == 1
        assert "Main Title" in chunks[0].headings
        assert "Section One" in chunks[0].headings
        assert chunks[0].page_numbers == [3]

    def test_heading_regex_ignores_fenced_code(self, encoder):
        """`#` lines inside ``` fences must not be captured as headings."""
        md = (
            "# Real Heading\n\n"
            "Intro paragraph.\n\n"
            "```python\n"
            "# not-a-heading python comment\n"
            "## also-not-a-heading\n"
            "def foo():\n"
            "    pass\n"
            "```\n\n"
            "## Another Real Heading\n\n"
            "Body text."
        )
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=512, encoder=encoder)
        assert len(chunks) == 1
        headings = chunks[0].headings
        assert "Real Heading" in headings
        assert "Another Real Heading" in headings
        assert all("not-a-heading" not in h for h in headings)

    def test_skips_empty_pages(self, encoder):
        chunks = _chunk_pages_tiktoken(
            [(1, ""), (2, "   \n\n  "), (3, "real content")],
            max_tokens=512,
            encoder=encoder,
        )
        assert len(chunks) == 1
        assert chunks[0].page_numbers == [3]

    def test_preserves_page_order(self, encoder):
        pages = [(1, "first"), (2, "second"), (3, "third")]
        chunks = _chunk_pages_tiktoken(pages, max_tokens=512, encoder=encoder)
        assert [c.page_numbers[0] for c in chunks] == [1, 2, 3]

    def test_packs_short_paragraphs(self, encoder):
        """Many short paragraphs that fit inside max_tokens should pack into one chunk."""
        md = "\n\n".join(f"paragraph {i}" for i in range(20))
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=512, encoder=encoder)
        assert len(chunks) == 1
        assert "paragraph 0" in chunks[0].text
        assert "paragraph 19" in chunks[0].text

    def test_packs_then_splits_on_overflow(self, encoder):
        """Paragraphs are packed greedily and a new chunk starts when adding would overflow."""
        # Each paragraph ~10 tokens. With max_tokens=20 we fit ~2 paragraphs per chunk.
        paragraphs = [f"this is paragraph number {i} with extra words" for i in range(6)]
        md = "\n\n".join(paragraphs)
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=20, encoder=encoder)
        assert len(chunks) >= 2
        for c in chunks:
            assert c.token_count <= 20

    def test_does_not_split_mid_codepoint(self, encoder):
        """Multi-byte UTF-8 must not surface as U+FFFD when an oversized paragraph is windowed."""
        # Build a paragraph (no blank lines) of accented Portuguese characters so the
        # entire thing is one paragraph that exceeds max_tokens and triggers the
        # token-window fallback.
        para = "ação coração não é só português também ção ção ção ção. " * 30
        chunks = _chunk_pages_tiktoken([(1, para)], max_tokens=20, encoder=encoder)
        assert len(chunks) > 1
        for c in chunks:
            assert "\ufffd" not in c.text


class TestParsedChunk:
    def test_defaults(self):
        c = ParsedChunk(text="hello", token_count=1)
        assert c.page_numbers == []
        assert c.headings == []
        assert c.doc_item_count == 0


class TestSettingsValidation:
    def test_rejects_inverted_timeouts(self, monkeypatch):
        monkeypatch.setenv("LLAMAPARSE_TIMEOUT_SECONDS", "400")
        monkeypatch.setenv("KB_PROCESSING_TIMEOUT_SECONDS", "300")
        with pytest.raises(ValidationError, match="strictly less than"):
            Settings()

    def test_legacy_kb_docling_timeout_env_still_works(self, monkeypatch, caplog):
        monkeypatch.setenv("KB_DOCLING_TIMEOUT_SECONDS", "99")
        monkeypatch.delenv("KB_PARSE_TIMEOUT_SECONDS", raising=False)
        with caplog.at_level("WARNING", logger="ai-api"):
            s = Settings()
        assert s.kb_parse_timeout_seconds == 99
        assert any("KB_DOCLING_TIMEOUT_SECONDS is deprecated" in r.message for r in caplog.records)

    def test_default_timeouts_are_consistent(self):
        """The default values shipped in config.py must satisfy the ordering invariant."""
        s = Settings()
        assert s.llamaparse_timeout_seconds < s.kb_processing_timeout_seconds


def _build_session_mock(document, chunks_after: int = 0) -> MagicMock:
    """Return a MagicMock SQLAlchemy session whose .query() returns the given doc / count."""
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = document
    session.query.return_value.filter_by.return_value.count.return_value = chunks_after
    return session


class TestProcessPdfDocumentIntegration:
    """End-to-end coverage of the public `process_pdf_document` orchestrator."""

    @pytest.fixture
    def fake_doc(self):
        doc = MagicMock()
        doc.original_filename = "test.pdf"
        doc.doc_metadata = None
        doc.status = None
        doc.error_message = None
        doc.chunk_count = 0
        return doc

    @pytest.mark.asyncio
    async def test_marks_failed_when_zero_chunks_stored(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=0)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(
            processing,
            "_parse_pdf",
            AsyncMock(return_value=([(1, "hello world")], {"parser": "llamaparse"})),
        )
        embedder = MagicMock()
        embedder.generate = AsyncMock(return_value=None)  # always fails
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)

        await process_pdf_document("doc-id", str(pdf))

        # First branch: stored_count == 0 → status "failed", with a reason recorded
        # (GET /knowledge-base/status would otherwise show error_message: null).
        assert fake_doc.status == "failed"
        assert "embedded" in (fake_doc.error_message or "")

    @pytest.mark.asyncio
    async def test_marks_partial_on_some_embedding_failures(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=2)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        # Three short pages → three single-paragraph chunks.
        monkeypatch.setattr(
            processing,
            "_parse_pdf",
            AsyncMock(
                return_value=(
                    [(1, "alpha"), (2, "beta"), (3, "gamma")],
                    {"parser": "llamaparse"},
                )
            ),
        )
        embedder = MagicMock()
        # First two succeed, third returns None (skip).
        embedder.generate = AsyncMock(side_effect=[[0.1] * 8, [0.1] * 8, None])
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)

        await process_pdf_document("doc-id", str(pdf))

        assert fake_doc.status == "partial"
        assert fake_doc.doc_metadata is not None
        assert fake_doc.doc_metadata.get("processing_errors", {}).get("chunks_skipped") == 1

    @pytest.mark.asyncio
    async def test_marks_failed_on_outer_timeout(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=0)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(settings, "kb_processing_timeout_seconds", 0.05)

        async def _slow_parse(_path: str, **_kwargs):
            await asyncio.sleep(1)
            return [], {"parser": "llamaparse"}

        monkeypatch.setattr(processing, "_parse_pdf", _slow_parse)

        await process_pdf_document("doc-id", str(pdf))

        assert fake_doc.status == "failed"
        assert "timeout" in (fake_doc.error_message or "").lower()


class TestProcessPdfDocumentRetrySupport:
    """Behaviour the PDF stream consumer relies on."""

    @pytest.fixture
    def fake_doc(self):
        doc = MagicMock()
        doc.original_filename = "test.pdf"
        doc.doc_metadata = None
        return doc

    @pytest.mark.asyncio
    async def test_returns_completed_and_clears_previous_chunks(
        self, monkeypatch, tmp_path, fake_doc
    ):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(
            processing,
            "_parse_pdf",
            AsyncMock(return_value=([(1, "hello world")], {"parser": "llamaparse"})),
        )
        embedder = MagicMock()
        embedder.generate = AsyncMock(return_value=[0.1] * 8)
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)

        fake_doc.error_message = "left over from a failed attempt"

        status = await process_pdf_document("doc-id", str(pdf), raise_on_failure=True)

        assert status == "completed"
        assert fake_doc.error_message is None
        session.query.return_value.filter_by.return_value.delete.assert_called_once_with(
            synchronize_session=False
        )

    @pytest.mark.asyncio
    async def test_chunks_are_replaced_only_after_a_successful_parse(
        self, monkeypatch, tmp_path, fake_doc
    ):
        """The delete must not come before the parse: LlamaParse refusing the PDF
        (402 out of credits) used to leave the document with 0 chunks."""
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        order: list[str] = []

        async def parse(_path, **_kwargs):
            order.append("parse")
            return [(1, "hello world")], {"parser": "llamaparse"}

        session.query.return_value.filter_by.return_value.delete.side_effect = (
            lambda **_kw: order.append("delete")
        )
        monkeypatch.setattr(processing, "_parse_pdf", parse)
        embedder = MagicMock()
        embedder.generate = AsyncMock(return_value=[0.1] * 8)
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)

        await process_pdf_document("doc-id", str(pdf), raise_on_failure=True)

        assert order == ["parse", "delete"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [402, 503])
    async def test_a_failed_parse_leaves_the_existing_chunks(
        self, monkeypatch, tmp_path, fake_doc, status
    ):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=5)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        request = httpx.Request("POST", "https://api.cloud.llamaindex.ai/x")
        error = llama_cloud.APIStatusError(
            "exceeded the maximum number of credits",
            response=httpx.Response(status, request=request),
            body=None,
        )
        monkeypatch.setattr(processing, "_parse_pdf", AsyncMock(side_effect=error))

        with pytest.raises(llama_cloud.APIStatusError):
            await process_pdf_document("doc-id", str(pdf), raise_on_failure=True)

        session.query.return_value.filter_by.return_value.delete.assert_not_called()
        assert fake_doc.status == "partial"  # the kept chunks are what makes it partial
        assert is_retriable_error(error) is (status == 503)  # a 402 never retries

    @pytest.mark.asyncio
    async def test_raise_on_failure_reraises_after_recording(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=0)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(
            processing, "_parse_pdf", AsyncMock(side_effect=httpx.ConnectError("down"))
        )

        with pytest.raises(httpx.ConnectError):
            await process_pdf_document("doc-id", str(pdf), raise_on_failure=True)
        assert fake_doc.status == "failed"
        assert fake_doc.error_message == "down"

    @pytest.mark.asyncio
    async def test_default_swallows_and_returns_failed(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=0)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(processing, "_parse_pdf", AsyncMock(side_effect=ValueError("bad")))

        assert await process_pdf_document("doc-id", str(pdf)) == "failed"

    @pytest.mark.asyncio
    async def test_outer_timeout_reraises_when_asked(self, monkeypatch, tmp_path, fake_doc):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=0)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(settings, "kb_processing_timeout_seconds", 0.05)

        async def _slow_parse(_path: str, **_kwargs):
            await asyncio.sleep(1)

        monkeypatch.setattr(processing, "_parse_pdf", _slow_parse)

        with pytest.raises(TimeoutError):
            await process_pdf_document("doc-id", str(pdf), raise_on_failure=True)
        assert fake_doc.status == "failed"

    @pytest.mark.asyncio
    async def test_missing_document_returns_none(self, monkeypatch, tmp_path):
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(None)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        assert await process_pdf_document("doc-id", str(pdf), raise_on_failure=True) is None

    @pytest.mark.asyncio
    async def test_skipped_chunks_metadata_is_a_new_dict(self, monkeypatch, tmp_path, fake_doc):
        """In-place JSON mutation is not persisted by SQLAlchemy; a new dict is."""
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(fake_doc, chunks_after=1)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        monkeypatch.setattr(
            processing,
            "_parse_pdf",
            AsyncMock(return_value=([(1, "alpha"), (2, "beta")], {"parser": "llamaparse"})),
        )
        embedder = MagicMock()
        embedder.generate = AsyncMock(side_effect=[[0.1] * 8, None])
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)

        await process_pdf_document("doc-id", str(pdf))

        # page_count metadata set first, then REPLACED (not mutated) with errors added
        assert fake_doc.doc_metadata["parser"] == "llamaparse"
        assert fake_doc.doc_metadata["processing_errors"]["chunks_skipped"] == 1


class TestIsRetriableError:
    def _status_error(self, cls, status: int):
        request = httpx.Request("POST", "https://api.example/parse")
        response = httpx.Response(status, request=request)
        if cls is httpx.HTTPStatusError:
            return httpx.HTTPStatusError("err", request=request, response=response)
        return cls("err", response=response, body=None)

    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError(),
            TimeoutError(),
            httpx.ConnectError("refused"),
            httpx.ReadTimeout("slow"),
            ConnectionResetError(),
        ],
    )
    def test_transient_errors_are_retriable(self, error):
        assert processing.is_retriable_error(error) is True

    @pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
    def test_retriable_http_statuses(self, status):
        from llama_cloud import APIStatusError

        assert processing.is_retriable_error(self._status_error(httpx.HTTPStatusError, status))
        assert processing.is_retriable_error(self._status_error(APIStatusError, status))

    @pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
    def test_client_errors_are_not_retriable(self, status):
        from llama_cloud import APIStatusError

        assert not processing.is_retriable_error(self._status_error(httpx.HTTPStatusError, status))
        assert not processing.is_retriable_error(self._status_error(APIStatusError, status))

    def test_llama_connection_error_is_retriable(self):
        from llama_cloud import APIConnectionError

        request = httpx.Request("POST", "https://api.example/parse")
        assert processing.is_retriable_error(APIConnectionError(request=request))

    @pytest.mark.parametrize(
        "error",
        [
            ValueError("LLAMA_CLOUD_API_KEY not configured"),
            FileNotFoundError("gone.pdf"),
            RuntimeError("Docling is not installed"),
            TypeError("SDK signature drift"),
        ],
    )
    def test_permanent_errors_are_not_retriable(self, error):
        assert processing.is_retriable_error(error) is False

    def test_wrapped_timeout_is_retriable(self):
        """The pipeline turns parser timeouts into a friendlier ValueError."""
        try:
            try:
                raise TimeoutError()
            except TimeoutError:
                raise ValueError("PDF parsing timeout.")
        except ValueError as wrapped:
            assert processing.is_retriable_error(wrapped) is True

    def test_explicit_cause_is_followed(self):
        err = RuntimeError("docling failed")
        err.__cause__ = httpx.ConnectError("llamaparse down")
        assert processing.is_retriable_error(err) is True


class TestHeadingPath:
    @pytest.fixture
    def encoder(self) -> "tiktoken.Encoding":
        return tiktoken.get_encoding("cl100k_base")

    def test_nested_path(self, encoder):
        md = "# Manual\n\nIntro.\n\n## Prices\n\nThe price table."
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=512, encoder=encoder)
        assert chunks[0].heading_path == ["Manual"]

    def test_path_carries_across_pages(self, encoder):
        pages = [
            (1, "# Manual\n\n## Prices\n\nFirst part."),
            (2, "Continuation without a heading."),
            (3, "## Logistics\n\nTrucks."),
            (4, "# Annex\n\nTables."),
        ]
        chunks = _chunk_pages_tiktoken(pages, max_tokens=512, encoder=encoder)
        assert [c.heading_path for c in chunks] == [
            ["Manual"],
            ["Manual", "Prices"],
            ["Manual", "Logistics"],
            ["Annex"],
        ]

    def test_chunk_after_a_heading_gets_its_section(self, encoder):
        filler = ("word " * 60).strip()
        md = f"# Manual\n\n{filler}\n\n## Prices\n\n{filler}"
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=70, encoder=encoder)
        assert len(chunks) == 2
        # The second Prices paragraph starts a new chunk: it sits under Prices.
        assert chunks[0].heading_path == ["Manual"]
        assert chunks[1].heading_path == ["Manual", "Prices"]

    def test_code_comments_are_not_headings(self, encoder):
        md = "# Real\n\n```\n# not a heading\n```\n\nText."
        chunks = _chunk_pages_tiktoken([(1, md)], max_tokens=512, encoder=encoder)
        assert all("not a heading" not in c.heading_path for c in chunks)
        assert chunks[0].heading_path == ["Real"]


class TestEmbeddingInput:
    def test_document_title_from_filename(self):
        assert document_title("Lei_12651-2012__Codigo.pdf") == "Lei 12651 2012 Codigo"
        assert document_title(None) is None
        assert document_title("") is None

    def test_embedding_text_prefixes_heading_path(self):
        assert embedding_text("Body.", ["Manual", "Prices"]) == "Manual > Prices\n\nBody."
        assert embedding_text("Body.", []) == "Body."
        assert embedding_text("Body.", None) == "Body."


class TestGenerateAndStoreEmbeddings:
    def _chunks(self, n: int) -> list[ParsedChunk]:
        return [
            ParsedChunk(text=f"chunk {i}", token_count=2, page_numbers=[1], heading_path=["H"])
            for i in range(n)
        ]

    async def test_batches_and_records_format(self, monkeypatch):
        monkeypatch.setattr(processing, "EMBED_BATCH_SIZE", 2)
        embedder = MagicMock()
        embedder.embed_documents = AsyncMock(side_effect=lambda texts, title: [[0.1]] * len(texts))
        embedder.generate = AsyncMock()
        db = MagicMock()

        stored, meta = await _generate_and_store_embeddings(
            self._chunks(5), embedder, "doc-id", db, title="Manual"
        )

        assert stored == 5 and meta["chunks_skipped"] == 0
        assert embedder.embed_documents.await_count == 3  # 2 + 2 + 1
        first_call = embedder.embed_documents.await_args_list[0]
        assert first_call.args[0] == ["H\n\nchunk 0", "H\n\nchunk 1"]
        assert first_call.kwargs["title"] == "Manual"
        embedder.generate.assert_not_called()
        stored_chunk = db.add.call_args_list[0].args[0]
        assert stored_chunk.embedding_format == processing.KB_EMBEDDING_FORMAT
        assert stored_chunk.chunk_metadata["heading_path"] == ["H"]

    async def test_failed_batch_falls_back_per_chunk(self, monkeypatch):
        monkeypatch.setattr(processing, "EMBED_BATCH_SIZE", 3)
        embedder = MagicMock()
        embedder.embed_documents = AsyncMock(side_effect=RuntimeError("batch rejected"))
        embedder.generate = AsyncMock(side_effect=[[0.1], None, [0.3]])
        db = MagicMock()

        stored, meta = await _generate_and_store_embeddings(
            self._chunks(3), embedder, "doc-id", db, title="Manual"
        )

        assert stored == 2
        assert meta["skipped_chunk_indices"] == [1]
        assert meta["failure_reasons"] == {1: "embedding_generation_failed"}
        assert embedder.generate.await_args_list[0].kwargs == {
            "task_type": "RETRIEVAL_DOCUMENT",
            "title": "Manual",
        }

    @pytest.mark.parametrize(
        "error",
        [TimeoutError(), "api-429", "api-503"],
    )
    async def test_retriable_batch_error_is_raised_not_fanned_out(self, monkeypatch, error):
        # A rate-limited batch must not turn into one call per chunk: the PDF
        # queue retries the whole document later.
        from google.genai import errors as genai_errors

        if isinstance(error, str):
            error = genai_errors.APIError(int(error[-3:]), {})
        embedder = MagicMock()
        embedder.embed_documents = AsyncMock(side_effect=error)
        embedder.generate = AsyncMock()

        with pytest.raises(type(error)):
            await _generate_and_store_embeddings(self._chunks(3), embedder, "doc-id", MagicMock())

        embedder.generate.assert_not_called()
        assert processing.is_retriable_error(error)

    async def test_batch_timeout_scales_with_batch_size(self, monkeypatch):
        monkeypatch.setattr(settings, "kb_embedding_timeout_seconds", 10)
        assert processing.embedding_batch_timeout(1) == 10
        assert processing.embedding_batch_timeout(2) == 20
        assert processing.embedding_batch_timeout(32) == 40

        timeouts = []
        real_wait_for = asyncio.wait_for

        async def spy(aw, timeout):
            timeouts.append(timeout)
            return await real_wait_for(aw, timeout)

        monkeypatch.setattr(processing.asyncio, "wait_for", spy)
        embedder = MagicMock()
        embedder.embed_documents = AsyncMock(side_effect=lambda texts, title: [[0.1]] * len(texts))
        await _generate_and_store_embeddings(self._chunks(3), embedder, "doc-id", MagicMock())
        assert timeouts == [30]


# ---------------------------------------------------------------------------
# Stand-in reader for chat PDFs (pdftotext), see pdf_standin.py
# ---------------------------------------------------------------------------


def _status_error(code: int) -> llama_cloud.APIStatusError:
    response = httpx.Response(code, request=httpx.Request("POST", "https://x"))
    return llama_cloud.APIStatusError("boom", response=response, body=None)


def _standin_result(*, total=2, truncated=False) -> StandinResult:
    pages = [(1, "text of page one"), (2, "text of page two")]
    return StandinResult(
        pages=pages, total_pages=total, truncated=truncated, page_count=len(pages), chars=99
    )


@pytest.fixture
def standin_env(monkeypatch, tmp_path):
    """LlamaParse mocked (key set, success), the local reader mocked (2 pages)."""
    monkeypatch.setattr(settings, "pdf_parser", "auto")
    monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
    monkeypatch.setattr(processing, "_docling_available", lambda: False)
    pdf = tmp_path / "chat.pdf"
    pdf.write_bytes(b"%PDF-1.4 small")
    llama = AsyncMock(return_value=[(1, "from llamaparse")])
    count = AsyncMock(return_value=2)
    extract = AsyncMock(return_value=_standin_result())
    monkeypatch.setattr(processing, "_parse_pdf_with_llamaparse", llama)
    monkeypatch.setattr(processing, "pdf_page_count", count)
    monkeypatch.setattr(processing, "extract_text_pages", extract)
    return {"path": str(pdf), "llama": llama, "count": count, "extract": extract}


class TestStandinDispatch:
    @pytest.mark.asyncio
    async def test_not_allowed_never_touches_the_standin(self, standin_env, monkeypatch):
        """A KB document (standin_allowed False) goes to LlamaParse whatever its size."""
        monkeypatch.setattr(settings, "chat_pdf_llamaparse_max_pages", 1)
        standin_env["count"].return_value = 500
        standin_env["llama"].side_effect = _status_error(402)

        with pytest.raises(llama_cloud.APIStatusError):
            await _parse_pdf(standin_env["path"])

        standin_env["count"].assert_not_called()
        standin_env["extract"].assert_not_called()

    @pytest.mark.asyncio
    async def test_normal_chat_pdf_uses_llamaparse(self, standin_env):
        pages, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert pages == [(1, "from llamaparse")]
        assert metadata == {"parser": "llamaparse"}
        standin_env["extract"].assert_not_called()

    @pytest.mark.asyncio
    async def test_too_many_pages_skips_llamaparse(self, standin_env):
        standin_env["count"].return_value = 80  # over the default 30
        standin_env["extract"].return_value = _standin_result(total=80, truncated=True)

        pages, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        standin_env["llama"].assert_not_called()
        assert pages == _standin_result().pages
        assert metadata["parser"] == "pdftotext"
        assert metadata["parser_mode"] == "standin"
        assert metadata["fallback_reason"] == "page_limit"
        assert metadata["total_pages"] == 80
        assert metadata["truncated"] is True

    @pytest.mark.asyncio
    async def test_too_many_mb_skips_llamaparse(self, standin_env, monkeypatch):
        monkeypatch.setattr(settings, "chat_pdf_llamaparse_max_mb", 1)
        with open(standin_env["path"], "wb") as f:
            f.write(b"x" * (1024 * 1024 + 1))

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        standin_env["llama"].assert_not_called()
        assert metadata["fallback_reason"] == "size_limit"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "reason"),
        [
            (_status_error(402), "llamaparse_no_credits"),
            (_status_error(429), "llamaparse_failed"),
            (_status_error(503), "llamaparse_failed"),
            (TimeoutError(), "llamaparse_failed"),
            (httpx.ConnectError("down"), "llamaparse_failed"),
        ],
    )
    async def test_recoverable_llamaparse_failure_falls_back(self, standin_env, error, reason):
        standin_env["llama"].side_effect = error

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert metadata["parser_mode"] == "standin"
        assert metadata["fallback_reason"] == reason

    @pytest.mark.asyncio
    async def test_other_llamaparse_failures_are_not_masked(self, standin_env):
        for error in (_status_error(400), ValueError("empty result")):
            standin_env["llama"].side_effect = error
            with pytest.raises(type(error)):
                await _parse_pdf(standin_env["path"], standin_allowed=True)
        standin_env["extract"].assert_not_called()

    @pytest.mark.asyncio
    async def test_standin_failure_after_llamaparse_failure_reraises_the_original(
        self, standin_env
    ):
        original = _status_error(503)
        standin_env["llama"].side_effect = original
        standin_env["extract"].side_effect = StandinError("pdftotext exited with code 1")

        with pytest.raises(llama_cloud.APIStatusError) as raised:
            await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert raised.value is original
        assert processing.is_retriable_error(raised.value)  # the queue's retry stays the fallback

    @pytest.mark.asyncio
    async def test_standin_failure_on_a_too_big_pdf_is_final(self, standin_env):
        standin_env["count"].return_value = 80
        standin_env["extract"].side_effect = StandinError("killed")

        with pytest.raises(ValueError, match="locally") as raised:
            await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert not processing.is_retriable_error(raised.value)

    @pytest.mark.asyncio
    async def test_no_key_without_docling_reads_a_chat_pdf_locally(self, standin_env, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        standin_env["llama"].assert_not_called()
        assert metadata["fallback_reason"] == "no_llamaparse_key"

    @pytest.mark.asyncio
    async def test_no_key_without_docling_still_fails_a_kb_document(self, standin_env, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)

        with pytest.raises(ValueError, match="No PDF parser"):
            await _parse_pdf(standin_env["path"])
        standin_env["extract"].assert_not_called()


class TestStandinLeavesDoclingAlone:
    @pytest.mark.asyncio
    async def test_docling_mode_never_uses_the_standin(self, standin_env, monkeypatch):
        monkeypatch.setattr(settings, "pdf_parser", "docling")
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        docling = AsyncMock(return_value=[(1, "from docling")])
        monkeypatch.setattr(processing, "_parse_pdf_with_docling", docling)
        standin_env["count"].return_value = 500

        pages, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert metadata["parser"] == "docling"
        docling.assert_awaited_once()
        standin_env["extract"].assert_not_called()
        standin_env["llama"].assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_without_key_uses_docling_not_the_standin(self, standin_env, monkeypatch):
        monkeypatch.setattr(settings, "llama_cloud_api_key", None)
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        monkeypatch.setattr(
            processing, "_parse_pdf_with_docling", AsyncMock(return_value=[(1, "d")])
        )

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert metadata["parser"] == "docling"
        standin_env["extract"].assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_llamaparse_failure_still_falls_back_to_docling(
        self, standin_env, monkeypatch
    ):
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        monkeypatch.setattr(
            processing, "_parse_pdf_with_docling", AsyncMock(return_value=[(1, "d")])
        )
        standin_env["llama"].side_effect = _status_error(402)

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert metadata["parser"] == "docling"
        standin_env["extract"].assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_too_big_for_llamaparse_goes_to_the_standin_even_with_docling(
        self, standin_env, monkeypatch
    ):
        monkeypatch.setattr(processing, "_docling_available", lambda: True)
        standin_env["count"].return_value = 80

        _, metadata = await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert metadata["parser_mode"] == "standin"
        standin_env["llama"].assert_not_called()


class TestStandinScans:
    @pytest.mark.asyncio
    async def test_scan_too_big_for_llamaparse_is_a_scanned_error(self, standin_env):
        standin_env["count"].return_value = 80
        standin_env["extract"].side_effect = NoTextLayerError("scan")

        with pytest.raises(ScannedPDFError) as raised:
            await _parse_pdf(standin_env["path"], standin_allowed=True, filename="safra.pdf")

        assert "safra.pdf" in raised.value.notice
        assert "scanned" in raised.value.notice
        assert not processing.is_retriable_error(raised.value)

    @pytest.mark.asyncio
    async def test_scan_after_402_is_a_scanned_error(self, standin_env):
        standin_env["llama"].side_effect = _status_error(402)
        standin_env["extract"].side_effect = NoTextLayerError("scan")

        with pytest.raises(ScannedPDFError):
            await _parse_pdf(standin_env["path"], standin_allowed=True)

    @pytest.mark.asyncio
    async def test_scan_after_a_transient_error_keeps_the_retry(self, standin_env):
        """LlamaParse OCRs scans, so a transient failure is retried, not given up on."""
        standin_env["llama"].side_effect = _status_error(503)
        standin_env["extract"].side_effect = NoTextLayerError("scan")

        with pytest.raises(llama_cloud.APIStatusError) as raised:
            await _parse_pdf(standin_env["path"], standin_allowed=True)

        assert processing.is_retriable_error(raised.value)


class TestStandinGate:
    """`process_pdf_document` lets only a chat PDF, with the setting on, use the stand-in."""

    @staticmethod
    def _run_with(monkeypatch, tmp_path, *, scoped, enabled=True):
        doc = MagicMock()
        doc.original_filename = "test.pdf"
        doc.doc_metadata = None
        doc.status = None
        doc.error_message = None
        doc.chunk_count = 0
        doc.is_conversation_scoped = scoped
        pdf = tmp_path / "x.pdf"
        pdf.write_bytes(b"%PDF-stub")
        session = _build_session_mock(doc)
        monkeypatch.setattr(processing, "SessionLocal", lambda: session)
        # On the class: setting `get` on the shared instance would leave a stale
        # instance attribute behind after teardown and break other tests' patches.
        monkeypatch.setattr(
            type(processing.runtime_config),
            "get",
            lambda _self, key: enabled if key == "chat_pdf_standin_enabled" else 1,
        )
        parse = AsyncMock(
            return_value=(
                [(1, "hello world")],
                {"parser": "pdftotext", "parser_mode": "standin", "page_count": 7},
            )
        )
        monkeypatch.setattr(processing, "_parse_pdf", parse)
        embedder = MagicMock()
        embedder.generate = AsyncMock(return_value=[0.1] * 8)
        monkeypatch.setattr(processing, "create_embedding_service", lambda _key: embedder)
        return doc, parse, str(pdf)

    @pytest.mark.asyncio
    async def test_chat_pdf_may_use_the_standin_and_keeps_its_metadata(self, monkeypatch, tmp_path):
        doc, parse, path = self._run_with(monkeypatch, tmp_path, scoped=True)
        await process_pdf_document("doc-id", path, raise_on_failure=True)

        assert parse.await_args.kwargs["standin_allowed"] is True
        assert parse.await_args.kwargs["filename"] == "test.pdf"
        assert doc.doc_metadata["parser_mode"] == "standin"
        assert doc.doc_metadata["page_count"] == 7  # the reader's, not len(pages)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("scoped", [False, None, MagicMock()])
    async def test_kb_document_never_may(self, monkeypatch, tmp_path, scoped):
        """Pinned: the knowledge base never enters the stand-in (only `is True` counts)."""
        _, parse, path = self._run_with(monkeypatch, tmp_path, scoped=scoped)
        await process_pdf_document("doc-id", path, raise_on_failure=True)

        assert parse.await_args.kwargs["standin_allowed"] is False

    @pytest.mark.asyncio
    async def test_disabled_setting_turns_it_off(self, monkeypatch, tmp_path):
        _, parse, path = self._run_with(monkeypatch, tmp_path, scoped=True, enabled=False)
        await process_pdf_document("doc-id", path, raise_on_failure=True)

        assert parse.await_args.kwargs["standin_allowed"] is False

    @pytest.mark.asyncio
    async def test_chunking_runs_off_the_event_loop(self, monkeypatch, tmp_path):
        _, _, path = self._run_with(monkeypatch, tmp_path, scoped=True)
        real = asyncio.to_thread
        threaded = []

        async def spy(func, *args, **kwargs):
            threaded.append(func)
            return await real(func, *args, **kwargs)

        monkeypatch.setattr(processing.asyncio, "to_thread", spy)
        await process_pdf_document("doc-id", path, raise_on_failure=True)

        assert _chunk_pages_tiktoken in threaded
