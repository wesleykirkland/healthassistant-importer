"""existing: what Health Assistant already has, ours or a possible duplicate.

Everything here is fictional. Health Assistant's rows are in the shapes its 0.17.1
list endpoints return (seen from the e2e stack; tests/fakeha.py keeps the same)."""

from __future__ import annotations

import base64
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
import pytest
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA
from phr_sync.clients import HealthAssistant
from phr_sync.transform import stable_id

from ha_importer import existing
from ha_importer.existing import OURS, Existing, Match, drug_names

KEY = "ha-importer:endo"
OTHER = "https://fhir.other-clinic.example.test/r4"
LOINC = "http://loinc.org"
SNOMED = "http://snomed.info/sct"
ICD10 = "http://hl7.org/fhir/sid/icd-10-cm"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
CVX = "http://hl7.org/fhir/sid/cvx"


def _sid(rtype: str, rid: str, key: str = KEY) -> str:
    return stable_id(key, rtype, rid)


def _signed_in(fake: FakeHA) -> HealthAssistant:
    ha = HealthAssistant("http://health.example.test", transport=fake.transport())
    ha.sign_in(EMAIL, PASSWORD)
    return ha


def _one(found: Existing, resource: dict, *others: dict) -> Match | None:
    key = f"{resource['resourceType']}/{resource['id']}"
    return found.matches([resource, *others], KEY).get(key)


def _dup(found: Existing, resource: dict, *others: dict) -> str:
    match = _one(found, resource, *others)
    assert match is not None
    assert not match.ours, match
    return match.what


# ---- records, as a reader makes them ------------------------------------------------


def _concept(text: str, system: str = "", code: str = "") -> dict:
    out: dict = {"text": text}
    if code:
        out["coding"] = [{"system": system, "code": code, "display": text}]
    return out


def _obs(
    rid: str = "k",
    value=3.3,
    day: str = "2025-01-15",
    code: str = "2823-3",
    code_text: str = "Potassium",
    **extra,
):
    out = {
        "resourceType": "Observation",
        "id": rid,
        "status": "final",
        "code": _concept(code_text, LOINC, code) if code else {"text": code_text},
        "effectiveDateTime": day,
    }
    if value is not None:
        out["valueQuantity"] = {"value": value, "unit": "mEq/L"}
    return {**out, **extra}


def _ha_obs(value=3.3, when: str = "2025-01-15T00:00:00+00:00", code: str = "2823-3", **extra):
    quantity = {"value": value, "unit": "mEq/L"} if value is not None else None
    return {
        "id": "ha-obs-1",
        "code": _concept("Potassium", LOINC, code) if code else {"text": "Potassium"},
        "effective_datetime": when,
        "value_quantity": quantity,
        "value_string": None,
        "value_codeable_concept": None,
        "component": None,
        "raw_value": value,
        "normalized_value": value,
        **extra,
    }


def _med(rid: str = "m", text: str = "trazodone 100 mg tablet (trazodone)", **extra) -> dict:
    return {
        "resourceType": "MedicationStatement",
        "id": rid,
        "status": "active",
        "subject": {"reference": "Patient/p"},
        "medicationCodeableConcept": {"text": text, **extra},
    }


def _ha_med(text: str = "traZODone 100 MG Oral Tablet", **extra) -> dict:
    return {
        "id": "ha-med-1",
        "code": {"text": text},
        "status": "ACTIVE",
        "start_date": None,
        **extra,
    }


def _event(title: str, *, code=None, onset=None, meta=None, rid: str = "ha-ev-1") -> dict:
    return {
        "id": rid,
        "title": title,
        "coding_system": "custom" if code else None,
        "code": code,
        "onset_date": onset,
        "event_metadata": meta or {},
        "examinations": [],
    }


def _condition(rid: str = "c", text: str = "Hypothyroidism", code: str = "", **extra) -> dict:
    return {
        "resourceType": "Condition",
        "id": rid,
        "subject": {"reference": "Patient/p"},
        "code": _concept(text, ICD10, code),
        **extra,
    }


def _procedure(rid: str = "s", text: str = "Appendectomy", **extra) -> dict:
    return {
        "resourceType": "Procedure",
        "id": rid,
        "status": "completed",
        "code": {"text": text},
        **extra,
    }


def _family(rid: str = "f", who: str = "Mother", *conditions: str) -> dict:
    return {
        "resourceType": "FamilyMemberHistory",
        "id": rid,
        "status": "completed",
        "relationship": {"text": who},
        "condition": [{"code": {"text": c}} for c in conditions],
    }


def _visit(rid: str = "v", day: str = "2025-01-15", doctor: str = "dr", org: str = "org") -> list:
    encounter = {
        "resourceType": "Encounter",
        "id": rid,
        "status": "finished",
        "class": {"code": "AMB"},
        "subject": {"reference": "Patient/p"},
        "period": {"start": day},
        "participant": [{"individual": {"reference": f"Practitioner/{doctor}"}}],
        "serviceProvider": {"reference": f"Organization/{org}"},
    }
    practitioner = {
        "resourceType": "Practitioner",
        "id": doctor,
        "name": [{"text": "Alex Rivera"}],
    }
    organization = {"resourceType": "Organization", "id": org, "name": "Example Endocrinology"}
    return [encounter, practitioner, organization]


def _exam(day: str = "2025-01-15", doctors=("Alex Rivera MD",), org="Example Endocrinology"):
    return {
        "id": "ha-exam-1",
        "examination_date": day,
        "doctors": [{"id": f"doc-{i}", "name": n} for i, n in enumerate(doctors)],
        "organization": {"id": "ha-org-1", "name": org} if org else None,
    }


def _pdf(rid: str = "d", **extra) -> dict:
    data = base64.b64encode(b"%PDF-1.4 fictional").decode()
    return {
        "resourceType": "DocumentReference",
        "id": rid,
        "status": "current",
        "content": [{"attachment": {"contentType": "application/pdf", "data": data}}],
        **extra,
    }


def _note(rid: str = "n", encounter: str = "") -> dict:
    out = {
        "resourceType": "DocumentReference",
        "id": rid,
        "status": "current",
        "content": [
            {"attachment": {"contentType": "text/plain", "data": base64.b64encode(b"Hi").decode()}}
        ],
    }
    if encounter:
        out["context"] = {"encounter": [{"reference": "Location/x"}, {"reference": encounter}]}
    return out


def _vaccine(rid: str = "i", day: str = "2024-10-01T10:00:00-04:00", code: str = "141") -> dict:
    return {
        "resourceType": "Immunization",
        "id": rid,
        "status": "completed",
        "vaccineCode": _concept("Influenza", CVX, code),
        "occurrenceDateTime": day,
    }


# ---- loading -------------------------------------------------------------------------


def test_load_reads_every_list(fake: FakeHA) -> None:
    fake.observations = [_ha_obs() | {"id": f"o{i}"} for i in range(existing.PAGE + 1)]
    fake.medications = [_ha_med()]
    fake.allergies = [{"id": "a1", "code": {"text": "Penicillin"}}]
    fake.vaccinations = [{"id": "v1", "external_id": "x"}]
    fake.events = {"e1": _event("Hypothyroidism")}
    fake.exams = [_exam()]
    fake.documents = [
        {"id": "doc-9", "filename": "Visit [phr-8d0c3466-e61f-5663-a724-985f9c965d33].pdf"}
    ]
    found = Existing.load(_signed_in(fake), PATIENT_ID)
    assert found.warnings == []
    assert found.unknown == set()
    assert len(found.observations) == existing.PAGE + 1  # two pages
    assert [len(x) for x in (found.medications, found.allergies, found.vaccinations)] == [1, 1, 1]
    assert [e["id"] for e in found.events] == ["ha-ev-1"]
    assert found.examinations == [_exam()]
    assert found.documents == {"8d0c3466-e61f-5663-a724-985f9c965d33"}
    assert found.document_ids == {"8d0c3466-e61f-5663-a724-985f9c965d33": "doc-9"}


def test_a_list_that_fails_is_a_warning(fake: FakeHA) -> None:
    fake.fail_lists = {"observations": 500, "allergies": 403, "medications": 502}
    found = Existing.load(_signed_in(fake), PATIENT_ID)
    assert found.unknown == {"observations", "allergies", "medications"}
    assert len(found.warnings) == 3
    assert "Could not check Health Assistant's readings" in found.warnings[0]
    assert "HTTP 500 from /api/v1/observations" in found.warnings[0]
    # Unknown: no note either way, even for what would be ours.
    assert found.matches([_obs()], KEY) == {}
    assert found.matches([_med()], KEY) == {}


def test_health_assistant_out_of_reach(fake: FakeHA) -> None:
    ha = _signed_in(fake)
    fake.unreachable = True
    found = Existing.load(ha, PATIENT_ID)
    assert found.unknown == set(existing._LISTS)
    assert all("ConnectError" in w for w in found.warnings)


def test_an_answer_that_is_not_json(fake: FakeHA) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v1/allergies"):
            return httpx.Response(200, text="<html>")
        return fake.handle(request)

    ha = HealthAssistant("http://health.example.test", transport=httpx.MockTransport(handle))
    ha.sign_in(EMAIL, PASSWORD)
    found = Existing.load(ha, PATIENT_ID)
    assert found.unknown == {"allergies"}


@pytest.fixture
def fake() -> FakeHA:
    return FakeHA()


# ---- ours: updated in place ----------------------------------------------------------


def test_our_earlier_import_is_recognised_everywhere() -> None:
    visit = _visit()
    found = Existing(
        observations=[_ha_obs(value=9.9) | {"id": _sid("Observation", "k")}],
        medications=[_ha_med("Something else") | {"id": _sid("MedicationStatement", "m")}],
        allergies=[{"id": _sid("AllergyIntolerance", "a"), "code": {"text": "Penicillin"}}],
        events=[
            _event("Hypothyroidism", rid=_sid("Condition", "c")),
            _event("Procedure: Appendectomy", meta={"phr_sync_key": _sid("Procedure", "s")}),
            _event("Note: x", meta={"phr_sync_key": _sid("DocumentReference", "n")}),
            {"id": "bare"},  # no metadata at all
        ],
        examinations=[
            {
                "id": _sid("Encounter", "v"),
                "doctors": [{"id": _sid("Practitioner", "dr")}, None],
                "organization": {"id": _sid("Organization", "org")},
            }
        ],
        vaccinations=[{"id": "x", "external_id": _sid("Immunization", "i")}, {"id": "y"}],
        documents={_sid("DocumentReference", "d#attachment0")},
    )
    resources = [
        _obs(),
        _med(),
        {"resourceType": "AllergyIntolerance", "id": "a", "patient": {"reference": "Patient/p"}},
        _condition(),
        _procedure(),
        _note(),
        _note("vn", encounter="Encounter/v"),
        *visit,
        _vaccine(),
        _pdf(),
    ]
    got = found.matches(resources, KEY)
    assert set(got) == {f"{r['resourceType']}/{r['id']}" for r in resources}
    assert all(m.ours and m.text == OURS for m in got.values())


def test_what_cannot_be_told_has_no_note() -> None:
    found = Existing(documents={"someone-else"})
    assert found.matches([_pdf()], KEY) == {}  # a file not uploaded yet
    # A visit note whose visit is not there yet.
    assert found.matches([_note("vn", encounter="Encounter/v")], KEY) == {}
    # No list to look in (a report, a device), or no id.
    report = {"resourceType": "DiagnosticReport", "id": "r", "status": "final", "code": {}}
    nameless = {"resourceType": "Observation", "code": {"text": "x"}}
    assert found.matches([report, nameless, {"id": "no-type"}], KEY) == {}
    # Lists that could not be read.
    unknown = Existing(unknown={"documents", "examinations"})
    assert unknown.matches([_pdf(), _note("vn", encounter="Encounter/v"), *_visit()], KEY) == {}


def test_an_event_type_with_no_fact_to_compare() -> None:
    found = Existing(events=[_event("Appointment: Follow-up")])
    appointment = {
        "resourceType": "Appointment",
        "id": "ap",
        "status": "booked",
        "serviceType": [{"text": "Follow-up"}],
    }
    assert found.matches([appointment, _note()], KEY) == {}


# ---- duplicates: readings ------------------------------------------------------------


def test_the_same_reading() -> None:
    found = Existing(observations=[_ha_obs(3.30000001)])
    assert _dup(found, _obs()) == "Potassium 3.3 mEq/L, 2025-01-15"
    # Another value, another day, another test: not the same reading.
    assert _one(found, _obs(value=3.4)) is None
    assert _one(found, _obs(day="2025-01-16")) is None
    assert _one(found, _obs(code="2951-2")) is None
    # No day to compare on.
    assert _one(found, _obs(day="")) is None
    assert _one(found, _obs(day="sometime")) is None


def test_a_reading_named_without_a_code() -> None:
    found = Existing(observations=[_ha_obs(code="")])
    assert _dup(found, _obs(code=""))
    # One side coded, the other not: the names decide.
    assert _dup(found, _obs())


def test_a_reading_late_in_the_evening_lands_on_the_next_day_in_utc() -> None:
    found = Existing(observations=[_ha_obs(when="2025-01-16T02:30:00+00:00")])
    assert _dup(found, _obs(day="2025-01-15T21:30:00-05:00"))
    naive = Existing(observations=[_ha_obs(when="2025-01-15T09:00:00")])
    assert _dup(naive, _obs(day="2025-01-15T09:00:00Z"))
    broken = Existing(observations=[_ha_obs(when="2025-01-15T99:00")])
    assert _dup(broken, _obs())


def test_a_reading_health_assistant_converted() -> None:
    # Sent in mg/dL, kept in mmol/L: raw_value is what was sent.
    glucose = _ha_obs(6.2159, code="2345-7") | {"raw_value": 112.0, "normalized_value": 6.2159}
    found = Existing(observations=[glucose])
    assert _dup(found, _obs(value=112, code="2345-7")) == "Potassium 6.2159 mEq/L, 2025-01-15"
    # A body weight in lb is sent in kg (phr_sync's fitting) and compared so.
    weight = _ha_obs(68.039, code="29463-7") | {"raw_value": None, "normalized_value": None}
    found = Existing(observations=[weight])
    lbs = _obs(value=150, code="29463-7")
    lbs["valueQuantity"] = {
        "value": 150,
        "unit": "lb",
        "system": "http://unitsofmeasure.org",
        "code": "[lb_av]",
    }
    assert _dup(found, lbs)


def test_a_blood_pressure_panel() -> None:
    def bp(systolic, diastolic, camel=True) -> list:
        key = "valueQuantity"
        return [
            {"code": _concept("Systolic", LOINC, "8480-6"), key: {"value": systolic}},
            {"code": _concept("Diastolic", LOINC, "8462-4"), key: {"value": diastolic}},
            "junk",
            {"code": {"text": "Position"}},  # no value
        ]

    panel = _ha_obs(None, code="85354-9") | {"component": bp(120, 80)}
    found = Existing(observations=[panel])
    sitting = _obs(value=None, code="85354-9", component=bp(120, 80))
    standing = _obs(value=None, code="85354-9", component=bp(118, 76))
    assert _dup(found, sitting) == "Potassium 120/80, 2025-01-15"
    assert _one(found, standing) is None
    # A panel is not a single number.
    assert _one(found, _obs(value=120, code="85354-9")) is None


def test_coded_and_text_readings() -> None:
    never = _concept("Never smoker", SNOMED, "266919005")
    smoking = _ha_obs(None, code="72166-2") | {"raw_value": None, "value_codeable_concept": never}
    found = Existing(observations=[smoking])
    ours = _obs(value=None, code="72166-2", valueCodeableConcept=never)
    assert _dup(found, ours) == "Potassium Never smoker, 2025-01-15"
    current = _concept("Current every day smoker", SNOMED, "449868002")
    assert _one(found, _obs(value=None, code="72166-2", valueCodeableConcept=current)) is None
    # Words only.
    text = _ha_obs(None, code="5778-6") | {"raw_value": None, "value_string": "Yellow"}
    found = Existing(observations=[text])
    assert _dup(found, _obs(value=None, code="5778-6", valueString="yellow")) == (
        "Potassium Yellow, 2025-01-15"
    )
    # Nothing to compare: no value on either side is not the same reading.
    empty = _ha_obs(None, code="5778-6") | {"raw_value": None, "normalized_value": True}
    assert _one(Existing(observations=[empty]), _obs(value=None, code="5778-6")) is None


# ---- duplicates: medications, allergies ----------------------------------------------


@pytest.mark.parametrize(
    ("text", "names"),
    [
        ("trazodone 100 mg tablet (trazodone)", {"trazodone"}),
        ("traZODone 100 MG Oral Tablet", {"trazodone"}),
        ("Vitamin D3 (cholecalciferol) 1000 unit", {"vitamin d3", "cholecalciferol"}),
        ("Vitamin B12 1000 mcg", {"vitamin b12"}),
        ("Insulin", {"insulin"}),
        ("sertraline (as hydrochloride) 50 mg", {"sertraline", "hydrochloride"}),
        ("0.9 % sodium chloride (oral)", {"sodium"}),
        ("100 mg", set()),
    ],
)
def test_drug_names(text: str, names: set[str]) -> None:
    assert drug_names(text) == names


def test_the_same_medication() -> None:
    found = Existing(medications=[_ha_med(start_date="2024-03-01T00:00:00Z")])
    assert _dup(found, _med()) == "traZODone 100 MG Oral Tablet, active, since 2024-03-01"
    assert _one(found, _med(text="Sertraline 50 mg")) is None
    # By RxNorm code when both sides have one, whatever the words.
    coded = _ha_med("Desyrel") | {"code": _concept("Desyrel", RXNORM, "856377"), "status": None}
    found = Existing(medications=[coded])
    ours = _med(coding=[{"system": RXNORM, "code": "856377"}])
    assert _dup(found, ours) == "Desyrel"
    other = _med(coding=[{"system": RXNORM, "code": "1"}])
    assert _one(found, other) is None


def test_the_same_allergy() -> None:
    found = Existing(allergies=[{"id": "x", "code": {"text": "Penicillin"}}, {"id": "y"}])
    allergy = {
        "resourceType": "AllergyIntolerance",
        "id": "a",
        "patient": {"reference": "Patient/p"},
        "code": {"text": "penicillin"},
    }
    assert _dup(found, allergy) == "allergy: Penicillin"
    assert _one(found, allergy | {"code": {"text": "Sulfa drugs"}}) is None
    nameless = Existing(allergies=[{"id": "x", "code": {"coding": [{"code": "7980"}]}}])
    assert _dup(nameless, allergy | {"code": {"coding": [{"code": "7980"}]}}) == "allergy: unnamed"


# ---- duplicates: clinical events -----------------------------------------------------


def test_the_same_condition() -> None:
    found = Existing(events=[_event("Hypothyroidism, unspecified", code="E03.9")])
    # The same code, however written; the title does not matter then.
    assert _dup(found, _condition(text="Hypothyroid", code="e039")) == "Hypothyroidism, unspecified"
    # Codes on both sides that differ: not the same.
    assert _one(found, _condition(text="Hypothyroidism, unspecified", code="E03.8")) is None
    # No code on one side: the words.
    assert _dup(found, _condition(text="hypothyroidism unspecified"))
    assert _one(found, _condition(text="Hypothyroidism")) is None


def test_codes_kept_in_event_metadata() -> None:
    meta = {"codes": ["icd10cm|E55.9", 7]}
    found = Existing(events=[_event("Vitamin D deficiency", meta=meta, onset="2025-01-15")])
    assert _dup(found, _condition(text="Low vitamin D", code="E55.9")) == (
        "Vitamin D deficiency, 2025-01-15"
    )


def test_a_procedure_is_not_taken_for_a_condition() -> None:
    found = Existing(events=[_event("Procedure: Appendectomy")])
    assert _one(found, _condition(text="Appendectomy")) is None
    assert _dup(found, _procedure()) == "Procedure: Appendectomy"
    # Typed by hand, with no label.
    assert _dup(Existing(events=[_event("appendectomy")]), _procedure())


def test_what_happens_on_a_day_must_be_on_the_same_day() -> None:
    found = Existing(events=[_event("Order: TSH", onset="2025-01-15T00:00:00Z")])
    order = {
        "resourceType": "ServiceRequest",
        "id": "o",
        "status": "active",
        "intent": "order",
        "code": {"text": "TSH"},
    }
    assert _dup(found, order | {"authoredOn": "2025-01-15"})
    assert _one(found, order | {"authoredOn": "2025-03-01"}) is None
    assert _dup(found, order)  # undated: the title decides
    period = _procedure(performedPeriod={"start": "2025-01-15"})
    assert _dup(Existing(events=[_event("Appendectomy", onset="2025-01-15")]), period)
    empty = _procedure(performedPeriod={})
    assert _dup(Existing(events=[_event("Appendectomy")]), empty)


def test_an_event_titled_from_another_field() -> None:
    given = {
        "resourceType": "MedicationAdministration",
        "id": "ma",
        "status": "completed",
        "medicationCodeableConcept": {"text": "Ketorolac"},
        "effectiveDateTime": "2025-01-15",
    }
    found = Existing(events=[_event("Medication given: Ketorolac")])
    assert _dup(found, given)
    titled = {
        "resourceType": "Procedure",
        "id": "p",
        "status": "completed",
        "code": [],
        "category": [{"text": "Colonoscopy"}],
    }
    assert _dup(Existing(events=[_event("Colonoscopy")]), titled)
    untitled = {"resourceType": "Procedure", "id": "q", "status": "completed", "code": "x"}
    assert _one(Existing(events=[_event("Colonoscopy")]), untitled) is None


def test_the_same_family_history() -> None:
    found = Existing(
        events=[
            _event("Godparent: Gout"),  # not a family-history title
            _event("Family history: Mother: Osteoporosis, Hypertension", onset="2025-01-15"),
            _event("Family history: Brother", rid="b"),
        ]
    )
    assert _dup(found, _family("f", "mother", "hypertension")) == (
        "Family history: Mother: Osteoporosis, Hypertension, 2025-01-15"
    )
    assert _one(found, _family("f", "Mother", "Asthma")) is None
    assert _one(found, _family("f", "Mother")) is None  # names nothing; theirs does
    assert _dup(found, _family("f", "Brother")) == "Family history: Brother"
    assert _one(found, _family("f", "Brother", "Gout")) is None
    nobody = _family("f", "") | {"relationship": None, "condition": [None]}
    assert _one(found, nobody) is None


# ---- duplicates: visits, vaccinations -----------------------------------------------


def test_the_same_visit() -> None:
    encounter, practitioner, organization = _visit()
    key = f"Encounter/{encounter['id']}"
    resources = [encounter, practitioner, organization]

    def what(found: Existing) -> str | None:
        match = found.matches(resources, KEY).get(key)
        return match.what if match else None

    assert what(Existing(examinations=[_exam()])) == (
        "visit on 2025-01-15 with Alex Rivera MD at Example Endocrinology"
    )
    # The same doctor at another place, or the same place with another doctor.
    assert what(Existing(examinations=[_exam(org="Elsewhere")]))
    assert what(Existing(examinations=[_exam(doctors=(), org="example endocrinology")])) == (
        "visit on 2025-01-15 at example endocrinology"
    )
    # Another day, or neither the doctor nor the place.
    assert what(Existing(examinations=[_exam(day="2025-01-16")])) is None
    assert what(Existing(examinations=[_exam(doctors=("Sam Lee",), org=None)])) is None


def test_a_visit_with_nothing_to_compare() -> None:
    found = Existing(examinations=[_exam()])
    undated = _visit()[0] | {"period": {}}
    assert _one(found, undated) is None
    # Names no doctor and no facility.
    bare = {
        "resourceType": "Encounter",
        "id": "v",
        "status": "finished",
        "class": {"code": "AMB"},
        "period": {"end": "2025-01-15"},
    }
    assert _one(found, bare) is None


def test_the_same_vaccination() -> None:
    flu = {
        "id": "x",
        "vaccine_code": _concept("Influenza", CVX, "141"),
        "administered_at": "2024-10-01T14:00:00Z",
    }
    found = Existing(vaccinations=[flu])
    assert _dup(found, _vaccine()) == "vaccination: Influenza, 2024-10-01"
    assert _one(found, _vaccine(day="2024-11-01")) is None
    assert _one(found, _vaccine(code="150")) is None
    assert _one(found, _vaccine() | {"occurrenceDateTime": None}) is None
    unnamed = flu | {"vaccine_code": {"coding": [{"code": "141"}]}}
    assert _dup(Existing(vaccinations=[unnamed]), _vaccine()) == "vaccination: vaccine, 2024-10-01"


def test_match_text() -> None:
    assert Match(True).text == OURS
    assert Match(False, "Potassium 3.3 mEq/L, 2025-01-15").text == (
        "possible duplicate: already in Health Assistant (Potassium 3.3 mEq/L, 2025-01-15)"
    )
    assert OTHER  # another source's key: a different id for the same record
    assert _sid("Observation", "k", OTHER) != _sid("Observation", "k")


# ---- biomarkers ----------------------------------------------------------------------


def _bio(name: str, code=None, **extra) -> dict:
    return {
        "id": f"bio-{name}",
        "slug": name.lower().replace(" ", "-"),
        "code": code,
        "name": name,
        "aliases": [],
        "value_type": "quantity",
        "class_concept_slug": None,
        "class_concept_name": None,
        "tenant_id": None,
        **extra,
    }


NONE = "no biomarker in Health Assistant: "
CATALOG = [
    _bio(
        "Fasting Glucose",
        "2345-7",
        aliases=["Glucose", "FBS"],
        class_concept_name="Blood Laboratory",
    ),
    _bio("Sodium (system)", "2951-2", class_concept_slug="blood-laboratory"),
    _bio("Sodium", "2951-2", tenant_id="t1"),
    _bio("Smoking", "72166-2", value_type="state"),
    _bio("Odd one", None, slug="calcium-corrected"),
]


@pytest.mark.parametrize(
    ("reading", "text"),
    [
        # By LOINC; the account's own entry first.
        (_obs(code="2951-2"), "biomarker \u201cSodium\u201d (with no category)"),
        # By name, then alias (case folded), then the slug of the name.
        (
            _obs(code="", code_text="fasting glucose"),
            "biomarker \u201cFasting Glucose\u201d (in Blood Laboratory)",
        ),
        (
            _obs(code="", code_text="GLUCOSE"),
            "biomarker \u201cFasting Glucose\u201d (in Blood Laboratory)",
        ),
        (
            _obs(code="", code_text="Calcium, corrected"),
            "biomarker \u201cOdd one\u201d (with no category)",
        ),
        # Not in the catalog: Health Assistant adds it on import.
        (
            _obs(code="99999-9", code_text="Calcium, corrected for albumin"),
            "new biomarker \u201cCalcium, corrected for albumin\u201d (Health Assistant adds it, "
            "with no category)",
        ),
        (
            _obs(code="", code_text="Respiratory rate"),
            "new biomarker \u201cRespiratory rate\u201d (Health Assistant adds it, in Vital Signs)",
        ),
        # Nothing to find it by, nothing to name a new one.
        (
            _obs(code="99999-9", code_text=""),
            NONE + "none for LOINC 99999-9, and no name to create one from",
        ),
        (
            _obs(code="", code_text=""),
            NONE + "none for this test, and no name to create one from",
        ),
        # A value the biomarker cannot hold.
        (
            _obs(code="72166-2", value=1),
            NONE + "\u201cSmoking\u201d holds states, and this reading is not one of its states",
        ),
        (
            _obs(code="72166-2", value=None, valueString="never"),
            NONE + "\u201cSmoking\u201d holds states, and this reading is not one of its states",
        ),
        (
            _obs(code="2951-2", value=None, valueCodeableConcept={"text": "high"}),
            NONE + "\u201cSodium\u201d holds numbers, and this reading is a coded answer",
        ),
        (
            _obs(code="", code_text="Mood", value=None, valueCodeableConcept={"text": "good"}),
            NONE + "a new one would hold numbers, and this reading is a coded answer",
        ),
    ],
)
def test_the_biomarker_a_reading_goes_to(reading: dict, text: str) -> None:
    found = Existing(biomarkers=CATALOG).biomarker(reading)
    assert found is not None
    assert found.text == text


def test_a_state_reading_and_an_unnamed_entry() -> None:
    coded = _obs(code="72166-2", value=None, valueCodeableConcept={"text": "Never"})
    assert Existing(biomarkers=CATALOG).biomarker(coded) == existing.Biomarker(
        "Smoking", id="bio-Smoking"
    )
    nameless = [_bio("x", "1-1") | {"name": None, "slug": "nameless"}]
    assert Existing(biomarkers=nameless).biomarker(_obs(code="1-1")).name == "nameless"
    other_system = _obs(code="")
    other_system["code"]["coding"] = ["junk", {"system": "http://snomed.info/sct", "code": "1-1"}]
    assert Existing(biomarkers=nameless).biomarker(other_system).new


def test_no_catalog_no_biomarker_note(fake: FakeHA) -> None:
    fake.fail_lists = {"biomarkers": 500}
    found = Existing.load(_signed_in(fake), PATIENT_ID)
    assert found.unknown == {"biomarkers"}
    assert "readings are shown without the biomarker each would go to" in found.warnings[0]
    assert found.biomarker(_obs()) is None


def test_a_bare_date_is_the_day_where_the_documents_are() -> None:
    # Sent as the start of 15 January in Sydney: 14 January, 13:00 UTC.
    stored = _ha_obs(when="2025-01-14T13:00:00+00:00")
    assert _one(Existing(observations=[stored]), _obs()) is None
    sydney = Existing(observations=[stored], zone=ZoneInfo("Australia/Sydney"))
    assert _dup(sydney, _obs())


def test_a_new_biomarker_is_prepared_with_a_distinct_name() -> None:
    from ha_importer import loinc
    from ha_importer.existing import biomarker_for

    table = loinc.require("")
    coding = [{"system": "http://loinc.org", "code": "2947-0"}]
    blood = {"code": {"text": "Na whole blood", "coding": coding}}

    def named(*names: str) -> str:
        catalog = [{"id": n, "name": n, "code": "x", "tenant_id": "t"} for n in names]
        found = biomarker_for(blood, catalog, table)
        assert found.prepare is not None
        return found.prepare.name

    assert named() == "Sodium"
    assert named("SODIUM") == "Sodium (blood)"
    assert named("Sodium", "Sodium (blood)") == "Sodium (LOINC 2947-0)"
    # another test, a code LOINC's table lacks, a system one: none to add its name to
    catalog = [
        {"id": "a", "name": "A", "code": "2951-2", "tenant_id": "t"},
        {"id": "b", "name": "B", "code": "90000-9", "tenant_id": "t"},
        {"id": "c", "name": "C", "code": "2951-2", "tenant_id": None},
    ]
    assert biomarker_for(blood, catalog, table).prepare.alias_for == ""


def test_a_document_already_there_carries_its_health_assistant_id() -> None:
    found = Existing(
        documents={_sid("DocumentReference", "d#attachment0")},
        document_ids={_sid("DocumentReference", "d#attachment0"): "doc-9"},
    )
    resource = {
        "resourceType": "DocumentReference",
        "id": "d",
        "content": [{"attachment": {"contentType": "application/pdf", "data": "JVBERg=="}}],
    }
    match = found.matches([resource], KEY)["DocumentReference/d"]
    assert match.ours
    assert match.document_id == "doc-9"


def test_document_ids_are_read_across_pages_and_skip_untagged_files(fake: FakeHA) -> None:
    tagged = [
        {"id": f"doc-{n}", "filename": f"Visit [phr-{uuid5(NAMESPACE_URL, str(n))}].pdf"}
        for n in range(201)
    ]
    fake.documents = [{"id": "plain", "filename": "scan.pdf"}, {"id": "none"}, *tagged]
    found = Existing.load(_signed_in(fake), PATIENT_ID)
    assert len(found.document_ids) == 201
    assert set(found.document_ids.values()) == {d["id"] for d in tagged}
