"""What an import would do: for every record, where it lands in Health Assistant, or why not.

The destination follows the same rules the import itself runs (phr_sync): the types
Health Assistant's bundle import stores, the ones carried as clinical events, visit
notes and files. Each record that would be sent is also run through the import's own
fitting (``phr_sync.transform.to_ha_entries``) and validated as FHIR R4B, as Health
Assistant does before it stores anything: one invalid resource makes it refuse the
whole bundle, so a record that would fail is shown as not imported, with the reason,
and left out.

A file kept in the export as a Binary and linked from a DocumentReference or a
DiagnosticReport is inlined first (``phr_sync.documents.inline_binaries``, as a
yourphr-sync pass does): the record that links to it is what carries the bytes.
The plan never changes the extraction it is given; it is worked out again on every
page load.

Given what Health Assistant already has on the chart (``ha_importer.existing``), each
record it has is marked: already imported by this app (updated in place), or a
possible duplicate of a record from somewhere else.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Set
from dataclasses import dataclass, field
from typing import Any

from fhir.resources.R4B import get_fhir_model_class
from phr_sync import documents, extras
from phr_sync.transform import IMPORTABLE_TYPES, stable_id, to_ha_entries
from pydantic import ValidationError

from ha_importer import telemetry
from ha_importer.existing import Existing, Prepare
from ha_importer.model import Extraction, Item

_PLACES = {
    "Organization": "Facility (on the visit)",
    "Practitioner": "Doctor (on the visit)",
    "Encounter": "Visit",
    "Condition": "Condition (clinical event)",
    "AllergyIntolerance": "Allergy",
    "MedicationRequest": "Medication",
    "MedicationStatement": "Medication",
    "DiagnosticReport": "Lab report",
    "Device": "Device",
    "Communication": "Message",
    "Immunization": "Vaccination",
}
_OBSERVATIONS = {
    "laboratory": "Lab result (biomarker reading)",
    "vital-signs": "Vital sign (biomarker reading)",
    "social-history": "Social history (reading)",
}
PLACEHOLDER_PATIENT = "00000000-0000-4000-8000-000000000000"
LEFT_OUT = "left out by you"
FILE_BYTES = "the file's bytes: they go with the record that links to them"
NEEDS_FIX = "has a problem to fix first (below)"
REFUSED = "Health Assistant would refuse it (FHIR validation)"
OTHER_CHART = "the document is for someone else (confirm the chart above)"
LEFT_OUT_DUPLICATE = "left out: it may already be in Health Assistant (tick it to import)"
LEFT_OUT_UNLINKED = "left out: it would show nowhere in Health Assistant (tick it to import)"


@dataclass
class Row:
    item: Item
    destination: str
    imported: bool
    reason: str = ""
    # Whether the person's tick decides it: imported, left out by them, or held only
    # until they fix or confirm something. False when a rule keeps it out.
    choosable: bool = True
    # Why Health Assistant would refuse it (FHIR validation), shown with the item.
    errors: list[str] = field(default_factory=list)
    # What is sent: the item's resource, with a linked Binary's bytes filled in.
    resource: dict[str, Any] = field(default_factory=dict)
    # Health Assistant already has it (ha_importer.existing): "already imported: will
    # be updated", or "possible duplicate: ..." with ``duplicate`` set.
    already: str = ""
    duplicate: bool = False
    # Health Assistant's id of the document it already has, for a link ("" otherwise).
    already_document_id: str = ""
    # A reading: the Health Assistant biomarker it would be linked to, or why none
    # (``unlinked``: it would be stored but show on no chart or trend).
    biomarker: str = ""
    unlinked: bool = False
    # The biomarker's Health Assistant id, for a link to its page ("" when it would
    # be new: it has no page until the import creates it).
    biomarker_id: str = ""
    # What the importer does to the catalog first, so the reading links to a proper
    # biomarker (ha_importer.existing.Prepare); None when nothing.
    prepare: Prepare | None = None


@dataclass
class DocumentPlan:
    extraction: Extraction
    rows: list[Row]
    warnings: list[str] = field(default_factory=list)
    # The document is about someone other than the chart picked: nothing goes until
    # the person confirms the chart.
    patient_mismatch: str = ""

    @property
    def to_import(self) -> list[Row]:
        return [r for r in self.rows if r.imported]

    @property
    def duplicates(self) -> list[str]:
        """The keys of the records that may already be in Health Assistant from
        somewhere else: left out until the person ticks them."""
        return [r.item.key for r in self.rows if r.duplicate]

    @property
    def unlinked(self) -> list[str]:
        """The keys of the readings Health Assistant would keep with no biomarker."""
        return [r.item.key for r in self.rows if r.unlinked]

    @property
    def left_out_at_first(self) -> list[str]:
        """What starts unticked: possible duplicates and readings with no biomarker."""
        return [r.item.key for r in self.rows if r.duplicate or r.unlinked]

    @property
    def already_imported(self) -> int:
        """How many records an earlier import put there (updated in place)."""
        return sum(1 for r in self.rows if r.already and not r.duplicate)


def _category(resource: dict[str, Any]) -> str:
    for cat in resource.get("category") or []:
        for coding in (cat or {}).get("coding") or []:
            if coding.get("code"):
                return str(coding["code"])
    return ""


def _attachments(resource: dict[str, Any]) -> list[dict[str, Any]]:
    """A DocumentReference's or a DiagnosticReport's attachments."""
    if resource.get("resourceType") == "DiagnosticReport":
        found = resource.get("presentedForm") or []
    else:
        found = [(c or {}).get("attachment") for c in resource.get("content") or []]
    return [a for a in found if isinstance(a, dict)]


def _document_destination(resource: dict[str, Any]) -> tuple[str, str]:
    """``destination`` for a DocumentReference: a file, a note, or neither."""
    attachments = _attachments(resource)
    has_file = any(
        isinstance(a.get("data"), str)
        and a["data"]
        and documents.content_type(a.get("contentType")) in documents.EXTENSIONS
        for a in attachments
    )
    if has_file:
        return "Document (file on the chart)", ""
    if extras.note_text(resource) is not None:
        if (resource.get("context") or {}).get("encounter"):
            return "Visit note (added to the visit's notes)", ""
        return "Note (clinical event)", ""
    if any(a.get("url") and not a.get("data") for a in attachments):
        return "-", "the file is only linked, not included"
    return "-", "a note with no text and no file"


def destination(resource: dict[str, Any]) -> tuple[str, str]:
    """(where it goes, why not) for one resource; the reason is "" when it goes."""
    rtype = resource.get("resourceType", "")
    if rtype == "Observation":
        return _OBSERVATIONS.get(_category(resource), "Reading (biomarker)"), ""
    if rtype == "DocumentReference":
        return _document_destination(resource)
    if rtype in _PLACES:
        return _PLACES[rtype], ""
    if rtype in extras.EVENT_TYPES:
        return f"Clinical event: {extras.EVENT_TYPES[rtype]}", ""
    if rtype == "Patient":
        return "-", "the chart you picked stands for this person"
    return "-", f"Health Assistant has no place for {rtype}"


def _validation_errors(resources: list[dict[str, Any]], source_key: str) -> dict[str, str]:
    """``Type/id`` -> the first FHIR R4B validation error of each record that the
    bundle import would refuse, after the import's own fitting."""
    entries, _ = to_ha_entries(resources, source_key=source_key, patient_id=PLACEHOLDER_PATIENT)
    by_body_id = {
        stable_id(source_key, r["resourceType"], r["id"]): f"{r['resourceType']}/{r['id']}"
        for r in resources
    }
    out = {}
    for entry in entries:
        body = dict(entry["resource"])
        body.pop(extras.NOTES_FIELD, None)
        try:
            get_fhir_model_class(body["resourceType"]).model_validate(body)
        except (ValidationError, ValueError) as exc:
            first = str(exc).strip().split("\n")
            out[by_body_id[body["id"]]] = " ".join(first[:3])[:300]
    return out


def _inlined(items: list[Item]) -> list[dict[str, Any]]:
    """Each item's resource, with the bytes of a Binary it links to filled in."""
    resources = [i.resource for i in items]
    inlined = documents.inline_binaries(resources)
    if inlined is resources:  # no Binary in the document
        return resources
    filled = iter(inlined)  # the same records in the same order, less the Binaries
    return [r if r.get("resourceType") == "Binary" else next(filled) for r in resources]


def _linked_binaries(resources: list[dict[str, Any]]) -> set[str]:
    """``Binary/<id>`` of every Binary an attachment links to."""
    return {
        f"Binary/{bid}"
        for r in resources
        if r.get("resourceType") in ("DocumentReference", "DiagnosticReport")
        for a in _attachments(r)
        if (bid := documents.binary_id(a.get("url")))
    }


def _row(entry: Item, resource: dict[str, Any], linked: set[str], excluded: Set[str]) -> Row:
    where, why = destination(resource)
    if entry.key in linked:
        why = FILE_BYTES
    choosable = not why
    if not why and entry.blocked:
        why = NEEDS_FIX
    if not why and entry.key in excluded:
        why = LEFT_OUT
    return Row(entry, where, not why, why, choosable, resource=resource)


def _hold_invalid(rows: list[Row], source_key: str) -> None:
    """Take out what Health Assistant would refuse. Every record that has a place is
    checked, ticked or not, so that ticking one does not change whether it can be ticked."""
    placed = [r.resource for r in rows if r.choosable]
    importable = [r for r in placed if r["resourceType"] in IMPORTABLE_TYPES]
    errors = _validation_errors(importable, source_key) if importable else {}
    for row in rows:
        if row.item.key in errors:
            row.imported = row.choosable = False
            row.reason = REFUSED
            row.errors = [errors[row.item.key]]


def _check_patient(result: DocumentPlan, chart_birth_date: str, chart_confirmed: bool) -> None:
    """Hold everything back when the document is for someone born on another day."""
    extraction = result.extraction
    doc_dob = extraction.patient.birth_date
    if not doc_dob:
        if not extraction.file_only:
            result.warnings.append("The document gives no birth date to check the chart against.")
        return
    chart_dob = chart_birth_date[:10]
    if not chart_dob or doc_dob == chart_dob:
        return
    result.patient_mismatch = (
        f"The document is for {extraction.patient.name or 'someone'} born {doc_dob}; "
        f"the chart you picked was born {chart_dob}."
    )
    if chart_confirmed:
        return
    for row in result.rows:
        if row.imported:
            row.imported = False
            row.reason = OTHER_CHART


def _mark_existing(rows: list[Row], existing: Existing, source_key: str) -> None:
    """Say which records Health Assistant already has: ours (updated in place) or a
    possible duplicate. Only marks: leaving a duplicate out by default is the
    caller's first choice for the person (``excluded``), which they can change."""
    found = existing.matches([r.resource for r in rows], source_key)
    for row in rows:
        match = found.get(row.item.key)
        if match is None or row.destination == "-":
            continue
        row.already = match.text
        row.already_document_id = match.document_id
        row.duplicate = not match.ours
        if row.duplicate and row.reason == LEFT_OUT:
            row.reason = LEFT_OUT_DUPLICATE


def _mark_biomarkers(rows: list[Row], existing: Existing) -> None:
    """Say which biomarker each reading would be linked to, or that it would get none."""
    for row in rows:
        if row.resource.get("resourceType") != "Observation" or row.destination == "-":
            continue
        found = existing.biomarker(row.resource)
        if found is None:  # the catalog could not be read: the page says so once
            continue
        row.biomarker = found.text
        row.biomarker_id = found.id
        row.prepare = found.prepare
        row.unlinked = bool(found.problem)
        if row.unlinked and row.reason == LEFT_OUT:
            row.reason = LEFT_OUT_UNLINKED


def plan(
    extraction: Extraction,
    *,
    excluded: Set[str] = frozenset(),
    chart_birth_date: str = "",
    chart_confirmed: bool = False,
    existing: Existing | None = None,
) -> DocumentPlan:
    """Every record of one document, with where it goes or why it does not.

    ``existing``: what Health Assistant already has on the chart, to say which records
    are already there (none is said without it, as in the command line). ``extraction``
    is not changed.
    """
    with telemetry.span(
        "plan records", **{"ha_importer.existing": existing is not None}
    ) as current:
        resources = _inlined(extraction.items)
        linked = _linked_binaries(resources)
        rows = [
            _row(entry, resource, linked, excluded)
            for entry, resource in zip(extraction.items, resources, strict=True)
        ]
        _hold_invalid(rows, extraction.source_key)
        if existing is not None:
            _mark_existing(rows, existing, extraction.source_key)
            _mark_biomarkers(rows, existing)
        result = DocumentPlan(extraction, rows)
        _check_patient(result, chart_birth_date, chart_confirmed)
        current.set_attributes(_plan_counts(result))
        return result


# ---- telemetry: what a plan says, in words that carry nothing of the document --------

DESTINATIONS = frozenset(
    {
        *_PLACES.values(),
        *_OBSERVATIONS.values(),
        "Reading (biomarker)",
        "Document (file on the chart)",
        "Visit note (added to the visit's notes)",
        "Note (clinical event)",
        *(f"Clinical event: {label}" for label in extras.EVENT_TYPES.values()),
    }
)
OUTCOMES = (
    "imported",
    "no_place",
    "file_bytes",
    "invalid",
    "other_chart",
    "needs_fix",
    "duplicate",
    "no_biomarker",
    "left_out",
    "other",
)


def destination_slug(where: str) -> str:
    """A destination as a short word: one of a closed set, never the record's text."""
    if where == "-":
        return "none"
    if where not in DESTINATIONS:
        return "other"
    return re.sub(r"[^a-z0-9]+", "_", where.lower()).strip("_")


_REASONS = {
    FILE_BYTES: "file_bytes",
    REFUSED: "invalid",
    OTHER_CHART: "other_chart",
    NEEDS_FIX: "needs_fix",
    LEFT_OUT_DUPLICATE: "duplicate",
    LEFT_OUT_UNLINKED: "no_biomarker",
    LEFT_OUT: "left_out",
}


def outcome(row: Row) -> str:
    """Imported, or why not, as one of :data:`OUTCOMES`."""
    if row.imported:
        return "imported"
    if row.destination == "-":
        return "no_place"
    return _REASONS.get(row.reason, "other")


def _plan_counts(result: DocumentPlan) -> dict[str, Any]:
    where = Counter(destination_slug(r.destination) for r in result.rows)
    why = Counter(outcome(r) for r in result.rows)
    return {
        "ha_importer.records": len(result.rows),
        "ha_importer.patient_mismatch": bool(result.patient_mismatch),
        **telemetry.counts("destination", dict(where)),
        **telemetry.counts("outcome", dict(why)),
    }


telemetry.redact.allow("destination", {destination_slug(d) for d in DESTINATIONS})
telemetry.redact.allow("destination", ("none", "other"))
telemetry.redact.allow("outcome", OUTCOMES)
