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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fhir.resources.R4B import get_fhir_model_class
from phr_sync import documents, extras
from phr_sync.transform import IMPORTABLE_TYPES, stable_id, to_ha_entries
from pydantic import ValidationError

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


def destination(resource: dict[str, Any]) -> tuple[str, str]:
    """(where it goes, why not) for one resource; the reason is "" when it goes."""
    rtype = resource.get("resourceType", "")
    if rtype == "Observation":
        return _OBSERVATIONS.get(_category(resource), "Reading (biomarker)"), ""
    if rtype == "DocumentReference":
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


def plan(
    extraction: Extraction,
    *,
    excluded: set[str] | frozenset[str] = frozenset(),
    chart_birth_date: str = "",
    chart_confirmed: bool = False,
) -> DocumentPlan:
    """Every record of one document, with where it goes or why it does not.

    ``extraction`` is not changed.
    """
    resources = _inlined(extraction.items)
    linked = _linked_binaries(resources)
    rows: list[Row] = []
    for entry, resource in zip(extraction.items, resources, strict=True):
        where, why = destination(resource)
        if entry.key in linked:
            why = "the file's bytes: they go with the record that links to them"
        choosable = not why
        if not why and entry.blocked:
            why = "has a problem to fix first (below)"
        if not why and entry.key in excluded:
            why = "left out by you"
        rows.append(Row(entry, where, not why, why, choosable, resource=resource))

    # Every record that has a place is checked, ticked or not, so that ticking one
    # does not change whether it can be ticked.
    placed = [r.resource for r in rows if r.choosable]
    importable = [r for r in placed if r["resourceType"] in IMPORTABLE_TYPES]
    errors = _validation_errors(importable, extraction.source_key) if importable else {}
    for row in rows:
        if row.item.key in errors:
            row.imported = row.choosable = False
            row.reason = "Health Assistant would refuse it (FHIR validation)"
            row.errors = [errors[row.item.key]]

    result = DocumentPlan(extraction, rows)
    doc_dob = extraction.patient.birth_date
    if doc_dob and chart_birth_date and doc_dob != chart_birth_date[:10]:
        result.patient_mismatch = (
            f"The document is for {extraction.patient.name or 'someone'} born {doc_dob}; "
            f"the chart you picked was born {chart_birth_date[:10]}."
        )
        if not chart_confirmed:
            for row in result.rows:
                if row.imported:
                    row.imported = False
                    row.reason = "the document is for someone else (confirm the chart above)"
    if not doc_dob and not extraction.file_only:
        result.warnings.append("The document gives no birth date to check the chart against.")
    return result
