"""Any other PDF or image: kept as a document on the chart, nothing read out of it.

Health Assistant can read such a file itself (its OCR and AI extraction) when the
person ticks that on the confirmation screen; its results then show up in Health
Assistant for review there.
"""

from __future__ import annotations

import hashlib
from datetime import date

from ha_importer import fhir
from ha_importer.config import Settings, Source
from ha_importer.document import Document
from ha_importer.ids import record_id, source_key
from ha_importer.model import Extraction, Issue, Item, PatientOnDocument
from ha_importer.readers.base import Reader


class FileOnly(Reader):
    name = "file only"

    def matches(self, doc: Document) -> bool:
        return doc.is_pdf or doc.is_image

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction:
        text, how = doc.readable()
        first = next((line.strip() for line in text.split("\n") if line.strip()), "")
        title = first[:80] or doc.filename
        # The file's own hash: nothing else identifies a document no reader understands.
        digest = hashlib.sha256(doc.data).hexdigest()
        resource = fhir.document_reference(
            record_id("file", digest),
            kind=title,
            when=date.today().isoformat(),
            content=fhir.attachment(doc.data, doc.content_type, doc.filename),
        )
        item = Item(
            section="Original document",
            label=doc.filename,
            value=f"{doc.content_type}, {len(doc.data) // 1024 or 1} KB",
            resource=resource,
            issues=[
                Issue(
                    "info",
                    "no reader knows this layout: only the file is kept "
                    "(Health Assistant can read it if you tick that below)",
                )
            ],
            source=text[:600],
        )
        return Extraction(
            reader=self.name,
            kind="Document",
            title=title,
            date="",
            source_key=source_key(source),
            patient=PatientOnDocument(),
            items=[item],
            how_read=how or "not read",
            file_only=True,
        )
