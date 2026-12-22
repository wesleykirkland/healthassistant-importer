"""An uploaded file, and the text in it.

PDFs are read with poppler (``pdftotext -layout``) when they carry a text layer.
A PDF that is only a picture of text (a scan, or a report a practice system
rasterised) and image files are read with tesseract, several times at different
resolutions: OCR mistakes differ from one resolution to the next, so a value read
the same way by two passes is far more likely right than one read once
(ha_importer.labs uses the agreement).

Nothing here stores or sends anything: each tool runs on a temporary copy that is
deleted afterwards.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from ha_importer import telemetry

# Resolutions each PDF page is rendered at for OCR. Misreads cluster (a slashed zero
# read as "90" at several resolutions), so six passes: a reading is taken only when it
# outnumbers every other (ha_importer.labs).
OCR_DPI = (200, 250, 300, 360, 440, 500)
TIMEOUT = 180

TOOLS = {
    "pdftotext": "poppler (brew install poppler / apt-get install poppler-utils)",
    "pdftoppm": "poppler (brew install poppler / apt-get install poppler-utils)",
    "tesseract": "tesseract (brew install tesseract / apt-get install tesseract-ocr)",
}

PDF = "application/pdf"
FHIR_JSON = "application/fhir+json"
OTHER = "application/octet-stream"
IMAGES = {b"\x89PNG\r\n\x1a\n": "image/png", b"\xff\xd8\xff": "image/jpeg"}
telemetry.redact.allow("tool", TOOLS)
telemetry.redact.allow("content_type", (PDF, FHIR_JSON, OTHER, *IMAGES.values()))

# Characters a check mark or bullet in a practice system's font turns into.
_GLYPHS = re.compile("[\u00c3\u00c2\uf0fc\uf0a7\u2022\u25aa\u25cf]")


class ReadError(RuntimeError):
    """A document could not be read."""


class ToolMissing(ReadError):
    """A tool the reading needs is not installed."""


def missing_tools() -> list[str]:
    """The tools not on PATH, each with how to install it."""
    return [f"{tool}: {hint}" for tool, hint in TOOLS.items() if shutil.which(tool) is None]


# Linux builds of tesseract use OpenMP: each process starts a thread per core, and
# the OCR passes run side by side, so several of them oversubscribe the CPU until a
# one-page read takes minutes. One thread each, with the passes in parallel instead.
TOOL_ENV = {"OMP_THREAD_LIMIT": "1"}


def _failed(tool: str, failure: str) -> None:
    telemetry.tool_failures.add(1, {"tool": tool, "failure": failure})


def run(tool: str, *args: str, dpi: int | None = None) -> bytes:
    """``tool`` run on ``args``; its span names the tool, the resolution and the exit
    status, never a file."""
    attrs = {"ha_importer.tool": tool, "ha_importer.tool.dpi": dpi}
    with telemetry.span("run tool", **attrs) as current:
        exe = shutil.which(tool)
        if exe is None:
            _failed(tool, "missing")
            raise ToolMissing(f"{tool} is not installed: {TOOLS[tool]}")
        env = {**os.environ, **TOOL_ENV}
        try:
            proc = subprocess.run(
                [exe, *args], capture_output=True, timeout=TIMEOUT, check=False, env=env
            )
        except subprocess.TimeoutExpired as exc:
            _failed(tool, "timeout")
            raise ReadError(f"{tool} took longer than {TIMEOUT}s") from exc
        current.set_attribute("ha_importer.tool.exit_code", proc.returncode)
        if proc.returncode != 0:
            _failed(tool, "exit")
            raise ReadError(f"{tool} failed (exit {proc.returncode})")
        return proc.stdout


def clean(text: str) -> str:
    """Text with page breaks as line breaks and font glyphs (check marks) removed."""
    text = _GLYPHS.sub(" ", text.replace("\f", "\n").replace("\r\n", "\n"))
    return "\n".join(line.rstrip() for line in text.split("\n"))


def has_text(text: str) -> bool:
    """Whether a text layer holds more than a stray page number."""
    return len(re.sub(r"\s+", "", text)) >= 40


def tesseract(image: Path, dpi: int | None = None) -> str:
    # --psm 6: one uniform block of text, which keeps a report's columns on one line;
    # preserve_interword_spaces keeps the gaps between columns.
    out = run(
        "tesseract", str(image), "-", "--psm", "6", "-c", "preserve_interword_spaces=1", dpi=dpi
    )
    return out.decode("utf-8", errors="replace")


def _page_number(path: Path) -> int:
    match = re.search(r"-(\d+)\.png$", path.name)
    return int(match.group(1)) if match else 0


def sniff(data: bytes) -> str:
    """The content type, from the bytes (never the name)."""
    if data.startswith(b"%PDF-"):
        return PDF
    for magic, ctype in IMAGES.items():
        if data.startswith(magic):
            return ctype
    head = data.lstrip()[:1]
    if head in (b"{", b"["):
        try:
            json.loads(data)
        except ValueError:
            return "application/octet-stream"
        return FHIR_JSON
    return "application/octet-stream"


@dataclass
class Document:
    """One uploaded file. Text and OCR are read once, on first use."""

    filename: str
    data: bytes
    content_type: str = ""
    _text: str | None = field(default=None, repr=False)
    _ocr: list[str] | None = field(default=None, repr=False)
    pages: int = field(default=0, repr=False)  # as read (text layer or OCR); 0: not known

    def __post_init__(self) -> None:
        if not self.content_type:
            self.content_type = sniff(self.data)

    @property
    def is_pdf(self) -> bool:
        return self.content_type == PDF

    @property
    def is_image(self) -> bool:
        return self.content_type in IMAGES.values()

    def text_layer(self) -> str:
        """The PDF's own text ("" for anything else, or a PDF that is only pictures)."""
        if self._text is None:
            self._text = ""
            if self.is_pdf:
                with tempfile.TemporaryDirectory(prefix="ha-importer-") as tmp:
                    path = Path(tmp) / "in.pdf"
                    path.write_bytes(self.data)
                    raw = run("pdftotext", "-layout", "-enc", "UTF-8", str(path), "-")
                self.pages = raw.count(b"\f")  # pdftotext ends every page with one
                self._text = clean(raw.decode("utf-8", errors="replace"))
        return self._text

    def ocr(self) -> list[str]:
        """The text as OCR reads it: one pass per resolution for a PDF, one for an image."""
        if self._ocr is None:
            if not (self.is_pdf or self.is_image):
                self._ocr = []
                return self._ocr
            start = time.monotonic()
            with telemetry.span("ocr", **{"ha_importer.image": self.is_image}) as current:
                self._ocr = self._read_ocr()
                current.set_attribute("ha_importer.ocr.passes", len(self._ocr))
                current.set_attribute("ha_importer.pages", self.pages)
            telemetry.ocr_duration.record(time.monotonic() - start)
        return self._ocr

    def _read_ocr(self) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="ha-importer-") as tmp:
            folder = Path(tmp)
            if self.is_image:
                image = folder / ("in.png" if self.content_type == "image/png" else "in.jpg")
                image.write_bytes(self.data)
                self.pages = 1
                return [clean(tesseract(image))]
            pdf = folder / "in.pdf"
            pdf.write_bytes(self.data)

            def one_pass(dpi: int) -> str:
                with telemetry.span("ocr pass", **{"ha_importer.ocr.dpi": dpi}) as current:
                    prefix = folder / f"r{dpi}"
                    run("pdftoppm", "-r", str(dpi), "-gray", "-png", str(pdf), str(prefix), dpi=dpi)
                    pages = sorted(folder.glob(f"r{dpi}-*.png"), key=_page_number)
                    current.set_attribute("ha_importer.pages", len(pages))
                    self.pages = max(self.pages, len(pages))
                    return clean("\n".join(tesseract(p, dpi) for p in pages))

            with ThreadPoolExecutor(max_workers=len(OCR_DPI)) as pool:
                return list(pool.map(telemetry.in_context(one_pass), OCR_DPI))

    def readable(self) -> tuple[str, str]:
        """The best single text of the document and how it was read: the text layer
        when there is one, else the middle OCR pass."""
        text = self.text_layer()
        if has_text(text):
            return text, "text layer"
        passes = self.ocr()
        if not passes:
            return "", ""
        return passes[len(passes) // 2], "OCR"
