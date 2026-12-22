"""What a reader found in one document, before anything is sent anywhere.

Every reader (``ha_importer.readers``) turns a document into FHIR R4 resources,
the common currency: Health Assistant's bundle import reads FHIR, and the rules
for fitting each resource to that import already exist (yourphr-sync's
``phr_sync`` package). Each resource is wrapped in an :class:`Item` that carries
what a person needs to judge it on the confirmation screen: a label, the value as
read, the text it came from, and any problem found while reading it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Level = Literal["error", "warning", "info"]


@dataclass
class Issue:
    """A problem found while reading. An error keeps the item out of the import
    until it is corrected or confirmed on the confirmation screen."""

    level: Level
    message: str


@dataclass
class Item:
    """One FHIR resource a reader made."""

    section: str  # where it was found: "Lab results", "Vital signs", ...
    label: str  # "Potassium"
    value: str  # "3.3 mEq/L (low; range 3.5-5.0)"
    resource: dict[str, Any]
    issues: list[Issue] = field(default_factory=list)
    source: str = ""  # the text it was read from
    # A lab result whose number can be corrected on the confirmation screen
    # (ha_importer.labs.correct).
    correctable: bool = False
    # What a correction needs to re-check the item (ha_importer.labs.correct).
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.resource['resourceType']}/{self.resource['id']}"

    @property
    def blocked(self) -> bool:
        return any(i.level == "error" for i in self.issues)


@dataclass
class Skipped:
    """Something in the document that does not become a record of its own, and why."""

    section: str
    reason: str
    text: str = ""


@dataclass
class PatientOnDocument:
    """Who the document says it is about, to check against the chart picked."""

    name: str = ""
    birth_date: str = ""  # YYYY-MM-DD
    chart_number: str = ""  # the provider's own patient number


@dataclass
class Extraction:
    """One document, read."""

    reader: str  # the reader's name
    kind: str  # "Lab report", "Office visit", "Document"
    title: str
    date: str  # YYYY-MM-DD, or "" when the document gives none
    source_key: str  # the namespace every record id is derived from (ha_importer.ids)
    patient: PatientOnDocument
    items: list[Item]
    skipped: list[Skipped] = field(default_factory=list)
    how_read: str = ""  # "text layer", "OCR, 3 passes", "FHIR JSON"
    # Only the file is kept (no reader understood it): Health Assistant may read it
    # itself (OCR + AI extraction) when the person asks for that.
    file_only: bool = False
