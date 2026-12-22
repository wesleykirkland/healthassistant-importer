"""health (sign-in, patients) and importer (the phr_sync import) against a fake
Health Assistant."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest
import samples
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA
from phr_sync.clients import SyncError

from ha_importer import health, importer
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
