"""Tiny PDF and PNG writers for test fixtures (no dependencies beyond poppler).

``text_pdf`` writes pages of text with a real text layer (``pdftotext -layout`` reads
it back). ``image_pdf`` and ``png`` are pictures of the same text, for OCR: poppler
renders the text PDF (``pdftoppm -gray``, PGM out) and the pixels are wrapped in an
image-only PDF or a PNG.

Each run of a line separated by two or more spaces is placed at its own column
(its character offset times a fixed advance), so columns stay apart in any font.
"""

from __future__ import annotations

import re
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path

MARGIN = 36


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _assemble(objects: list[bytes]) -> bytes:
    """A PDF from numbered objects (1-based; 1 is the catalog)."""
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n".encode()
    out += f"startxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def _stream(data: bytes, extra: str = "") -> bytes:
    return f"<< /Length {len(data)} {extra}>>\nstream\n".encode() + data + b"\nendstream"


def _page_size(lines: list[str], size: float) -> tuple[int, int]:
    widest = max((len(line) for line in lines), default=1)
    width = int(2 * MARGIN + widest * 0.6 * size) + 1
    height = int(2 * MARGIN + max(len(lines), 1) * size * 1.4) + 1
    return width, height


def _content(lines: list[str], size: float, height: int) -> bytes:
    ops = []
    advance = 0.6 * size
    for n, line in enumerate(lines):
        y = height - MARGIN - (n + 1) * size * 1.4
        for run in re.finditer(r"\S+(?: \S+)*", line):
            x = MARGIN + run.start() * advance
            ops.append(f"BT /F1 {size} Tf {x:.2f} {y:.2f} Td ({_escape(run.group())}) Tj ET")
    return "\n".join(ops).encode("latin-1")


def text_pdf(pages: list[list[str]], *, font: str = "Courier", size: float = 9) -> bytes:
    """A PDF whose pages carry ``pages``' lines as text."""
    objects: list[bytes] = [b"", b""]  # catalog, pages: filled in below
    objects.append(f"<< /Type /Font /Subtype /Type1 /BaseFont /{font} >>".encode())
    kids = []
    for lines in pages:
        width, height = _page_size(lines, size)
        content = _content(lines, size, height)
        objects.append(_stream(content))
        content_n = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {width} {height}] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_n} 0 R >>".encode()
        )
        kids.append(f"{len(objects)} 0 R")
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    return _assemble(objects)


def _pgm(path: Path) -> tuple[int, int, bytes]:
    data = path.read_bytes()
    match = re.match(rb"P5\s+(\d+)\s+(\d+)\s+(\d+)\s", data)
    assert match, f"{path} is not a binary PGM"
    width, height = int(match[1]), int(match[2])
    return width, height, data[match.end() : match.end() + width * height]


def raster(pages: list[list[str]], *, dpi: int = 300, size: float = 11) -> list[tuple]:
    """Each page of ``pages`` (Helvetica) rendered by poppler: (width, height, gray bytes)."""
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        (folder / "in.pdf").write_bytes(text_pdf(pages, font="Helvetica", size=size))
        subprocess.run(
            ["pdftoppm", "-r", str(dpi), "-gray", str(folder / "in.pdf"), str(folder / "p")],
            check=True,
            capture_output=True,
        )
        files = sorted(folder.glob("p-*.pgm"), key=lambda p: int(p.stem.rsplit("-", 1)[1]))
        return [_pgm(f) for f in files]


def image_pdf(pages: list[list[str]], *, dpi: int = 300, size: float = 11) -> bytes:
    """A PDF that is only pictures of ``pages`` (no text layer), like a scan."""
    objects: list[bytes] = [b"", b""]
    kids = []
    for width, height, pixels in raster(pages, dpi=dpi, size=size):
        objects.append(
            _stream(
                zlib.compress(pixels),
                f"/Type /XObject /Subtype /Image /Width {width} /Height {height} "
                "/ColorSpace /DeviceGray /BitsPerComponent 8 /Filter /FlateDecode ",
            )
        )
        image_n = len(objects)
        w, h = width * 72 / dpi, height * 72 / dpi
        objects.append(_stream(f"q {w:.2f} 0 0 {h:.2f} 0 0 cm /Im1 Do Q".encode()))
        content_n = len(objects)
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {w:.2f} {h:.2f}] "
            f"/Resources << /XObject << /Im1 {image_n} 0 R >> >> "
            f"/Contents {content_n} 0 R >>".encode()
        )
        kids.append(f"{len(objects)} 0 R")
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>".encode()
    return _assemble(objects)


def _chunk(kind: bytes, data: bytes) -> bytes:
    body = kind + data
    return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))


def png(lines: list[str], *, dpi: int = 300, size: float = 11) -> bytes:
    """A grayscale PNG picture of ``lines``."""
    ((width, height, pixels),) = raster([lines], dpi=dpi, size=size)
    rows = b"".join(b"\x00" + pixels[y * width : (y + 1) * width] for y in range(height))
    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(rows))
        + _chunk(b"IEND", b"")
    )
