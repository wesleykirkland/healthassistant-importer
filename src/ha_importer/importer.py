"""Sending what was confirmed to Health Assistant.

The same steps a yourphr-sync pass runs for one source (phr_sync.sync), on the
records of one document:

0. the biomarkers the readings should link to (ha_importer.existing.Prepare): where
   Health Assistant would add one named as the lab printed the test and in no
   category, the importer creates it first, named and filed by LOINC's table, or adds
   the printed name to a household biomarker of the same test, and gives a biomarker
   it creates the range printed with the reading (ha_importer.ranges). A failure here
   is a warning: Health Assistant then adds its own, as it would have, and that one
   gets the printed range after the import (Health Assistant 0.17.1 refuses a
   Manager's biomarker writes, but not a range);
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

import httpx
from phr_sync import documents, extras
from phr_sync.clients import HealthAssistant, SyncError
from phr_sync.doctors import DoctorMap
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, sync_extras
from phr_sync.transform import to_ha_entries, transaction_bundles

from ha_importer import biomarkers as rules
from ha_importer import catalog, existing, fhir, logs, ranges, telemetry
from ha_importer.codes import LOINC

log = logging.getLogger(__name__)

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
    # Biomarkers the importer created, or gave a reading's name as an alias, first.
    prepared: list[str] = field(default_factory=list)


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
    prepare: list[existing.Prepare] | None = None,
) -> Outcome:
    """Import ``resources`` (one document's confirmed records) onto ``patient_id``.

    ``read_documents``: Health Assistant reads uploaded files itself (OCR + AI
    extraction); only for files nothing else was read from. ``zone``: where the
    documents' bare dates are days (Health Assistant reads a bare date as UTC);
    UTC when not given. ``prepare``: what to make ready in the biomarker catalog
    first (ha_importer.existing.Prepare).
    """
    outcome = Outcome(ok=True)
    capture = _Capture()
    logger = logging.getLogger("phr_sync")
    logger.addHandler(capture)
    previous, propagate = logger.level, logger.propagate
    logger.setLevel(logging.INFO)
    # Its lines name doctors and records: kept for the result page, never passed on.
    logger.propagate = False
    attrs = {"ha_importer.resources": len(resources), "ha_importer.read_documents": read_documents}
    with telemetry.span("import document", **attrs) as current:
        try:
            sent = fhir.localize_dates(copy.deepcopy(resources), zone or ZoneInfo("UTC"))
            late = _prepare(ha, prepare, outcome) if prepare else None
            _run(ha, sent, source_key, patient_id, read_documents, outcome)
            if late is not None and late.wanted:
                _late_ranges(ha, late, outcome)
        except SyncError as exc:
            telemetry.fail(current, exc)
            telemetry.import_failures.add(1, {"stage": "http"})
            outcome.ok = False
            outcome.errors.append(str(exc))
        finally:
            logger.removeHandler(capture)
            logger.setLevel(previous)
            logger.propagate = propagate
            outcome.log = capture.lines
        _summarize(current, outcome)
    return outcome


def _summarize(current: telemetry.Span, outcome: Outcome) -> None:
    """The outcome in counts: on the span, and as the one log line of the import."""
    counts = {
        "created": outcome.created,
        "updated": outcome.updated,
        "errors": len(outcome.errors),
        "warnings": len(outcome.warnings),
        "log_lines": len(outcome.log),
    }
    current.set_attributes({"ha_importer.ok": outcome.ok, **telemetry.counts("import", counts)})
    if not outcome.ok:
        telemetry.fail(current)
    log.info(
        "import %s: %d created, %d updated, %d errors, %d warnings (%d lines kept for the page)",
        logs.Safe("ok" if outcome.ok else "failed"),
        *counts.values(),
    )


@dataclass
class _Late:
    """Ranges for biomarkers the importer could not create: Health Assistant makes
    them on import, and they get the printed range then."""

    units: dict[str, str]
    wanted: list[existing.Prepare] = field(default_factory=list)


def _prepare(ha: HealthAssistant, wanted: list[existing.Prepare], outcome: Outcome) -> _Late | None:
    """Create or alias each reading's biomarker (see the module docstring), against
    the catalog as it is now: one made by an earlier document of the batch, or
    meanwhile, is used as it is."""
    with telemetry.span("prepare biomarkers", **{"ha_importer.wanted": len(wanted)}) as current:
        counts = {"created": 0, "aliased": 0, "failed": 0, "already": 0}
        counts |= {"ranged": 0, "range_failed": 0, "refused": 0, "left": 0}
        try:
            found = catalog.read_catalog(ha)
            creates = [p for p in wanted if not p.alias_for]
            concepts = catalog.read_concepts(ha) if creates else {}
            units = catalog.read_units(ha) if any(p.range for p in creates) else {}
        except (SyncError, ValueError, httpx.HTTPError) as exc:
            outcome.warnings.append(
                f"biomarkers not prepared ({_why(exc)}): Health Assistant adds them"
            )
            telemetry.fail(current, exc)
            return None
        # One create per code (its other readings link by it); one alias per name.
        unique = {
            (p.code, p.alias_for, rules.fold(p.text) if p.alias_for else ""): p for p in wanted
        }
        late = _Late(units)
        for p in unique.values():
            # Once Health Assistant fails on a catalog write (0.17.1 does on every
            # one), the rest are left to it: one warning, not one per biomarker.
            done = (
                ["left"]
                if counts["refused"]
                else _prepare_one(ha, p, found, (concepts, units), outcome)
            )
            if done[0] in ("failed", "refused", "left") and p.range is not None and not p.alias_for:
                late.wanted.append(p)
            for what in done:
                counts[what] += 1
        current.set_attributes(telemetry.counts("biomarkers", counts))
        return late


def _why(exc: Exception) -> str:
    return str(exc) if isinstance(exc, (SyncError, ValueError)) else type(exc).__name__


def _late_ranges(ha: HealthAssistant, late: _Late, outcome: Outcome) -> None:
    """The printed range for each biomarker Health Assistant made on import in place
    of one the importer could not create: its household biomarker of the code, when
    that has no range yet."""
    attrs = {"ha_importer.wanted": len(late.wanted)}
    with telemetry.span("range new biomarkers", **attrs) as current:
        counts = {"ranged": 0, "range_failed": 0, "not_found": 0}
        try:
            found = catalog.read_catalog(ha)
        except (SyncError, ValueError, httpx.HTTPError) as exc:
            outcome.warnings.append(f"printed ranges not added ({_why(exc)})")
            telemetry.fail(current, exc)
            return
        for p in late.wanted:
            row = next((b for b in found if b.get("tenant_id") and b.get("code") == p.code), None)
            if row is None or ranges.has_range(row):
                counts["not_found"] += 1
                continue
            counts[_range(ha, row, p, late.units, outcome)] += 1
        current.set_attributes(telemetry.counts("biomarkers", counts))


def _prepare_one(
    ha: HealthAssistant,
    p: existing.Prepare,
    found: list[dict[str, Any]],
    ids: tuple[dict[str, str], dict[str, str]],
    outcome: Outcome,
) -> list[str]:
    """What was done, as counts' keys."""
    concepts, units = ids
    reading = {"code": {"text": p.text, "coding": [{"system": LOINC, "code": p.code}]}}
    try:
        if p.alias_for:
            return [_alias(ha, p, found, outcome)]
        if not existing.biomarker_for(reading, found).new:
            return ["already"]  # made since the page was read: Health Assistant links it
        category = concepts.get(p.category, "")
        body = {
            "name": p.name,
            "coding_system": "loinc",
            "code": p.code,
            "aliases": rules.merged_aliases([], [p.text], p.name),
            "value_type": "quantity",
            "is_telemetry": p.telemetry,
            **(catalog.category_body(p.category, category) if p.category else {}),
        }
        made = catalog.create(ha, body)
        found.append(made)
        outcome.prepared.append(f"created biomarker \u201c{p.name}\u201d for \u201c{p.text}\u201d")
    except SyncError as exc:
        if isinstance(exc, catalog.Refused) and exc.status >= 500:
            outcome.warnings.append(
                f"Health Assistant failed to make or name biomarkers ({exc}): it adds its "
                "own on import, named as printed, and they get the printed ranges"
            )
            return ["refused"]
        outcome.warnings.append(
            f"could not prepare the biomarker for \u201c{p.text}\u201d ({exc}): "
            "Health Assistant adds one itself"
        )
        return ["failed"]
    return ["created", *([_range(ha, made, p, units, outcome)] if p.range else [])]


def _range(
    ha: HealthAssistant,
    made: dict[str, Any],
    p: existing.Prepare,
    units: dict[str, str],
    outcome: Outcome,
) -> str:
    """The new biomarker's own range, from the reading's printed one (see
    ha_importer.ranges); a warning when it cannot be added."""
    assert p.range is not None
    shown = p.range.shown()
    name = str(made.get("name") or p.name)
    # No unit printed: a row with none, for a biomarker made from a reading with none.
    known = bool(ranges.unit_id(p.range, units)) or not p.range.unit
    try:
        unit_id = catalog.ensure_unit(ha, units, p.range) if p.range.unit else None
        if not known:
            symbol = (ranges.new_unit(p.range) or {}).get("symbol", p.range.unit)
            outcome.prepared.append(f"added unit \u201c{symbol}\u201d to Health Assistant")
        catalog.add_range(ha, str(made["id"]), p.range.body(unit_id))
    except SyncError as exc:
        why = str(exc)
    else:
        outcome.prepared.append(f"range {shown} for \u201c{name}\u201d, from this report")
        return "ranged"
    outcome.warnings.append(f"range {shown} not added to \u201c{name}\u201d ({why})")
    return "range_failed"


def _alias(
    ha: HealthAssistant, p: existing.Prepare, found: list[dict[str, Any]], outcome: Outcome
) -> str:
    row = next((b for b in found if str(b.get("id")) == p.alias_for), None)
    if row is None:
        raise SyncError("the biomarker is gone")
    current = [str(a) for a in row.get("aliases") or []]
    aliases = rules.merged_aliases(current, [p.text], str(row.get("name") or ""))
    if aliases == current:
        return "already"
    row.update(catalog.patch(ha, p.alias_for, {"aliases": aliases}))
    name = row.get("name")
    outcome.prepared.append(f"added \u201c{p.text}\u201d to biomarker \u201c{name}\u201d")
    return "aliased"


def _bundle(ha: HealthAssistant, i: int, bundle: dict[str, Any], outcome: Outcome) -> bool:
    """One chunk into Health Assistant; False when it stored nothing (rejected)."""
    attrs = {"ha_importer.chunk": i, "ha_importer.entries": len(bundle.get("entry") or [])}
    with telemetry.span("import bundle", **attrs) as current:
        result = ha.import_bundle(f"ha-importer-{i}.json", bundle)
        created = sum((result.get("created_resources") or {}).values())
        updated = sum((result.get("updated_resources") or {}).values())
        outcome.created += created
        outcome.updated += updated
        errors = [str(e) for e in result.get("errors") or []]
        outcome.errors.extend(errors)
        outcome.warnings.extend(str(w) for w in result.get("warnings") or [])
        current.set_attributes(
            telemetry.counts(
                "import", {"created": created, "updated": updated, "errors": len(errors)}
            )
        )
        if errors and not (created or updated):
            # Health Assistant validates the whole bundle first; nothing was stored.
            telemetry.fail(current)
            telemetry.import_failures.add(1, {"stage": "bundle"})
            return False
        return True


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
    bundles = transaction_bundles(entries, CHUNK)
    telemetry.trace.get_current_span().set_attribute("ha_importer.chunks", len(bundles))
    for i, bundle in enumerate(bundles):
        if not _bundle(ha, i, bundle, outcome):
            outcome.ok = False
            return
    cfg = Config.from_env(
        {
            "PHR_SYNC_HA_PATIENT_ID": patient_id,
            "PHR_SYNC_DOCUMENTS_PER_PASS": "1000",
            "PHR_SYNC_DOCUMENTS_EXTRACT": "true" if read_documents else "",
        }
    )
    # phr_sync's spans (clinical events, visits, documents) nest under the import's.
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
        telemetry.import_failures.add(1, {"stage": "follow_up"})
        outcome.ok = False
        outcome.errors.append("a follow-up step failed (events, visits or documents): see the log")
