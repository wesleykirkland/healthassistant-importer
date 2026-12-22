"""What every reader is: see :mod:`ha_importer.readers`."""

from __future__ import annotations

from typing import Protocol

from ha_importer.config import Settings, Source
from ha_importer.document import Document
from ha_importer.model import Extraction


class Reader(Protocol):
    name: str

    def matches(self, doc: Document) -> bool: ...

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction: ...
