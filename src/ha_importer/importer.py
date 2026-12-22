"""Sending what was confirmed to Health Assistant.

The same steps a yourphr-sync pass runs for one source (phr_sync.sync), on the
records of one document:

1. the bundle import (``POST /api/v1/import/fhir``) for the types it stores, each
   record fitted to what it reads and ``PUT`` under a stable id, so importing the
   same document again updates the same rows;
2. clinical events for what the bundle cannot carry (past surgeries, family history,
   notes without a visit), conditions linked back to their visit;
3. the visit's doctors and facility, which the Encounter import drops;
4. files (the original PDF) as documents on the chart, linked to the visit.

phr_sync's log lines of the import are kept and shown on the result page.
"""

from __future__ import annotations

import copy
import logging
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

from phr_sync import documents, extras
from phr_sync.clients import HealthAssistant, SyncError
from phr_sync.doctors import DoctorMap
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, sync_extras
from phr_sync.transform import to_ha_entries, transaction_bundles

from ha_importer import fhir

CHUNK = 500


@dataclass
class Outcome:
    ok: bool
    created: int = 0
    updated: int = 0
    errors: list[str] = field(default_factory=list)
    # What the bundle import warned about (a skipped type, a biomarker mapping that
    # failed). It does not report readings it linked to no biomarker.
    warnings: list[str] = field(default_factory=list)
    log: list[str] = field(default_factory=list)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname.lower()}: {record.getMessage()}")


def run(
    ha: HealthAssistant,
    resources: list[dict[str, Any]],
    *,
    source_key: str,
    patient_id: str,
    read_documents: bool = False,
    zone: ZoneInfo | None = None,
) -> Outcome:
    """Import ``resources`` (one document's confirmed records) onto ``patient_id``.

    ``read_documents``: Health Assistant reads uploaded files itself (OCR + AI
    extraction); only for files nothing else was read from. ``zone``: where the
    documents' bare dates are days (Health Assistant reads a bare date as UTC);
    UTC when not given.
    """
    outcome = Outcome(ok=True)
    capture = _Capture()
    logger = logging.getLogger("phr_sync")
    logger.addHandler(capture)
    previous = logger.level
    logger.setLevel(logging.INFO)
    try:
        sent = fhir.localize_dates(copy.deepcopy(resources), zone or ZoneInfo("UTC"))
        _run(ha, sent, source_key, patient_id, read_documents, outcome)
    except SyncError as exc:
        outcome.ok = False
        outcome.errors.append(str(exc))
    finally:
        logger.removeHandler(capture)
        logger.setLevel(previous)
        outcome.log = capture.lines
    return outcome


def _run(
    ha: HealthAssistant,
    resources: list[dict[str, Any]],
    source_key: str,
    patient_id: str,
    read_documents: bool,
    outcome: Outcome,
) -> None:
    xstats = extras.ExtrasStats()
    resources = extras.attach_notes(documents.inline_binaries(resources), xstats)
    entries, _ = to_ha_entries(resources, source_key=source_key, patient_id=patient_id)
    for i, bundle in enumerate(transaction_bundles(entries, CHUNK)):
        result = ha.import_bundle(f"ha-importer-{i}.json", bundle)
        created = sum((result.get("created_resources") or {}).values())
        updated = sum((result.get("updated_resources") or {}).values())
        outcome.created += created
        outcome.updated += updated
        errors = [str(e) for e in result.get("errors") or []]
        outcome.errors.extend(errors)
        outcome.warnings.extend(str(w) for w in result.get("warnings") or [])
        if errors and not (created or updated):
            # Health Assistant validates the whole bundle first; nothing was stored.
            outcome.ok = False
            return
    cfg = Config.from_env(
        {
            "PHR_SYNC_HA_PATIENT_ID": patient_id,
            "PHR_SYNC_DOCUMENTS_PER_PASS": "1000",
            "PHR_SYNC_DOCUMENTS_EXTRACT": "true" if read_documents else "",
        }
    )
    ok = sync_extras(
        cfg,
        Metrics(),
        sid="import",
        key=source_key,
        resources=resources,
        ha=ha,
        xstats=xstats,
        doctors=DoctorMap(),
    )
    if not ok:
        outcome.ok = False
        outcome.errors.append("a follow-up step failed (events, visits or documents): see the log")
