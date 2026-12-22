"""Bare dates are sent as the start of the day in the configured zone: Health
Assistant reads a bare date as midnight UTC, the evening before in the Americas."""

from __future__ import annotations

from zoneinfo import ZoneInfo

import samples
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA

from ha_importer import fhir, health, importer
from ha_importer.config import Settings, Source
from ha_importer.readers import read

NEW_YORK = ZoneInfo("America/New_York")


def test_local_day_follows_daylight_saving() -> None:
    assert fhir.local_day("2025-01-15", NEW_YORK) == "2025-01-15T00:00:00-05:00"
    assert fhir.local_day("2025-07-04", NEW_YORK) == "2025-07-04T00:00:00-04:00"


def test_localize_dates() -> None:
    resources = [
        {
            "resourceType": "Observation",
            "effectiveDateTime": "2025-01-15",
            "issued": "2025-01-15T08:25:00-05:00",  # a time already: kept
        },
        {"resourceType": "Encounter", "period": {"start": "2025-01-15", "end": "2025-01-16"}},
        {"resourceType": "Condition", "onsetDateTime": "2025-01-15", "recordedDate": 2025},
        {"resourceType": "FamilyMemberHistory", "date": "2025-01-15"},
        {"resourceType": "DocumentReference", "date": "2025-01-15T00:00:00Z"},
        {"resourceType": "Observation", "effectivePeriod": "not a period"},
        # Only a DocumentReference's instant is a written-out day; elsewhere UTC
        # midnight is a time someone recorded.
        {"resourceType": "Observation", "effectiveDateTime": "2025-01-15T00:00:00Z"},
    ]
    out = fhir.localize_dates(resources, NEW_YORK)
    assert out is resources
    day = "2025-01-15T00:00:00-05:00"
    assert out[0] == {
        "resourceType": "Observation",
        "effectiveDateTime": day,
        "issued": "2025-01-15T08:25:00-05:00",
    }
    assert out[1]["period"] == {"start": day, "end": "2025-01-16T00:00:00-05:00"}
    assert out[2]["onsetDateTime"] == day
    assert out[2]["recordedDate"] == 2025
    assert out[3]["date"] == day
    assert out[4]["date"] == day
    assert out[5]["effectivePeriod"] == "not a period"
    assert out[6]["effectiveDateTime"] == "2025-01-15T00:00:00Z"


def _sent(fake: FakeHA, rtype: str) -> list[dict]:
    return [
        e["resource"]
        for bundle in fake.imports
        for e in bundle["entry"]
        if e["resource"]["resourceType"] == rtype
    ]


def test_the_import_sends_the_visit_on_its_own_day(settings: Settings, source: Source) -> None:
    fake = FakeHA()
    zoned = Settings(ha_url=settings.ha_url, timezone="America/New_York")
    ex = read(samples.doc(samples.VISIT), source, zoned)
    resources = [i.resource for i in ex.items]
    ha = health.sign_in(zoned, EMAIL, PASSWORD, fake.transport())
    outcome = importer.run(
        ha, resources, source_key=ex.source_key, patient_id=PATIENT_ID, zone=zoned.zone
    )
    assert outcome.ok, outcome
    (encounter,) = _sent(fake, "Encounter")
    assert encounter["period"]["start"] == "2025-01-15T00:00:00-05:00"
    vitals = [o for o in _sent(fake, "Observation") if "effectiveDateTime" in o]
    assert vitals
    # (phr_sync moves a second reading of the same test at the same time on by a
    # second, so both stay: the two blood pressures.)
    assert all(o["effectiveDateTime"].startswith("2025-01-15T00:00:0") for o in vitals)
    assert all(o["effectiveDateTime"].endswith("-05:00") for o in vitals)
    # What was read is left as it is: only what is sent changes.
    assert ex.items[2].resource["period"]["start"] == "2025-01-15"


def test_without_a_zone_days_are_utc(settings: Settings, source: Source) -> None:
    fake = FakeHA()
    ex = read(samples.doc(samples.VISIT), source, settings)
    ha = health.sign_in(settings, EMAIL, PASSWORD, fake.transport())
    importer.run(
        ha, [i.resource for i in ex.items], source_key=ex.source_key, patient_id=PATIENT_ID
    )
    (encounter,) = _sent(fake, "Encounter")
    assert encounter["period"]["start"] == "2025-01-15T00:00:00+00:00"
