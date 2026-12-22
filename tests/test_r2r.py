"""Read to records (R2R): every fixture document in tests/data, read and planned the way
`ha-importer read` does, against what it read as last time (tests/data/<name>.r2r.json).

The fixtures are made up (tests/data/make_pdfs.py) and kept with Git LFS. After a
change that is meant to alter what they read as, rewrite the snapshots and review the
diff:

    UPDATE_R2R=1 uv run pytest tests/test_r2r.py
"""

from __future__ import annotations

import base64
import functools
import hashlib
import json
import os
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

from ha_importer import preview, readers
from ha_importer.config import Settings, Source
from ha_importer.document import Document
from ha_importer.readers import file_only

DATA = Path(__file__).resolve().parent / "data"
FIXTURES = sorted(p for p in DATA.iterdir() if p.suffix in {".pdf", ".png"})
SOURCE = Source("example-family", "Example Family Medicine")
SETTINGS = Settings(timezone="America/New_York")
UPDATE = os.environ.get("UPDATE_R2R") == "1"
LFS_POINTER = b"version https://git-lfs"

TEXT = "athena-labs-text.pdf"
SCANS = ["athena-labs-scan.pdf", "athena-labs-scan-lowres.pdf"]


class _FixedDate(date):
    """A document no reader knows is dated the day it is read: pin that day."""

    @classmethod
    def today(cls) -> _FixedDate:
        return cls(2025, 3, 10)


def _attachments(node: Any) -> Any:
    """The resource with each attachment's bytes as their length and hash: the
    snapshot stays small, and still changes when the bytes do."""
    if isinstance(node, list):
        return [_attachments(v) for v in node]
    if not isinstance(node, dict):
        return node
    out = {k: _attachments(v) for k, v in node.items()}
    attachment = out.get("attachment")
    if isinstance(attachment, dict) and isinstance(attachment.get("data"), str):
        raw = base64.b64decode(attachment["data"])
        out["attachment"] = {
            **attachment,
            "data": f"<{len(raw)} bytes, sha256 {hashlib.sha256(raw).hexdigest()}>",
        }
    return out


def _bytes(path: Path) -> bytes:
    data = path.read_bytes()
    if data.startswith(LFS_POINTER):
        pytest.fail(
            f"{path.name} is a Git LFS pointer, not the document: run `git lfs pull` "
            "(Git LFS installed: `git lfs install`)",
            pytrace=False,
        )
    return data


@functools.cache
def snapshot(name: str) -> dict[str, Any]:
    """What one fixture reads as: the fields a person checks on the confirmation screen."""
    with mock.patch.object(file_only, "date", _FixedDate):
        extraction = readers.read(Document(name, _bytes(DATA / name)), SOURCE, SETTINGS)
    plan = preview.plan(extraction)
    return {
        "reader": extraction.reader,
        "kind": extraction.kind,
        "title": extraction.title,
        "date": extraction.date,
        "how_read": extraction.how_read,
        "patient": asdict(extraction.patient),
        "rows": [
            {
                "section": r.item.section,
                "label": r.item.label,
                "value": r.item.value,
                "destination": r.destination,
                "imported": r.imported,
                "reason": r.reason,
                "issues": [asdict(i) for i in r.item.issues],
                "resource": _attachments(r.item.resource),
            }
            for r in plan.rows
        ],
        "skipped": [asdict(s) for s in extraction.skipped],
    }


def _golden(name: str) -> Path:
    return DATA / f"{Path(name).stem}.r2r.json"


def test_every_snapshot_has_its_document() -> None:
    assert FIXTURES, "no fixture documents in tests/data"
    stems = {p.stem for p in FIXTURES}
    orphans = [g.name for g in DATA.glob("*.r2r.json") if g.name[: -len(".r2r.json")] not in stems]
    assert not orphans, f"snapshots of documents that are gone: {orphans}"


@pytest.mark.parametrize("name", [p.name for p in FIXTURES])
def test_reads_as_before(name: str) -> None:
    got = json.dumps(snapshot(name), indent=2, ensure_ascii=False) + "\n"
    golden = _golden(name)
    if UPDATE:
        golden.write_text(got, encoding="utf-8")
        return
    if not golden.exists():
        pytest.fail(
            f"no {golden.name}: run `UPDATE_R2R=1 uv run pytest tests/test_r2r.py`",
            pytrace=False,
        )
    assert json.loads(got) == json.loads(golden.read_text(encoding="utf-8")), (
        f"{name} reads differently from {golden.name}; if that is intended, "
        "rewrite it with `UPDATE_R2R=1 uv run pytest tests/test_r2r.py` and review the diff"
    )


def _records(name: str) -> dict[str, Any]:
    """The snapshot without what is meant to differ between a scan and its text layer.
    The title is left out too: it is the report's header line, and tesseract reads its
    "A1c" as "Aic" on the 150 dpi scan in every pass (each file's own snapshot keeps it)."""
    snap = {k: v for k, v in snapshot(name).items() if k not in {"how_read", "title"}}
    snap["rows"] = [r for r in snap["rows"] if r["section"] != "Original document"]
    return snap


@pytest.mark.parametrize("scan", SCANS)
def test_scan_reads_as_its_text_layer(scan: str) -> None:
    """The same lab report, printed and scanned, reads to the same records."""
    assert _records(scan) == _records(TEXT)
