"""Picking a reader; the FHIR JSON and file-only readers."""

from __future__ import annotations

import json
from datetime import date

import pdfgen
import pytest
import samples

from ha_importer import readers
from ha_importer.config import Settings, Source
from ha_importer.document import Document, ReadError
from ha_importer.ids import record_id
from ha_importer.readers.fhir_json import FhirJson, _label, _resources, _value

PATIENT = {
    "resourceType": "Patient",
    "id": "p1",
    "name": [{"given": ["Jane", "Q"], "family": "Sample"}],
    "birthDate": "1990-01-02",
}
OBSERVATION = {
    "resourceType": "Observation",
    "id": "o1",
    "status": "final",
    "code": {"text": "Potassium"},
    "valueQuantity": {"value": 3.3, "unit": "mEq/L"},
}


def _json(data: object) -> Document:
    return Document("export.json", json.dumps(data).encode())


def test_readers_are_tried_in_order(settings: Settings, source: Source) -> None:
    bundle = {"resourceType": "Bundle", "entry": [{"resource": OBSERVATION}]}
    assert readers.read(_json(bundle), source, settings).reader == "FHIR JSON"
    assert readers.read(samples.doc(samples.VISIT), source, settings).reader == (
        "athenaPractice chart document"
    )
    letter = Document("letter.pdf", pdfgen.text_pdf([["A letter, no known layout."]]))
    assert readers.read(letter, source, settings).reader == "file only"


@pytest.mark.parametrize(
    "doc",
    [
        Document("notes.txt", b"plain text"),
        Document("empty.json", b"{}"),  # JSON, but no FHIR in it
    ],
)
def test_nothing_reads_other_files(doc: Document, settings: Settings, source: Source) -> None:
    with pytest.raises(ReadError, match="nothing to read"):
        readers.read(doc, source, settings)


def test_resources_from_every_shape() -> None:
    assert _resources({"resourceType": "Bundle", "entry": None}) == []
    assert _resources(
        {"resourceType": "Bundle", "entry": [{"resource": OBSERVATION}, {"resource": 1}, "x"]}
    ) == [OBSERVATION]
    assert _resources(OBSERVATION) == [OBSERVATION]
    assert _resources([OBSERVATION, {"id": "no type"}, 3]) == [OBSERVATION]
    assert _resources({"id": "x"}) == []
    assert _resources("text") == []


@pytest.mark.parametrize(
    ("resource", "label"),
    [
        ({"resourceType": "Observation", "code": {"text": "Potassium"}}, "Potassium"),
        ({"resourceType": "Encounter", "type": [], "class": {}}, "Encounter"),
        ({"resourceType": "Encounter", "type": [{"text": "Office visit"}]}, "Office visit"),
        ({"resourceType": "Organization", "name": "Example Lab"}, "Example Lab"),
        ({"resourceType": "Practitioner", "name": [{"text": "Alex Rivera MD"}]}, "Alex Rivera MD"),
        (
            {"resourceType": "Practitioner", "name": [{"given": ["Alex"], "family": "Rivera"}]},
            "Alex Rivera",
        ),
        ({"resourceType": "Practitioner", "name": ["Alex"]}, "Practitioner"),
        ({"resourceType": "Practitioner", "name": []}, "Practitioner"),
    ],
)
def test_label(resource: dict, label: str) -> None:
    assert _label(resource) == label


@pytest.mark.parametrize(
    ("resource", "value"),
    [
        ({"valueQuantity": {"value": 5, "comparator": "<", "code": "mg/dL"}}, "<5 mg/dL"),
        ({"valueQuantity": {"value": 5}}, "5 "),
        ({"valueQuantity": {"unit": "mg"}, "valueString": "trace"}, "trace"),
        ({"onsetDateTime": "2026-01-01"}, "2026-01-01"),
        ({"period": {"end": "2026-02-01"}}, "2026-02-01"),
        ({"period": {}}, ""),
        ({"valueCodeableConcept": {"text": "Positive"}}, "Positive"),
        ({}, ""),
    ],
)
def test_value(resource: dict, value: str) -> None:
    assert _value(resource) == value


def test_a_bundle(settings: Settings, source: Source) -> None:
    no_id = {"resourceType": "Immunization", "vaccineCode": {"text": "Influenza"}}
    other = {"resourceType": "Basic", "id": "b1"}
    bundle = {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"resource": r} for r in (PATIENT, OBSERVATION, no_id, other)],
    }
    doc = _json(bundle)
    assert FhirJson().matches(doc)
    ex = FhirJson().read(doc, source, settings)
    assert (ex.kind, ex.title, ex.date, ex.how_read) == (
        "FHIR export",
        "export.json",
        "",
        "FHIR JSON",
    )
    assert (ex.patient.name, ex.patient.birth_date) == ("Jane Q Sample", "1990-01-02")
    assert [(s.section, s.text) for s in ex.skipped] == [("Patient", "Jane Q Sample")]
    obs, imm, basic = ex.items
    assert (obs.section, obs.label, obs.value, obs.resource) == (
        "Results and readings",
        "Potassium",
        "3.3 mEq/L",
        OBSERVATION,
    )
    assert imm.section == "Vaccinations"
    assert imm.label == "Influenza"
    expected_id = record_id(
        "fhir", "Immunization", json.dumps(no_id, sort_keys=True, separators=(",", ":"))
    )
    assert imm.resource["id"] == expected_id
    assert "id" not in no_id  # the file's resource is left as it was
    assert imm.issues[0].message == "no id in the file (#3): one was made up"
    assert basic.section == "Basic"


def test_a_single_resource_and_an_unnamed_patient(settings: Settings, source: Source) -> None:
    ex = FhirJson().read(_json(OBSERVATION), source, settings)
    assert len(ex.items) == 1
    assert (ex.patient.name, ex.patient.birth_date) == ("", "")
    ex = FhirJson().read(_json([{"resourceType": "Patient", "id": "p"}]), source, settings)
    assert (ex.patient.name, ex.patient.birth_date) == ("", "")
    assert ex.items == []


def test_fhir_reader_only_takes_json() -> None:
    assert not FhirJson().matches(samples.doc(samples.VISIT))
    assert not FhirJson().matches(_json({"hello": "world"}))


def test_file_only(settings: Settings, source: Source) -> None:
    data = pdfgen.text_pdf([["", "Example Imaging Center", "Chest X-ray report, two views"]])
    ex = readers.read(Document("xray.pdf", data), source, settings)
    assert ex.file_only
    assert (ex.reader, ex.kind, ex.title, ex.date, ex.how_read) == (
        "file only",
        "Document",
        "Example Imaging Center",
        "",
        "text layer",
    )
    (item,) = ex.items
    assert item.label == "xray.pdf"
    assert item.value == "application/pdf, 1 KB"
    assert item.resource["date"] == f"{date.today().isoformat()}T00:00:00Z"
    assert "Chest X-ray report, two views" in item.source
    assert item.issues[0].level == "info"
    again = readers.read(Document("copy.pdf", data), source, settings)
    assert again.items[0].resource["id"] == item.resource["id"]  # the same bytes, the same id


def test_file_only_with_nothing_readable(settings: Settings, source: Source) -> None:
    doc = Document("blank.png", b"\x89PNG\r\n\x1a\n", _ocr=[])
    ex = readers.read(doc, source, settings)
    assert (ex.title, ex.how_read) == ("blank.png", "not read")
