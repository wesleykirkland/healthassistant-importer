"""Record ids: the same document always gives the same ids.

Health Assistant keeps a re-imported record on the same row only when its id is the
same UUID (phr_sync.transform.stable_id, from a source key, a type and an id). The
ids here are derived from what a record *is* (provider, chart number, date, test),
never from the file's bytes, so a reprinted or re-downloaded copy of a document
updates the records the first copy made instead of adding a second set.
"""

from __future__ import annotations

import hashlib
import re

from ha_importer.config import Source


def source_key(source: Source) -> str:
    """The namespace of every record id from one provider."""
    return f"ha-importer:{source.id}"


def record_id(*parts: str) -> str:
    """A FHIR id (at most 64 characters of [A-Za-z0-9.-]) for what ``parts`` name."""
    normal = "\x1f".join(re.sub(r"\s+", " ", p.strip().lower()) for p in parts)
    return hashlib.sha256(normal.encode()).hexdigest()[:40]
