"""document: sniffing, the poppler / tesseract wrappers, text layer and OCR."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pdfgen
import pytest

from ha_importer import document
from ha_importer.document import Document, ReadError, ToolMissing

LINES = [
    "Example Endocrinology",
    "Visit summary for Jane Q Sample",
    "Sodium        138 mEq/L        136-145",
]


@pytest.mark.parametrize(
    ("data", "ctype"),
    [
        (b"%PDF-1.7 ...", document.PDF),
        (b"\x89PNG\r\n\x1a\n....", "image/png"),
        (b"\xff\xd8\xff\xe0....", "image/jpeg"),
        (b'  {"resourceType": "Bundle"}', document.FHIR_JSON),
        (b"[]", document.FHIR_JSON),
        (b"{not json", "application/octet-stream"),
        (b"hello", "application/octet-stream"),
    ],
)
def test_sniff(data: bytes, ctype: str) -> None:
    assert document.sniff(data) == ctype
    assert Document("x", data).content_type == ctype
    assert Document("x", data, "image/png").content_type == "image/png"  # as given


def test_clean_and_has_text() -> None:
    assert document.clean("a\r\nb  \fc\u2022d") == "a\nb\nc d"
    assert not document.has_text(" 1 \n")
    assert document.has_text("x" * 40)


def test_missing_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(document.shutil, "which", lambda t: None if t == "tesseract" else t)
    assert document.missing_tools() == [f"tesseract: {document.TOOLS['tesseract']}"]


def test_run_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ReadError, match=r"pdftotext failed \(exit"):
        document.run("pdftotext", "/nonexistent/in.pdf", "-")

    def slow(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], document.TIMEOUT)

    monkeypatch.setattr(document.subprocess, "run", slow)
    with pytest.raises(ReadError, match="took longer than"):
        document.run("pdftotext", "x")
    monkeypatch.setattr(document.shutil, "which", lambda t: None)
    with pytest.raises(ToolMissing, match="pdftoppm is not installed: poppler"):
        document.run("pdftoppm")


def test_tools_run_with_one_openmp_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    # Six OCR passes side by side: OpenMP builds must not each take every core.
    seen = {}

    def fake(cmd, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(cmd, 0, b"ok", b"")

    monkeypatch.setenv("PATH_MARKER", "kept")
    monkeypatch.setattr(document.subprocess, "run", fake)
    assert document.run("pdftotext", "x") == b"ok"
    assert seen["OMP_THREAD_LIMIT"] == "1"
    assert seen["PATH_MARKER"] == "kept"


def test_text_layer_of_a_pdf() -> None:
    doc = Document("visit.pdf", pdfgen.text_pdf([LINES, ["Page two"]]))
    text, how = doc.readable()
    assert how == "text layer"
    assert text.split("\n")[:3] == LINES
    assert "Page two" in text
    assert doc.text_layer() is text  # read once


def test_nothing_to_read_in_other_files() -> None:
    doc = Document("x.json", b"{}")
    assert doc.text_layer() == ""
    assert doc.ocr() == []
    assert doc.readable() == ("", "")


def test_ocr_of_an_image_only_pdf() -> None:
    """The one real multi-pass OCR run of this module: every resolution reads the page."""
    doc = Document("scan.pdf", pdfgen.image_pdf([LINES, ["Second page"]]))
    assert doc.is_pdf
    assert not doc.is_image
    assert doc.text_layer().strip() == ""
    passes = doc.ocr()
    assert len(passes) == len(document.OCR_DPI)
    for text in passes:
        assert "Jane Q Sample" in text
        assert text.index("Jane Q Sample") < text.index("Second page")  # pages in order
    text, how = doc.readable()
    assert how == "OCR"
    assert text == passes[len(passes) // 2]


def test_ocr_of_a_png() -> None:
    doc = Document("scan.png", pdfgen.png(LINES))
    assert doc.is_image
    (text,) = doc.ocr()
    assert "Visit summary for Jane Q Sample" in text


def test_ocr_of_a_jpeg_names_the_file_jpg(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    def fake(image: Path) -> str:
        seen.append(image)
        return "read\r\n"

    monkeypatch.setattr(document, "tesseract", fake)
    assert Document("x.jpg", b"\xff\xd8\xff\xe0 jpeg").ocr() == ["read\n"]
    assert seen[0].name == "in.jpg"


def test_page_number() -> None:
    assert document._page_number(Path("r200-12.png")) == 12
    assert document._page_number(Path("other.png")) == 0
