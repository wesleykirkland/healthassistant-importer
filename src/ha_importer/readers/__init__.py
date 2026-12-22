"""Readers: each knows one kind of document and turns it into FHIR records.

To support a new layout, add a module with a class that has

    name: str
    def matches(self, doc: Document) -> bool
    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction

and put it in READERS above :class:`FileOnly`, which takes any PDF or image no other
reader claims. The first reader whose ``matches`` answers True reads the document.
"""

from __future__ import annotations

from typing import Protocol

from ha_importer.config import Settings, Source
from ha_importer.document import Document, ReadError
from ha_importer.model import Extraction
from ha_importer.readers.athenapractice import AthenaPractice
from ha_importer.readers.fhir_json import FhirJson
from ha_importer.readers.file_only import FileOnly


class Reader(Protocol):
    name: str

    def matches(self, doc: Document) -> bool: ...

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction: ...


READERS: tuple[Reader, ...] = (FhirJson(), AthenaPractice(), FileOnly())


def read(doc: Document, source: Source, settings: Settings) -> Extraction:
    """The document read by the first reader that knows it."""
    for reader in READERS:
        if reader.matches(doc):
            return reader.read(doc, source, settings)
    raise ReadError(
        f"{doc.filename}: not a PDF, an image or FHIR JSON ({doc.content_type}); nothing to read"
    )
