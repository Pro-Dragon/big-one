from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.Extractor import extraction as extraction_mod
from app.Extractor import pdf_extraction
from app.core.index_manager import IndexManager


class _FakePage:
    def __init__(self, text: str, image_count: int = 0):
        self._text = text
        self.images = [object()] * image_count

    def extract_text(self) -> str:
        return self._text


class _FakeReader:
    def __init__(self, pages: list[_FakePage]):
        self.is_encrypted = False
        self.pages = pages


class TestTier2NfkcAndOcr(unittest.TestCase):
    def test_extraction_applies_nfkc_ligature_folding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "lig.txt"
            p.write_text("conﬁrm workﬂow oﬀence preﬁxsum", encoding="utf-8")
            got = extraction_mod.extraction(str(p))
            self.assertEqual(got, "confirm workflow offence prefixsum")

    def test_extract_leading_text_applies_nfkc(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "lig.md"
            p.write_text("certiﬁcate ﬁle staﬀ", encoding="utf-8")
            got = IndexManager._extract_leading_text(p)
            self.assertEqual(got, "certificate file staff")

    def test_extract_pdf_skips_ocr_for_text_pages_and_imageless_pages(self) -> None:
        fake = _FakeReader(
            [
                _FakePage("A" * 250, image_count=2),
                _FakePage("short", image_count=0),
            ]
        )
        with (
            patch.object(pdf_extraction, "PdfReader", return_value=fake),
            patch.object(pdf_extraction, "ocr_pdf_pages_windows") as mock_ocr,
        ):
            out = pdf_extraction.extract_pdf("dummy.pdf")
        mock_ocr.assert_not_called()
        self.assertIn("A" * 250, out)
        self.assertIn("short", out)

    def test_extract_pdf_triggers_ocr_only_on_low_text_image_pages_and_caps_pages(self) -> None:
        pages = [_FakePage("tiny", image_count=1) for _ in range(15)]
        fake = _FakeReader(pages)
        with (
            patch.object(pdf_extraction, "PdfReader", return_value=fake),
            patch.object(pdf_extraction, "PDF_OCR_MAX_PAGES", 3),
            patch.object(pdf_extraction, "os") as mock_os,
            patch.object(
                pdf_extraction,
                "ocr_pdf_pages_windows",
                return_value={0: "ORACLE SQL", 1: "MONGODB", 2: "PYTHON"},
            ) as mock_ocr,
        ):
            mock_os.name = "nt"
            mock_os.PathLike = __import__("os").PathLike
            out = pdf_extraction.extract_pdf(r"C:\My Docs\cert file.pdf")
        mock_ocr.assert_called_once_with(r"C:\My Docs\cert file.pdf", [0, 1, 2])
        self.assertIn("ORACLE SQL", out)
        self.assertIn("MONGODB", out)
        self.assertIn("PYTHON", out)

    def test_extract_pdf_degrades_gracefully_when_ocr_fails(self) -> None:
        fake = _FakeReader([_FakePage("header", image_count=1)])
        with (
            patch.object(pdf_extraction, "PdfReader", return_value=fake),
            patch.object(pdf_extraction, "ocr_pdf_pages_windows", return_value={}),
        ):
            out = pdf_extraction.extract_pdf(r"C:\docs\scan.pdf")
        self.assertEqual(out, "header")


if __name__ == "__main__":
    unittest.main()

