"""FHIR R4 JSON: a Bundle (any type) or a single resource, as a portal or app exports it.

The resources are taken as they are; only the Patient is left out (the chart picked
on the confirmation screen stands for the person). Ids in the file are kept, under
the source's namespace, so importing the same export again updates the same rows.
"""

from __future__ import annotations

import json
from typing import Any

from phr_sync.transform import _concept_text

from ha_importer.config import Settings, Source
from ha_importer.document import FHIR_JSON, Document
from ha_importer.ids import record_id, source_key
from ha_importer.model import Extraction, Issue, Item, PatientOnDocument, Skipped
from ha_importer.readers.base import Reader

_SECTIONS = {
    "Observation": "Results and readings",
    "DiagnosticReport": "Reports",
    "Encounter": "Visits",
    "Condition": "Conditions",
    "MedicationStatement": "Medications",
    "MedicationRequest": "Medications",
    "AllergyIntolerance": "Allergies",
    "Immunization": "Vaccinations",
    "Procedure": "Procedures",
    "Practitioner": "Providers",
    "Organization": "Providers",
}


def _resources(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, dict) and data.get("resourceType") == "Bundle":
        return [
            e["resource"]
            for e in data.get("entry") or []
            if isinstance(e, dict) and isinstance(e.get("resource"), dict)
        ]
    if isinstance(data, dict) and isinstance(data.get("resourceType"), str):
        return [data]
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict) and isinstance(r.get("resourceType"), str)]
    return []


def _label(r: dict[str, Any]) -> str:
    for key in ("code", "type", "medicationCodeableConcept", "vaccineCode", "relationship"):
        value = r.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        text = _concept_text(value)
        if text:
            return text
    name = r.get("name")
    if isinstance(name, str):
        return name
    if isinstance(name, list) and name and isinstance(name[0], dict):
        return (
            name[0].get("text")
            or " ".join([*(name[0].get("given") or []), name[0].get("family") or ""]).strip()
        )
    return r["resourceType"]


def _value(r: dict[str, Any]) -> str:
    q = r.get("valueQuantity")
    if isinstance(q, dict) and "value" in q:
        return f"{q.get('comparator', '')}{q['value']} {q.get('unit') or q.get('code') or ''}"
    for key in ("valueString", "effectiveDateTime", "onsetDateTime", "date", "authoredOn"):
        if isinstance(r.get(key), str):
            return r[key]
    period = r.get("period")
    if isinstance(period, dict):
        return str(period.get("start") or period.get("end") or "")
    concept = _concept_text(r.get("valueCodeableConcept"))
    return concept or ""


def _patient(resources: list[dict[str, Any]]) -> PatientOnDocument:
    p = next((r for r in resources if r.get("resourceType") == "Patient"), None)
    if p is None:
        return PatientOnDocument()
    return PatientOnDocument(
        name=_label(p) if p.get("name") else "",
        birth_date=str(p.get("birthDate") or ""),
    )


class FhirJson(Reader):
    name = "FHIR JSON"

    def matches(self, doc: Document) -> bool:
        if doc.content_type != FHIR_JSON:
            return False
        return bool(_resources(json.loads(doc.data)))

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction:
        resources = _resources(json.loads(doc.data))
        items, skipped = [], []
        for n, r in enumerate(resources):
            rtype = r["resourceType"]
            if rtype == "Patient":
                skipped.append(
                    Skipped("Patient", "the chart you pick stands for this person", _label(r))
                )
                continue
            resource = dict(r)
            issues = []
            if not isinstance(r.get("id"), str) or not r["id"]:
                # No id: one from its content, so a re-import still lands on the same row.
                resource["id"] = record_id(
                    "fhir", rtype, json.dumps(r, sort_keys=True, separators=(",", ":"))
                )
                issues.append(Issue("info", f"no id in the file (#{n + 1}): one was made up"))
            items.append(
                Item(
                    section=_SECTIONS.get(rtype, rtype),
                    label=_label(r),
                    value=_value(r),
                    resource=resource,
                    issues=issues,
                )
            )
        return Extraction(
            reader=self.name,
            kind="FHIR export",
            title=doc.filename,
            date="",
            source_key=source_key(source),
            patient=_patient(resources),
            items=items,
            skipped=skipped,
            how_read="FHIR JSON",
        )
