"""Readers: each knows one kind of document and turns it into FHIR records.

To support a new layout, add a module with a subclass of :class:`readers.base.Reader`, which has

    name: str
    def matches(self, doc: Document) -> bool
    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction

and put it in READERS above :class:`LabReport`, which takes any PDF or image with lab
results in it no other reader claims, and :class:`FileOnly`, which takes any other.
The first reader whose ``matches`` answers True reads the document. A lab report in a
new layout may need no reader of its own: see ha_importer.labs for the layouts any
report is read in.
"""

from __future__ import annotations

from collections import Counter

from ha_importer import telemetry
from ha_importer.config import Settings, Source
from ha_importer.document import Document, ReadError
from ha_importer.model import Extraction
from ha_importer.readers.athenapractice import AthenaPractice
from ha_importer.readers.base import Reader
from ha_importer.readers.fhir_json import FhirJson
from ha_importer.readers.file_only import FileOnly
from ha_importer.readers.lab_report import AthenaPortal, LabReport

__all__ = ["READERS", "Reader", "read"]

READERS: tuple[Reader, ...] = (
    FhirJson(),
    AthenaPractice(),
    AthenaPortal(),
    LabReport(),
    FileOnly(),
)
# Telemetry names a reader by its class (its display name is for people).
telemetry.redact.allow("reader", (type(r).__name__ for r in READERS))


def how(extraction: Extraction) -> str:
    """How the document was read, as one of a few words."""
    text = extraction.how_read.lower()
    if text.startswith("ocr"):
        return "ocr"
    return {"text layer": "text_layer", "fhir json": "fhir_json"}.get(text, "none")


def read(doc: Document, source: Source, settings: Settings) -> Extraction:
    """The document read by the first reader that knows it."""
    attrs = {"ha_importer.content_type": doc.content_type, "ha_importer.bytes": len(doc.data)}
    with telemetry.span("read document", **attrs) as current:
        for reader in READERS:
            if reader.matches(doc):
                extraction = reader.read(doc, source, settings)
                _describe(current, type(reader).__name__, doc, extraction)
                return extraction
        raise ReadError(
            f"{doc.filename}: not a PDF, an image or FHIR JSON ({doc.content_type}); "
            "nothing to read"
        )


def _describe(current: telemetry.Span, reader: str, doc: Document, found: Extraction) -> None:
    """Counts of what was read, on the span and in the metrics: nothing read itself."""
    kind = how(found)
    levels = Counter(i.level for item in found.items for i in item.issues)
    current.set_attributes(
        {
            "ha_importer.reader": reader,
            "ha_importer.how": kind,
            "ha_importer.pages": doc.pages,
            "ha_importer.ocr.passes": len(doc._ocr or ()),
            "ha_importer.items": len(found.items),
            "ha_importer.skipped": len(found.skipped),
            "ha_importer.file_only": found.file_only,
            **telemetry.counts("issues", dict(levels)),
        }
    )
    telemetry.documents_read.add(1, {"reader": reader, "how": kind})
