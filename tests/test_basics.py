"""model, ids, fhir builders and the code tables."""

from __future__ import annotations

import base64
from zoneinfo import ZoneInfo

import pytest

from ha_importer import codes, fhir, ids, ucum
from ha_importer.config import Source
from ha_importer.model import Issue, Item


def test_item_key_and_blocked() -> None:
    item = Item("Labs", "Sodium", "138", {"resourceType": "Observation", "id": "o1"})
    assert item.key == "Observation/o1"
    assert not item.blocked
    item.issues.append(Issue("warning", "check"))
    assert not item.blocked
    item.issues.append(Issue("error", "wrong"))
    assert item.blocked


def test_ids_are_stable_and_normalised() -> None:
    assert ids.source_key(Source("endo", "Example")) == "ha-importer:endo"
    one = ids.record_id("123456", "lab", " Sodium ")
    assert one == ids.record_id("123456", "LAB", "sodium")
    assert one == ids.record_id("123456", "lab", "sodium\n")
    assert one != ids.record_id("123456", "lab", "potassium")
    assert len(one) == 40


def test_concept_and_category() -> None:
    assert fhir.concept("Weight") == {"text": "Weight"}
    assert fhir.concept("Weight", codes.LOINC, "29463-7") == {
        "text": "Weight",
        "coding": [{"system": codes.LOINC, "code": "29463-7", "display": "Weight"}],
    }
    assert fhir.concept("W", codes.LOINC, "1", "Body weight")["coding"][0]["display"] == (
        "Body weight"
    )
    assert fhir.category("s", "c", "d") == [
        {"coding": [{"system": "s", "code": "c", "display": "d"}]}
    ]


def test_number_and_quantity() -> None:
    assert fhir.number("138") == 138
    assert fhir.number("1.05") == 1.05
    unit = codes.UNITS["mg/dl"]
    assert fhir.quantity(5, unit, comparator="<") == {
        "value": 5,
        "comparator": "<",
        "unit": "mg/dL",
        "system": codes.UCUM,
        "code": "mg/dL",
    }
    assert fhir.quantity(5, None, "furlongs") == {"value": 5, "unit": "furlongs"}
    assert fhir.quantity(5, None) == {"value": 5}


def test_ref() -> None:
    r = {"resourceType": "Encounter", "id": "e1"}
    assert fhir.ref(r) == {"reference": "Encounter/e1"}
    assert fhir.ref(r, "Visit") == {"reference": "Encounter/e1", "display": "Visit"}


def test_dates() -> None:
    zone = ZoneInfo("America/New_York")
    assert fhir.us_date("01/15/2025") == "2025-01-15"
    assert fhir.us_date("21/12/2026") == ""
    assert fhir.us_datetime("01/15/2025", "3:15 pm", zone) == "2025-01-15T15:15:00-05:00"
    assert fhir.us_datetime("01/15/2025", "13:06", zone) == "2025-01-15T13:06:00-05:00"
    assert fhir.us_datetime("01/15/2025", "", zone) == ""


@pytest.mark.parametrize(
    ("written", "name", "creds"),
    [
        ("Alex Rivera MD", "Alex Rivera", ["MD"]),
        ("Alex Rivera, PA-C, PhD.", "Alex Rivera", ["PA-C", "PhD"]),
        ("Alex Rivera", "Alex Rivera", []),
    ],
)
def test_split_credentials(written: str, name: str, creds: list[str]) -> None:
    assert fhir.split_credentials(written) == (name, creds)


def test_practitioner_and_organization() -> None:
    assert fhir.practitioner("p1", "Alex Q Rivera MD") == {
        "resourceType": "Practitioner",
        "id": "p1",
        "name": [
            {"text": "Alex Q Rivera", "family": "Rivera", "given": ["Alex", "Q"], "suffix": ["MD"]}
        ],
    }
    assert fhir.practitioner("p2", "Rivera")["name"] == [{"text": "Rivera"}]
    assert fhir.organization("o1", "Example") == {
        "resourceType": "Organization",
        "id": "o1",
        "name": "Example",
    }
    assert fhir.organization("o1", "Example", "Main Office")["alias"] == ["Main Office"]


def test_document_reference_and_note() -> None:
    content = fhir.attachment(b"%PDF-", "application/pdf", "Visit")
    assert base64.b64decode(content["data"]) == b"%PDF-"
    bare = fhir.document_reference("d1", kind="Visit", when="", content=content)
    assert "date" not in bare
    assert "author" not in bare
    assert "context" not in bare
    dated = fhir.document_reference(
        "d1",
        kind="Visit",
        when="2025-01-15",
        content=content,
        encounter={"resourceType": "Encounter", "id": "e1"},
        author="Alex Rivera MD",
    )
    assert dated["date"] == "2025-01-15T00:00:00Z"
    assert dated["author"] == [{"display": "Alex Rivera MD"}]
    assert dated["context"] == {"encounter": [{"reference": "Encounter/e1"}]}
    timed = fhir.note("n1", kind="Note", when="2025-01-15T15:15:00-05:00", text="Hello")
    assert timed["date"] == "2025-01-15T15:15:00-05:00"
    assert base64.b64decode(timed["content"][0]["attachment"]["data"]) == b"Hello"


def test_interpretation() -> None:
    assert fhir.interpretation("H")[0]["coding"][0]["display"] == "High"
    assert fhir.interpretation("") is None
    assert fhir.interpretation("X") is None


def test_find_test() -> None:
    assert codes.find_test("  SODIUM. ").key == "sodium"
    assert codes.find_test("Na").key == "sodium"
    assert codes.find_test("Potasium").key == "potassium"  # a close spelling
    assert codes.find_test("Unobtainium") is None


def test_find_test_new_names() -> None:
    assert codes.find_test("LDL Cholesterol").key == "ldl"  # not HDL, a close spelling
    assert codes.find_test("Neutrophils").key == "neutrophils"
    assert codes.find_test("Neutrophils (Absolute)").key == "neutrophils-absolute"
    assert codes.find_test("Microalb/Creat Ratio").key == "uacr"


def test_find_unit() -> None:
    assert codes.find_unit("mg / dL") == (codes.UNITS["mg/dl"], True)
    assert codes.find_unit("mcg/dL") == (codes.UNITS["ug/dl"], True)
    # OCR's misreadings: the closest unit the test is reported in, before UCUM (which
    # reads mo/dl as months per deciliter)
    assert codes.find_unit("mo/dl", ("mg/dl",)) == (codes.UNITS["mg/dl"], False)
    assert codes.find_unit("mo/dl") == (codes.Unit("mo/dL", "mo/dL"), True)
    # any other unit UCUM reads, as printed
    assert codes.find_unit("nmol/min/mL") == (codes.Unit("nmol/min/mL", "nmol/min/mL"), True)
    assert codes.find_unit("NMOL/MIN/ML", ("mg/dl",)) == (
        codes.Unit("nmol/min/mL", "nmol/min/mL"),
        True,
    )
    assert codes.find_unit("ulU/ML") == (codes.UNITS["uiu/ml"], False)
    assert codes.find_unit("furlongs") == (None, False)
    # grams per liter, never a cell count (x10E9/L), whatever the case
    assert codes.find_unit("g/L") == (codes.Unit("g/L", "g/L"), True)
    assert codes.find_unit("G/L") == (codes.Unit("g/L", "g/L"), True)


def test_units_share_no_spelling() -> None:
    with pytest.raises(ValueError, match="'G/L' spells both g/L and x10E9/L"):
        codes._units(("g/L", "g/L", ()), ("x10E9/L", "10*9/L", ("G/L",)))


def test_reports_in() -> None:
    glucose = codes.find_test("glucose")
    assert glucose.reports_in(codes.UNITS["mg/dl"])
    assert glucose.reports_in(codes.Unit("mg/dL", "mg/dL"))  # any spelling of it
    assert not glucose.reports_in(codes.UNITS["mmol/l"])
    assert codes.find_test("inr").reports_in(codes.UNITS["%"])  # no units: anything


def test_the_tables_hold_together() -> None:
    names: dict[str, str] = {}
    for test in codes.TESTS:
        for name in (test.key, test.display, *test.aliases):
            # every name is the one test's: no alias is another test's
            assert names.setdefault(codes.norm_name(name), test.key) == test.key, name
            assert codes.find_test(name) is test
        assert set(test.units) <= set(codes.UNITS), test.key
        assert isinstance(test.aliases, tuple), test.key
        low, high = test.plausible
        assert low < high, test.key
    assert len({t.key for t in codes.TESTS}) == len(codes.TESTS)
    loincs = [t.loinc for t in codes.TESTS if t.loinc]
    assert len(loincs) == len(set(loincs))
    for key, unit in codes.UNITS.items():
        assert key == codes.norm_unit(key)
        assert ucum.parse(unit.ucum) == unit.ucum, key  # every code is valid UCUM
