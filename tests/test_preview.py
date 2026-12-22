"""preview: where each record lands in Health Assistant, and what would be refused."""

from __future__ import annotations

import pytest
import samples
from phr_sync.transform import stable_id

from ha_importer import existing, fhir, preview
from ha_importer.config import Settings, Source
from ha_importer.existing import Existing
from ha_importer.model import Extraction, Issue, Item, PatientOnDocument
from ha_importer.readers import read

KEY = "ha-importer:endo"


def _obs(category: str | None = None, **extra) -> dict:
    out = {"resourceType": "Observation", "id": "o1", "status": "final", "code": {"text": "x"}}
    if category is not None:
        out["category"] = fhir.category(fhir.OBSERVATION_CATEGORY, category, category)
    return {**out, **extra}


def _doc(
    content_type: str | None, data: str | None, encounter: bool = False, url: str = ""
) -> dict:
    attachment = {}
    if content_type:
        attachment["contentType"] = content_type
    if data is not None:
        attachment["data"] = data
    if url:
        attachment["url"] = url
    out = {"resourceType": "DocumentReference", "id": "d1", "content": [{"attachment": attachment}]}
    if encounter:
        out["context"] = {"encounter": [{"reference": "Encounter/e1"}]}
    return out


@pytest.mark.parametrize(
    ("resource", "where", "why"),
    [
        (_obs("laboratory"), "Lab result (biomarker reading)", ""),
        (_obs("vital-signs"), "Vital sign (biomarker reading)", ""),
        (_obs("exam"), "Reading (biomarker)", ""),
        (_obs(), "Reading (biomarker)", ""),
        ({**_obs(), "category": [None, {"coding": [{}]}]}, "Reading (biomarker)", ""),
        (_doc("application/pdf; name=x.pdf", "JVBERi0="), "Document (file on the chart)", ""),
        (
            _doc("text/plain", "SGVsbG8=", encounter=True),
            "Visit note (added to the visit's notes)",
            "",
        ),
        (_doc("text/plain", "SGVsbG8="), "Note (clinical event)", ""),
        (_doc(None, None), "-", "a note with no text and no file"),
        # A file type alone is not a file: phr_sync uploads only bytes it has.
        (_doc("application/pdf", None), "-", "a note with no text and no file"),
        (_doc("application/pdf", ""), "-", "a note with no text and no file"),
        (
            _doc("application/pdf", None, url="https://portal.example.test/files/1"),
            "-",
            "the file is only linked, not included",
        ),
        (
            _doc("text/plain", None, url="Binary/missing"),
            "-",
            "the file is only linked, not included",
        ),
        (
            {"resourceType": "DocumentReference", "content": [None, {"attachment": None}]},
            "-",
            "a note with no text and no file",
        ),
        ({"resourceType": "Encounter"}, "Visit", ""),
        ({"resourceType": "Procedure"}, "Clinical event: Procedure", ""),
        ({"resourceType": "Patient"}, "-", "the chart you picked stands for this person"),
        ({"resourceType": "Basic"}, "-", "Health Assistant has no place for Basic"),
        ({}, "-", "Health Assistant has no place for "),
    ],
)
def test_destination(resource: dict, where: str, why: str) -> None:
    assert preview.destination(resource) == (where, why)


def _extraction(items: list[Item], birth_date: str = "1990-01-02", **kw) -> Extraction:
    patient = PatientOnDocument("Jane Q Sample", birth_date, "123456")
    return Extraction("test", "Office visit", "t", "2025-01-15", KEY, patient, items, **kw)


def test_plan_rows(settings: Settings, source: Source) -> None:
    good = Item("Labs", "Sodium", "138", _obs("laboratory", id="good"))
    blocked = Item("Labs", "K", "34", _obs("laboratory", id="blocked"), [Issue("error", "x")])
    left_out = Item("Labs", "Cl", "101", _obs("laboratory", id="left-out"))
    invalid = Item(
        "Labs", "Bad", "?", _obs("laboratory", id="invalid", valueQuantity={"value": "abc"})
    )
    nowhere = Item("Other", "Basic", "", {"resourceType": "Basic", "id": "b"})
    event = Item(
        "History",
        "Surgery",
        "",
        {"resourceType": "Procedure", "id": "p", "status": "completed", "code": {"text": "x"}},
    )
    left_out_invalid = Item(
        "Labs", "Worse", "?", _obs("laboratory", id="worse", valueQuantity={"value": "x"})
    )
    ex = _extraction([good, blocked, left_out, invalid, nowhere, event, left_out_invalid])
    excluded = {"Observation/left-out", "Observation/worse"}
    plan = preview.plan(ex, excluded=excluded, chart_birth_date="1990-01-02")
    rows = {r.item.label: r for r in plan.rows}
    assert rows["Sodium"].imported
    assert rows["Sodium"].reason == ""
    assert rows["K"].reason == "has a problem to fix first (below)"
    assert rows["Cl"].reason == "left out by you"
    assert rows["Bad"].reason == "Health Assistant would refuse it (FHIR validation)"
    [bad_error] = rows["Bad"].errors
    assert "valueQuantity.value" in bad_error
    # Left out or not, a record Health Assistant would refuse cannot be ticked in.
    assert rows["Worse"].reason == "Health Assistant would refuse it (FHIR validation)"
    assert rows["Basic"].reason == "Health Assistant has no place for Basic"
    assert rows["Surgery"].imported  # not a bundle type: not validated here
    assert [r.item.label for r in plan.to_import] == ["Sodium", "Surgery"]
    assert plan.patient_mismatch == ""
    assert plan.warnings == []
    # The person's tick decides only what has a place and would be taken.
    assert {label for label, r in rows.items() if r.choosable} == {"Sodium", "K", "Cl", "Surgery"}
    assert all(r.errors == [] for label, r in rows.items() if label not in ("Bad", "Worse"))
    assert all(r.resource is r.item.resource for r in plan.rows)  # no Binary: as read


def test_plan_does_not_change_the_extraction() -> None:
    invalid = Item(
        "Labs", "Bad", "?", _obs("laboratory", id="invalid", valueQuantity={"value": "abc"})
    )
    ex = _extraction([invalid])
    first = preview.plan(ex)
    again = preview.plan(ex)
    assert invalid.issues == []
    assert not invalid.blocked
    for plan in (first, again):
        [row] = plan.rows
        assert row.reason == "Health Assistant would refuse it (FHIR validation)"
        assert not row.choosable
        assert len(row.errors) == 1


PDF = "JVBERi0xLjQgZmFrZQ=="  # "%PDF-1.4 fake"


def test_files_kept_as_binaries() -> None:
    linked = {
        "resourceType": "DocumentReference",
        "id": "scan",
        "status": "current",
        "content": [{"attachment": {"url": "Binary/b1", "title": "Scan"}}],
    }
    report = {
        "resourceType": "DiagnosticReport",
        "id": "report",
        "status": "final",
        "code": {"text": "Imaging report"},
        "presentedForm": [{"url": "https://portal.example.test/Binary/b2"}],
    }
    missing = {**linked, "id": "missing", "content": [{"attachment": {"url": "Binary/nope"}}]}
    binaries = [
        {"resourceType": "Binary", "id": b, "contentType": "application/pdf", "data": PDF}
        for b in ("b1", "b2", "b3")
    ]
    items = [Item("Docs", r["id"], "", r) for r in (linked, report, missing, *binaries)]
    plan = preview.plan(_extraction(items))
    rows = {r.item.label: r for r in plan.rows}

    assert rows["scan"].imported
    assert rows["scan"].destination == "Document (file on the chart)"
    assert rows["scan"].resource["content"][0]["attachment"] == {
        "url": "Binary/b1",
        "title": "Scan",
        "data": PDF,
        "contentType": "application/pdf",
    }
    assert "data" not in linked["content"][0]["attachment"]  # the record as read is kept
    assert rows["report"].imported
    assert rows["report"].resource["presentedForm"][0]["data"] == PDF
    assert rows["missing"].reason == "the file is only linked, not included"
    for b in ("b1", "b2"):
        assert rows[b].reason == "the file's bytes: they go with the record that links to them"
        assert not rows[b].choosable
    assert rows["b3"].reason == "Health Assistant has no place for Binary"
    assert [r.item.label for r in plan.to_import] == ["scan", "report"]


def test_plan_with_nothing_to_validate() -> None:
    plan = preview.plan(_extraction([Item("x", "Basic", "", {"resourceType": "Basic", "id": "b"})]))
    assert plan.to_import == []


def test_a_document_for_someone_else(settings: Settings, source: Source) -> None:
    ex = read(samples.doc(samples.VISIT), source, settings)
    plan = preview.plan(ex, chart_birth_date="1985-05-05T00:00:00")
    assert plan.patient_mismatch == (
        "The document is for Jane Q Sample born 1990-01-02; "
        "the chart you picked was born 1985-05-05."
    )
    assert plan.to_import == []
    assert {r.reason for r in plan.rows} == {
        "the document is for someone else (confirm the chart above)"
    }
    confirmed = preview.plan(ex, chart_birth_date="1985-05-05", chart_confirmed=True)
    assert confirmed.patient_mismatch
    assert len(confirmed.to_import) == len(confirmed.rows)
    # Every record the reader made passes Health Assistant's validation.
    assert all(not i.blocked for i in ex.items)


def test_an_unnamed_person_and_no_birth_date() -> None:
    item = Item("Labs", "Sodium", "138", _obs("laboratory"))
    nowhere = Item("Other", "Basic", "", {"resourceType": "Basic", "id": "b"})
    ex = _extraction([item, nowhere])
    ex.patient.name = ""
    plan = preview.plan(ex, chart_birth_date="1985-05-05")
    assert plan.patient_mismatch.startswith("The document is for someone born 1990-01-02")
    assert [r.reason for r in plan.rows] == [
        "the document is for someone else (confirm the chart above)",
        "Health Assistant has no place for Basic",
    ]
    assert preview.plan(_extraction([item], birth_date="")).warnings == [
        "The document gives no birth date to check the chart against."
    ]
    file_only = _extraction([item], birth_date="", file_only=True)
    assert preview.plan(file_only).warnings == []


def test_what_health_assistant_already_has() -> None:
    """Ours is updated (stays ticked); a possible duplicate and a reading that would
    get no biomarker start out (the caller leaves them out), and say why."""
    reading = _obs("laboratory", id="na", code={"text": "Sodium"}, valueQuantity={"value": 138})
    reading["effectiveDateTime"] = "2025-01-15"
    coded = _obs("laboratory", id="smoke", code={"text": "Smoking"}, valueCodeableConcept={})
    med = {
        "resourceType": "MedicationStatement",
        "id": "m",
        "status": "active",
        "medicationCodeableConcept": {"text": "Trazodone 100 mg tablet"},
    }
    linked_only = _doc("application/pdf", None, url="Binary/elsewhere")
    items = [
        Item("Labs", "Sodium", "138", reading),
        Item("History", "Smoking", "", coded),
        Item("Medications", "Trazodone", "", med),
        Item("Files", "Scan", "", linked_only),
    ]
    found = Existing(
        observations=[{"id": stable_id(KEY, "Observation", "na")}],
        medications=[{"id": "x", "code": {"text": "traZODone 50 MG Oral Tablet"}}],
        events=[
            {
                "id": "e",
                "event_metadata": {"phr_sync_key": stable_id(KEY, "DocumentReference", "d1")},
            }
        ],
        biomarkers=[{"id": "b", "name": "Sodium", "code": None, "value_type": "quantity"}],
    )
    ex = _extraction(items)
    first = preview.plan(ex, existing=found)
    excluded = set(first.left_out_at_first)
    assert excluded == {"Observation/smoke", "MedicationStatement/m"}
    plan = preview.plan(ex, existing=found, excluded=excluded)
    rows = {r.item.label: r for r in plan.rows}
    assert rows["Sodium"].already == existing.OURS
    assert rows["Sodium"].imported
    assert rows["Sodium"].biomarker == "biomarker \u201cSodium\u201d (with no category)"
    assert rows["Trazodone"].duplicate
    assert "(traZODone 50 MG Oral Tablet)" in rows["Trazodone"].already
    assert rows["Trazodone"].reason.startswith("left out: it may already be in Health Assistant")
    assert rows["Smoking"].unlinked
    assert rows["Smoking"].reason.startswith("left out: it would show nowhere")
    assert rows["Scan"].already == ""  # no place in Health Assistant: nothing to say
    assert (plan.already_imported, plan.duplicates, plan.unlinked) == (
        1,
        ["MedicationStatement/m"],
        ["Observation/smoke"],
    )
    # Ticked back in by the person: imported, still marked.
    ticked = preview.plan(ex, existing=found)
    assert {r.item.label for r in ticked.to_import} == {"Sodium", "Smoking", "Trazodone"}
    # The catalog could not be read: no biomarker note.
    unknown = preview.plan(ex, existing=Existing(unknown={"biomarkers"}))
    assert all(r.biomarker == "" for r in unknown.rows)
