"""ranges: a reading's printed reference range, as a biomarker's own range row."""

from __future__ import annotations

from ha_importer import ranges
from ha_importer.ranges import Printed

MG = {"value": 8.3, "unit": "mg/dL", "system": "http://unitsofmeasure.org", "code": "mg/dL"}


def entry(**parts: object) -> dict:
    return {k: ({"value": v} if k in ("low", "high") else v) for k, v in parts.items()}


def test_of_a_fhir_reading() -> None:
    r = {"valueQuantity": MG, "referenceRange": [entry(low=8.4, high=10.2, text="8.4-10.2")]}
    p = ranges.of_resource(r)
    assert p == Printed(8.4, 10.2, "8.4-10.2", "mg/dL", "mg/dL")
    assert p.shown() == "8.4-10.2 mg/dL"
    # bounds go as numbers; the text only when there are none
    assert p.body("unit-1") == {"unit_id": "unit-1", "low": 8.4, "high": 10.2}


def test_of_a_stored_reading() -> None:
    o = {
        "value_quantity": {"value": 3, "unit": "U/L"},
        "reference_range": ["junk", {}, entry(text="Negative")],
    }
    p = ranges.of_observation(o)
    assert p == Printed(text="Negative", unit="U/L", ucum="U/L")
    assert p.shown() == "Negative U/L"
    assert p.body("u") == {"unit_id": "u", "text": "Negative"}
    assert p.same() == (None, None, "Negative", "")


def test_one_sided_and_sex_specific() -> None:
    female = {"coding": [{"system": "x", "code": "female"}]}
    p = ranges.of(
        MG, [entry(high=5, appliesTo=["junk", {"coding": "x"}, {"coding": ["x"]}, female])]
    )
    assert p.sex == "FEMALE"
    assert p.shown() == "<=5 mg/dL (female)"
    assert p.body("u") == {"unit_id": "u", "low": None, "high": 5.0, "sex": "FEMALE"}
    assert ranges.of(MG, [entry(low=1, applies_to="x")]).shown() == ">=1 mg/dL"
    assert ranges.of(MG, [entry(low=1, appliesTo=[{"coding": [{"code": "adult"}]}])]).sex == ""


def test_no_range() -> None:
    assert ranges.of(MG, None) is None
    assert ranges.of(None, [{"low": {"value": "x"}}, {"low": {"value": True}}]) is None
    assert ranges.of(MG, [entry(low=10, high=1)]) is None  # contradicts itself
    assert ranges.of(None, [entry(low=1)]).unit == ""


def test_units() -> None:
    ids = ranges.unit_ids(
        [{"id": "a", "symbol": "mg/dL"}, {"id": "b", "symbol": "MG/DL"}, {"id": "c"}, "junk"]
    )
    assert ids == {"mg/dl": "a"}
    assert ranges.unit_ids(None) == {}
    assert ranges.unit_id(Printed(unit="MG/dl"), ids) == "a"
    assert ranges.unit_id(Printed(unit="milligrams", ucum="mg/dL"), ids) == "a"
    assert ranges.unit_id(Printed(unit="zorks", ucum="zorks"), ids) == ""
    assert ranges.unit_id(Printed(), ids) == ""
    assert ranges.unit_code({"unit": "mg/dl"}) == "mg/dL"


def test_text_that_spells_bounds() -> None:
    """A range stored as text alone (as other sources send it) is read as bounds when
    it spells them, as a lab report's printed range is; other text stays text."""

    def read(text: str, unit: str = "mg/dL") -> Printed | None:
        return ranges.of_observation(
            {"value_quantity": {"value": 1, "unit": unit}, "reference_range": [{"text": text}]}
        )

    assert read("2.6-8.7") == Printed(2.6, 8.7, "2.6-8.7", "mg/dL", "mg/dL")
    assert read("2.6-8.7 mg/dL") == Printed(2.6, 8.7, "2.6-8.7 mg/dL", "mg/dL", "mg/dL")
    assert (read("<100").low, read("<100").high) == (None, 100.0)  # type: ignore[union-attr]
    assert (read("\u2265 60").low, read("\u2265 60").high) == (60.0, None)  # type: ignore[union-attr]
    above = read(">60 mL/min/1.73m^2", "mL/min/1.73m2")
    assert above is not None
    assert (above.low, above.high) == (60.0, None)  # one unit, two ways
    for text in ("negative", "CT neg", "< 10 mg/L", "8.7-2.6", "1-2 x"):
        found = read(text)
        assert found is not None, text
        assert not found.bounds, text
    # the body Health Assistant gets: bounds, not the text
    assert Printed(2.6, 8.7, "2.6-8.7", "mg/dL").body("u") == {
        "unit_id": "u",
        "low": 2.6,
        "high": 8.7,
    }
    assert ranges.text_bounds("< 10 mg/L", "") is None  # another unit than the reading's
