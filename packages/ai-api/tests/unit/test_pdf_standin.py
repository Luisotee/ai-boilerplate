"""The stand-in PDF reader (pdf_standin.py), run against the real poppler
binaries on tiny hand-built PDFs. Skipped where poppler-utils is not installed."""

import asyncio
import shutil

import pytest

from ai_api import pdf_standin
from ai_api.pdf_standin import (
    NoTextLayerError,
    StandinError,
    _paragraphize,
    _run_capped,
    extract_text_pages,
    looks_scanned,
    pdf_page_count,
)

pytestmark = pytest.mark.skipif(
    shutil.which("pdftotext") is None or shutil.which("pdfinfo") is None,
    reason="poppler-utils not installed",
)


def make_pdf(page_texts: list[str]) -> bytes:
    """A minimal text PDF, one line of Helvetica per page ('' = a page with no text).
    Objects: 1 catalog, 2 page tree, 3 font, then a page + its content stream each."""
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(page_texts)))
    objs: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_texts)} >>".encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i, text in enumerate(page_texts):
        stream = f"BT /F1 12 Tf 72 700 Td ({text}) Tj ET".encode() if text else b""
        objs.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents %d 0 R >>" % (5 + 2 * i)
        )
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


LONG = "The quick brown fox jumps over the lazy dog near the river bank today. " * 3


@pytest.fixture
def write_pdf(tmp_path):
    def _write(pages: list[str]) -> str:
        path = tmp_path / "doc.pdf"
        path.write_bytes(make_pdf(pages))
        return str(path)

    return _write


class TestExtract:
    async def test_reads_pages_in_order(self, write_pdf):
        path = write_pdf([f"Page {i} {LONG}" for i in range(1, 4)])
        result = await extract_text_pages(path, max_pages=100, max_chars=400_000, total_pages=3)
        assert [n for n, _ in result.pages] == [1, 2, 3]
        assert "Page 2" in result.pages[1][1]
        assert (result.page_count, result.total_pages, result.truncated) == (3, 3, False)

    async def test_page_cap_truncates(self, write_pdf):
        path = write_pdf([f"Page {i} {LONG}" for i in range(1, 6)])
        result = await extract_text_pages(path, max_pages=2, max_chars=400_000, total_pages=5)
        assert [n for n, _ in result.pages] == [1, 2]
        assert result.truncated is True
        assert result.page_count == 2

    async def test_char_cap_cuts_at_a_page_boundary(self, write_pdf):
        path = write_pdf([f"Page {i} {LONG}" for i in range(1, 6)])
        one_page = len(
            (await extract_text_pages(path, max_pages=1, max_chars=400_000, total_pages=5)).pages[
                0
            ][1]
        )
        result = await extract_text_pages(
            path, max_pages=100, max_chars=one_page * 2 + 5, total_pages=5
        )
        assert [n for n, _ in result.pages] == [1, 2]  # page 3 would pass the cap: dropped whole
        assert result.truncated is True

    async def test_blank_cover_then_one_giant_page_is_not_a_scan(self, monkeypatch):
        """Page 1 blank, page 2 over the character cap: page 2 is cut, not dropped
        (which would leave nothing and read as a scan)."""
        giant = "\n".join("Giant page line " + "word " * 10 for _ in range(60))

        async def fake(argv, *, max_bytes):
            return f"\f{giant}\f".encode(), False, 0

        monkeypatch.setattr(pdf_standin, "_run_capped", fake)
        result = await extract_text_pages("x.pdf", max_pages=100, max_chars=1000, total_pages=2)
        assert [n for n, _ in result.pages] == [2]
        assert len(result.pages[0][1]) <= 1000
        assert result.truncated is True

    async def test_a_single_page_over_the_byte_cap_is_cut_not_a_scan(self, monkeypatch):
        giant = "\n".join("Giant page line " + "word " * 10 for _ in range(60))

        async def fake(argv, *, max_bytes):
            return giant.encode(), True, None  # the byte cap cut the only page

        monkeypatch.setattr(pdf_standin, "_run_capped", fake)
        result = await extract_text_pages("x.pdf", max_pages=100, max_chars=1000, total_pages=2)
        assert [n for n, _ in result.pages] == [1]
        assert result.truncated is True

    async def test_a_scan_has_no_text_layer(self, write_pdf):
        path = write_pdf(["", "", ""])
        with pytest.raises(NoTextLayerError):
            await extract_text_pages(path, max_pages=100, max_chars=400_000, total_pages=3)

    async def test_not_a_pdf_is_a_standin_error(self, tmp_path):
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"this is not a pdf at all")
        with pytest.raises(StandinError):
            await extract_text_pages(str(bad), max_pages=10, max_chars=1000, total_pages=None)

    async def test_page_count(self, write_pdf, tmp_path):
        assert await pdf_page_count(write_pdf(["a", "b", "c", "d"])) == 4
        bad = tmp_path / "bad.pdf"
        bad.write_bytes(b"nope")
        assert await pdf_page_count(str(bad)) is None
        assert await pdf_page_count(str(tmp_path / "missing.pdf")) is None


class TestScanRule:
    def test_real_text_is_not_a_scan(self):
        assert not looks_scanned([(1, "x" * 400)], 1)

    def test_short_one_page_note_is_text(self):
        assert not looks_scanned([(1, "y" * 150)], 1)  # 150 per page is enough

    def test_few_characters_over_many_pages_is_a_scan(self):
        assert looks_scanned([(1, "z" * 150)], 100)

    def test_nothing_is_a_scan(self):
        assert looks_scanned([], 3)


class TestParagraphize:
    def test_splits_a_long_block_and_shrinks_padding(self):
        text = "\n".join(f"line {i:03d}      with     padding" for i in range(200))
        out = _paragraphize(text)
        assert "   " not in out
        assert all(len(block) <= 1600 for block in out.split("\n\n"))
        assert len(out.split("\n\n")) > 1


class TestLimitsOfTheChild:
    async def test_timeout_kills_the_child(self, monkeypatch):
        monkeypatch.setattr(pdf_standin, "CHILD_TIMEOUT_SECONDS", 0.5)
        with pytest.raises(StandinError, match="timed out"):
            await _run_capped(["sleep", "30"], max_bytes=1000)

    async def test_stdout_is_capped(self):
        out, capped, _code = await _run_capped(["yes"], max_bytes=5000)
        assert capped is True
        assert len(out) == 5000

    async def test_missing_binary_exits_127(self):
        # `sh` reports it as an exit code; extract_text_pages turns that into StandinError.
        _out, capped, code = await _run_capped(["definitely-not-a-binary-xyz"], max_bytes=10)
        assert (capped, code) == (False, 127)

    async def test_one_local_parse_at_a_time(self, write_pdf, monkeypatch):
        running = 0
        peak = 0
        real = pdf_standin._run_capped

        async def watched(argv, *, max_bytes):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            try:
                await asyncio.sleep(0.05)
                return await real(argv, max_bytes=max_bytes)
            finally:
                running -= 1

        monkeypatch.setattr(pdf_standin, "_run_capped", watched)
        path = write_pdf(["hello world " * 20])
        await asyncio.gather(*(pdf_page_count(path) for _ in range(4)))
        assert peak == 1
