"""health (sign-in, patients) and importer (the phr_sync import) against a fake
Health Assistant."""

from __future__ import annotations

import logging
import uuid
from dataclasses import replace

import httpx
import pytest
import samples
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA
from phr_sync.clients import SyncError

from ha_importer import catalog, existing, health, importer, ranges
from ha_importer.config import Settings, Source
from ha_importer.readers import read


@pytest.fixture
def fake() -> FakeHA:
    return FakeHA()


def _signed_in(settings: Settings, fake: FakeHA):
    return health.sign_in(settings, EMAIL, PASSWORD, fake.transport())


def test_sign_in(settings: Settings, fake: FakeHA) -> None:
    ha = _signed_in(replace(settings, ha_host="health.internal.test"), fake)
    assert ha.http.headers["authorization"] == "Bearer tok-1"
    assert fake.requests[0].headers["host"] == "health.internal.test"
    ha.close()


def test_sign_in_failures(settings: Settings, fake: FakeHA) -> None:
    transport = fake.transport()
    unset = Settings()
    with pytest.raises(SyncError, match="address is not set"):
        health.sign_in(unset, EMAIL, PASSWORD, transport)
    with pytest.raises(SyncError, match="HTTP 401"):
        health.sign_in(settings, EMAIL, "wrong", transport)
    with pytest.raises(SyncError, match="requires MFA"):
        health.sign_in(settings, EMAIL, "mfa", transport)
    fake.unreachable = True
    with pytest.raises(SyncError, match="cannot reach Health Assistant at http://health"):
        health.sign_in(settings, EMAIL, PASSWORD, transport)


@pytest.mark.parametrize(
    ("raw", "name"),
    [
        ("  Jane   Q Sample ", "Jane Q Sample"),
        ({"text": "Jane Q Sample"}, "Jane Q Sample"),
        ({"given": ["Jane", "Q"], "family": "Sample"}, "Jane Q Sample"),
        ({"given": "Jane", "family": None}, "Jane"),
        ([{"text": "Jane"}, {"text": "Other"}], "Jane"),
        (["Jane Sample"], "Jane Sample"),
        ([], "(unnamed)"),
        (None, "(unnamed)"),
        ({}, "(unnamed)"),
    ],
)
def test_patient_names(raw: object, name: str) -> None:
    assert health._name(raw) == name


def test_patients_are_paged_and_sorted(settings: Settings, fake: FakeHA) -> None:
    fake.patients += [
        {"id": f"p{n:02}", "name": f"Zed {n:02}", "birth_date": None} for n in range(60)
    ]
    fake.patients.append({"name": "no id"})
    fake.patients.append("not a patient")
    ha = _signed_in(settings, fake)
    got = health.patients(ha)
    assert len(got) == 62
    assert got[0] == health.Patient(PATIENT_ID, "Jane Q Sample", "1990-01-02")
    assert got[1] == health.Patient("other", "Sam Example", "1985-05-05")
    assert got[-1] == health.Patient("p59", "Zed 59", "")
    offsets = [r.url.params.get("offset") for r in fake.requests if r.url.path.endswith("patients")]
    assert offsets == ["0", "50"]


def test_patients_as_items_and_errors(settings: Settings, fake: FakeHA) -> None:
    fake.patients_as_items = True
    ha = _signed_in(settings, fake)
    assert [p.id for p in health.patients(ha)] == [PATIENT_ID, "other"]
    fake.patients_status = 403
    with pytest.raises(SyncError, match="patients: HTTP 403"):
        health.patients(ha)


def _visit(settings: Settings, source: Source) -> tuple[list[dict], str]:
    ex = read(samples.doc(samples.VISIT), source, settings)
    return [i.resource for i in ex.items], ex.source_key


def test_import_runs_the_pipeline(settings: Settings, source: Source, fake: FakeHA) -> None:
    resources, key = _visit(settings, source)
    before = [dict(r) for r in resources]
    ha = _signed_in(settings, fake)
    logger = logging.getLogger("phr_sync")
    level = logger.level
    outcome = importer.run(ha, resources, source_key=key, patient_id=PATIENT_ID)
    assert outcome.ok, outcome
    assert outcome.errors == []
    assert outcome.created == len(fake.imports[0]["entry"]) > 0
    assert resources == before  # the caller's records are left alone
    assert logger.level == level
    assert not any(isinstance(h, importer._Capture) for h in logger.handlers)
    assert any("events" in line for line in outcome.log), outcome.log
    assert fake.events  # surgery, family history: clinical events
    assert len(fake.uploads) == 1  # the original PDF, as a document
    assert b'name="include_in_extraction"\r\n\r\nfalse' in fake.uploads[0]


def test_import_lets_health_assistant_read_files(
    settings: Settings, source: Source, fake: FakeHA
) -> None:
    resources, key = _visit(settings, source)
    ha = _signed_in(settings, fake)
    outcome = importer.run(
        ha, resources, source_key=key, patient_id=PATIENT_ID, read_documents=True
    )
    assert outcome.ok
    assert b'name="include_in_extraction"\r\n\r\ntrue' in fake.uploads[0]


def test_a_bundle_refused_whole_stops_the_import(
    settings: Settings, source: Source, fake: FakeHA
) -> None:
    resources, key = _visit(settings, source)
    fake.import_mode = "reject"
    outcome = importer.run(
        _signed_in(settings, fake), resources, source_key=key, patient_id=PATIENT_ID
    )
    assert not outcome.ok
    assert outcome.errors == ["invalid"]
    assert (outcome.created, outcome.updated) == (0, 0)
    assert fake.events == {}
    assert fake.uploads == []


def test_a_partly_stored_bundle_carries_on(
    settings: Settings, source: Source, fake: FakeHA
) -> None:
    resources, key = _visit(settings, source)
    fake.import_mode = "partial"
    outcome = importer.run(
        _signed_in(settings, fake), resources, source_key=key, patient_id=PATIENT_ID
    )
    assert outcome.ok
    assert outcome.errors == ["one refused"]
    assert outcome.warnings == ["Skipped unsupported FHIR resource type: Device"]
    assert outcome.updated == 1
    assert fake.uploads


def test_an_http_failure_is_an_error(settings: Settings, source: Source, fake: FakeHA) -> None:
    resources, key = _visit(settings, source)
    fake.import_mode = "http500"
    outcome = importer.run(
        _signed_in(settings, fake), resources, source_key=key, patient_id=PATIENT_ID
    )
    assert not outcome.ok
    assert outcome.errors == ["Health Assistant import: HTTP 500 from /api/v1/import/fhir"]


def test_a_failed_follow_up_step(settings: Settings, source: Source, fake: FakeHA) -> None:
    resources, key = _visit(settings, source)
    fake.events_status = 500
    outcome = importer.run(
        _signed_in(settings, fake), resources, source_key=key, patient_id=PATIENT_ID
    )
    assert not outcome.ok
    assert outcome.errors == ["a follow-up step failed (events, visits or documents): see the log"]
    assert any(line.startswith("error: source import events") for line in outcome.log)


def _reading(text: str, code: str) -> dict:
    return {
        "resourceType": "Observation",
        "id": f"r-{code}",
        "status": "final",
        "code": {"text": text, "coding": [{"system": "http://loinc.org", "code": code}]},
        "effectiveDateTime": "2025-01-15",
        "valueQuantity": {"value": 4.0, "unit": "mmol/L"},
    }


def test_preparing_biomarkers(settings: Settings, fake: FakeHA) -> None:
    """Created or aliased against the catalog as it is at import time."""
    ha = _signed_in(settings, fake)
    fake.biomarkers += [
        {"id": "na", "name": "Sodium", "code": "2951-2", "aliases": ["Na+"], "tenant_id": "t"},
        {"id": "k", "name": "K made meanwhile", "code": "2823-3", "aliases": [], "tenant_id": "t"},
    ]
    prepare = [
        existing.Prepare("2951-2", "na+", alias_for="na"),  # has it already
        existing.Prepare("2951-2", "NA+", alias_for="na"),  # the same, asked twice
        existing.Prepare("2951-2", "Sodium, serum", alias_for="na"),
        existing.Prepare("2160-0", "Creatinine level", "Creatinine", "blood-laboratory"),
        existing.Prepare("2823-3", "K", "Potassium", "blood-laboratory"),  # made meanwhile
        existing.Prepare("2160-0", "Creat", "Creatinine", "blood-laboratory"),
        existing.Prepare("8867-4", "Pulse", "Heart rate", "vital-signs", telemetry=True),
        existing.Prepare("2345-7", "Glu", alias_for="gone"),
        existing.Prepare("9279-1", "Breaths", "Respiratory rate"),  # no category
    ]
    resources = [_reading("Creat", "2160-0")]
    outcome = importer.run(ha, resources, source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.prepared == [
        "added \u201cSodium, serum\u201d to biomarker \u201cSodium\u201d",
        "created biomarker \u201cCreatinine\u201d for \u201cCreat\u201d",
        "created biomarker \u201cHeart rate\u201d for \u201cPulse\u201d",
        "created biomarker \u201cRespiratory rate\u201d for \u201cBreaths\u201d",
    ]
    assert outcome.warnings == [
        "could not prepare the biomarker for \u201cGlu\u201d (the biomarker is gone): "
        "Health Assistant adds one itself"
    ]
    rows = {b["name"]: b for b in fake.biomarkers}
    assert rows["Creatinine"]["aliases"] == ["Creat"]
    assert rows["Creatinine"]["class_concept_slug"] == "blood-laboratory"
    assert rows["Heart rate"]["is_telemetry"] is True
    assert rows["Respiratory rate"]["class_concept_id"] is None
    assert rows["Sodium"]["aliases"] == ["Na+", "Sodium, serum"]
    assert "Potassium" not in rows
    assert fake.observations[0]["biomarker_id"] == rows["Creatinine"]["id"]


def test_preparing_biomarkers_when_the_catalog_cannot_be_read(
    settings: Settings, fake: FakeHA
) -> None:
    ha = _signed_in(settings, fake)
    fake.fail_lists = {"biomarkers": 500}
    prepare = [existing.Prepare("2160-0", "Creat", "Creatinine", "blood-laboratory")]
    resources = [_reading("Creat", "2160-0")]
    outcome = importer.run(ha, resources, source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.ok
    assert outcome.warnings == [
        "biomarkers not prepared (Health Assistant biomarkers: HTTP 500): Health Assistant "
        "adds them"
    ]


def test_a_new_biomarker_gets_the_printed_range(settings: Settings, fake: FakeHA) -> None:
    """One row from the reading's printed range, in its unit (added to Health
    Assistant when it has none); a refused write is a warning (the import goes on)."""
    ha = _signed_in(settings, fake)
    calcium = ranges.Printed(8.4, 10.2, "", "mg/dL", "mg/dL")
    prepare = [
        existing.Prepare(
            "46099-8",
            "Corrected Calcium",
            "Calcium, corrected for albumin",
            "blood-laboratory",
            range=calcium,
        ),
        existing.Prepare(
            "2160-0", "Creat", "Creatinine", range=ranges.Printed(text="Negative", unit="zorks")
        ),
        existing.Prepare("2823-3", "K", "Potassium", range=ranges.Printed(3.5, 5.1, unit="mmol/L")),
    ]
    fake.fail_writes = {f"reference-ranges:{_made_id('potassium')}": 403, "units": 400}
    outcome = importer.run(ha, [], source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.prepared == [
        "created biomarker \u201cCalcium, corrected for albumin\u201d for "
        "\u201cCorrected Calcium\u201d",
        "range 8.4-10.2 mg/dL for \u201cCalcium, corrected for albumin\u201d, from this report",
        "created biomarker \u201cCreatinine\u201d for \u201cCreat\u201d",
        "created biomarker \u201cPotassium\u201d for \u201cK\u201d",
    ]
    assert outcome.warnings == [
        "range Negative zorks not added to \u201cCreatinine\u201d (Health Assistant unit "
        "\u201czorks\u201d: HTTP 400)",
        "range 3.5-5.1 mmol/L not added to \u201cPotassium\u201d "
        "(Health Assistant reference range: HTTP 403)",
    ]
    rows = {b["name"]: b for b in fake.biomarkers}
    (row,) = rows["Calcium, corrected for albumin"]["reference_ranges"]
    assert (row["low"], row["high"], row["unit_id"], row["sex"]) == (8.4, 10.2, "unit-0", None)
    # the global min/max (no unit) is left alone
    assert rows["Calcium, corrected for albumin"].get("reference_range_min") is None


def test_a_range_in_a_unit_health_assistant_lacks_adds_it(settings: Settings, fake: FakeHA) -> None:
    ha = _signed_in(settings, fake)
    psa = ranges.Printed(0.0, 4.0, "", "NG/mL")
    prepare = [
        existing.Prepare("2857-1", "PSA", "Prostate specific Ag", range=psa),
        existing.Prepare("6301-6", "INR", "INR", range=ranges.Printed(0.8, 1.2)),
    ]
    outcome = importer.run(ha, [], source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.warnings == []
    # printed with no unit: a row with none (Health Assistant: for a reading in any unit)
    (inr,) = next(b for b in fake.biomarkers if b["code"] == "6301-6")["reference_ranges"]
    assert (inr["low"], inr["high"], inr["unit_id"]) == (0.8, 1.2, None)
    assert "added unit \u201cng/mL\u201d to Health Assistant" in outcome.prepared
    unit = next(u for u in fake.units if u["symbol"] == "ng/mL")
    (row,) = next(b for b in fake.biomarkers if b["code"] == "2857-1")["reference_ranges"]
    assert row["unit_id"] == unit["id"]


def _made_id(slug: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"biomarker/{slug}"))


def _calcium(range_: ranges.Printed | None) -> existing.Prepare:
    return existing.Prepare(
        "46099-8", "Corrected Calcium", "Calcium, corrected for albumin", range=range_
    )


CALCIUM_RANGE = ranges.Printed(8.4, 10.2, "", "mg/dL", "mg/dL")


def test_a_biomarker_health_assistant_made_gets_the_range(settings: Settings, fake: FakeHA) -> None:
    """Health Assistant 0.17.1 refuses the create (a 500): it makes its own on import,
    and that one gets the printed range (a range is a write it does not refuse)."""
    ha = _signed_in(settings, fake)
    fake.fail_writes = {"create": 500}
    resources = [_reading("Corrected Calcium", "46099-8"), _reading("Old", "2345-7")]
    prepare = [
        _calcium(CALCIUM_RANGE),
        existing.Prepare("2160-0", "Creat", "Creatinine"),  # no range
        existing.Prepare("2093-3", "Chol", "Cholesterol", range=CALCIUM_RANGE),  # not imported
    ]
    outcome = importer.run(ha, resources, source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.ok
    # One warning: the rest are left to Health Assistant, not tried and refused
    assert outcome.warnings == [
        "Health Assistant failed to make or name biomarkers (Health Assistant biomarker "
        "create: HTTP 500): it adds its own on import, named as printed, and they get the "
        "printed ranges"
    ]
    assert (
        sum(1 for r in fake.requests if r.method == "POST" and r.url.path.endswith("/biomarkers/"))
        == 1
    )
    assert outcome.prepared == [
        "range 8.4-10.2 mg/dL for \u201cCorrected Calcium\u201d, from this report"
    ]
    (row,) = [b for b in fake.biomarkers if b["name"] == "Corrected Calcium"]
    assert row["code"] == "46099-8"
    assert [(r["low"], r["high"]) for r in row["reference_ranges"]] == [(8.4, 10.2)]
    # Again: it has one now, so nothing is added
    outcome = importer.run(ha, resources, source_key="k", patient_id=PATIENT_ID, prepare=prepare)
    assert outcome.prepared == []
    assert len(row["reference_ranges"]) == 1


def test_late_ranges_when_the_catalog_cannot_be_read(
    settings: Settings, fake: FakeHA, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = _signed_in(settings, fake)
    fake.fail_writes = {"create": 500}
    reads = iter([[], httpx.ReadError("gone")])

    def read_catalog(_: object) -> list:
        got = next(reads)
        if isinstance(got, Exception):
            raise got
        return got

    monkeypatch.setattr(catalog, "read_catalog", read_catalog)
    resources = [_reading("Corrected Calcium", "46099-8")]
    outcome = importer.run(
        ha, resources, source_key="k", patient_id=PATIENT_ID, prepare=[_calcium(CALCIUM_RANGE)]
    )
    assert outcome.ok
    assert outcome.warnings[-1] == "printed ranges not added (ReadError)"


def test_preparing_when_health_assistant_drops_the_connection(
    settings: Settings, fake: FakeHA, monkeypatch: pytest.MonkeyPatch
) -> None:
    ha = _signed_in(settings, fake)

    def gone(_: object) -> list:
        raise httpx.RemoteProtocolError("Server disconnected")

    monkeypatch.setattr(catalog, "read_catalog", gone)
    outcome = importer.run(ha, [], source_key="k", patient_id=PATIENT_ID, prepare=[_calcium(None)])
    assert outcome.warnings == [
        "biomarkers not prepared (RemoteProtocolError): Health Assistant adds them"
    ]
