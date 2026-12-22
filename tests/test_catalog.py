"""catalog: planning the tidy-up of the biomarker catalog, and applying it against a
fake Health Assistant. Every biomarker, reading and LOINC row here is made up."""

from __future__ import annotations

import tomllib
from typing import Any

import httpx
import pytest
from fakeha import EMAIL, PASSWORD, FakeHA
from phr_sync.clients import HealthAssistant, SyncError

from ha_importer import catalog, health, loinc, ranges
from ha_importer.config import Settings

LOINC_URL = "http://loinc.org"
CONCEPTS = {
    "blood-laboratory": "concept-blood-laboratory",
    "urine-laboratory": "concept-urine-laboratory",
    "vital-signs": "concept-vital-signs",
}


def bio(
    bid: str,
    name: str,
    code: str | None = None,
    *,
    tenant: bool = True,
    category: str = "",
    aliases: tuple[str, ...] = (),
    value_type: str = "quantity",
    unit: str = "",
    system: str = "",
) -> dict[str, Any]:
    return {
        "id": bid,
        "slug": bid,
        "name": name,
        "code": code,
        "coding_system": system or ("loinc" if code else "custom"),
        "aliases": list(aliases),
        "value_type": value_type,
        "class_concept_id": f"concept-{category}" if category else None,
        "class_concept_slug": category or None,
        "class_concept_name": category.replace("-", " ").title() if category else None,
        "preferred_unit_symbol": unit or None,
        "scope": "tenant" if tenant else "system",
        "tenant_id": "tenant-1" if tenant else None,
    }


def obs(
    bid: str | None, text: str | None, code: str = "", unit: str = "g/dL", **value: Any
) -> dict[str, Any]:
    concept: dict[str, Any] = {} if text is None else {"text": text}
    if code:
        concept["coding"] = [{"system": LOINC_URL, "code": code}]
    out = {"biomarker_id": bid, "code": concept}
    out |= value or {"value_quantity": {"value": 4.1, "unit": unit}}
    return out


def by_kind(p: catalog.Plan, kind: str) -> list[catalog.Change]:
    return [c for c in p.changes if c.kind == kind]


def absent_code() -> str:
    """A code with a good check digit that the synthetic table does not have."""
    table = loinc.require("")
    for n in range(90000, 90100):
        for d in range(10):
            code = f"{n}-{d}"
            if loinc.check_digit_ok(code) and table.get(code) is None:
                return code
    raise AssertionError  # pragma: no cover


@pytest.fixture
def table() -> loinc.Table:
    return loinc.require("")


# ---- planning ---------------------------------------------------------------------------


def test_rename_categorize_and_merge(table: loinc.Table) -> None:
    rows = [
        bio("t1", "alb", "61151-7", aliases=("ALB ",)),
        bio("t2", "Albumin (lab)", "1751-7"),
        bio("t3", "Na", "2951-2", category="blood-laboratory"),
        bio("t4", "Creat urine", "2161-8"),
    ]
    readings = [
        obs("t1", "alb", "61151-7"),
        obs("t2", "Albumin", "1751-7"),
        obs("t2", "Albumin", "1751-7", unit="g/dl"),  # one unit, spelled two ways
        obs("t3", "Na", unit="mmol/L"),
    ]
    p = catalog.plan(rows, readings, table, CONCEPTS)
    (merge,) = by_kind(p, "merge")
    assert merge.apply  # same test, same units
    assert (merge.biomarker, merge.target, merge.readings) == ("t1", "t2", 1)
    assert merge.after == "merged into Albumin (lab) (LOINC 1751-7)"
    assert "only the method differs (BCG vs no method)" in merge.why
    assert merge.aliases == ["alb"]  # "ALB " is the same alias
    assert merge.texts == ["alb"]
    renames = {c.biomarker: c for c in by_kind(p, "rename")}
    assert set(renames) == {"t2", "t3", "t4"}  # not t1: merged away
    assert renames["t2"].name == "Albumin"
    assert renames["t2"].aliases[0] == "Albumin (lab)"  # the old name is kept
    assert renames["t3"].name == "Sodium"
    assert renames["t3"].aliases == ["Na", "sodium, serum"]  # once each, never the name
    assert renames["t3"].readings == 1
    assert renames["t4"].name == "Creatinine, urine"
    categories = {c.biomarker: c for c in by_kind(p, "categorize")}
    assert set(categories) == {"t2", "t4"}  # t3 already has one
    assert (categories["t4"].category_slug, categories["t4"].category_id) == (
        "urine-laboratory",
        "concept-urine-laboratory",
    )
    assert categories["t4"].category == "Urine Laboratory"
    assert [c.kind for c in p.changes] == ["rename"] * 3 + ["categorize"] * 2 + ["merge"]
    assert p.counted
    assert p.loinc.startswith("LOINC 9.2 table")
    assert len(p.fingerprint) == 16


def test_merges_that_are_not_ticked(table: loinc.Table) -> None:
    rows = [
        bio("t1", "Albumin", "1751-7"),
        bio("t2", "alb bcg", "61151-7", unit="g/L"),
        bio("t3", "CO2", "2028-9"),
        bio("t4", "HCO3", "1963-8"),
        bio("t5", "eGFR", "98979-8"),
        bio("t6", "GFR MDRD", "33914-3"),
        bio("t7", "ALP", "6768-6"),
        bio("t8", "ALP enz", "77141-0"),
    ]
    readings = [
        obs("t1", "Albumin"),
        obs("t1", "Albumin"),
        obs("t8", None),  # no name: cannot be relinked
        obs("t7", "ALP"),
        obs("t7", "ALP"),
    ]
    merges = {c.biomarker: c for c in by_kind(catalog.plan(rows, readings, table), "merge")}
    # not t5/t6: eGFR by two formulas are different tests, never merged
    assert set(merges) == {"t2", "t4", "t8"}
    assert merges["t2"].warnings == ["units differ: g/L, g/dL"]
    assert merges["t4"].warnings == ["LOINC names these apart: Bicarbonate / Carbon dioxide"]
    assert "1 of its readings have no name" in merges["t8"].warnings[0]
    assert not any(c.apply for c in merges.values())
    assert merges["t4"].target == "t3"  # LOINC's more common code


def test_a_method_can_be_the_whole_difference(table: loinc.Table) -> None:
    """Only the same LOINC method merges: an aerobic and an anaerobic culture are two
    tests, and so are a measured and a calculated body surface; the method-less code
    joins a single chemistry assay's only."""
    rows = [
        bio("t1", "culture, aerobic", "634-6"),
        bio("t2", "culture, anaerobic", "635-3"),
        bio("t3", "BSA", "8277-6"),
        bio("t4", "BSA Measured", "3139-3"),
    ]
    readings = [obs("t1", "culture, aerobic"), obs("t3", "BSA"), obs("t4", "BSA Measured")]
    assert by_kind(catalog.plan(rows, readings, table), "merge") == []


def test_a_merge_target_takes_the_plain_name(table: loinc.Table) -> None:
    """The method-less albumin merges into the BCG one that has more readings, and the
    kept biomarker is named "Albumin", not after its method."""
    rows = [bio("t1", "alb", "61151-7"), bio("t2", "Albumin", "1751-7")]
    readings = [obs("t1", "alb"), obs("t1", "alb"), obs("t2", "Albumin")]
    p = catalog.plan(rows, readings, table, CONCEPTS)
    (merge,) = by_kind(p, "merge")
    assert (merge.biomarker, merge.target) == ("t2", "t1")
    (rename,) = by_kind(p, "rename")
    assert (rename.biomarker, rename.name) == ("t1", "Albumin")


def test_system_biomarkers_are_never_changed_or_merged_into(table: loinc.Table) -> None:
    rows = [
        bio("s1", "Albumin", "1751-7", tenant=False, category="blood-laboratory"),
        bio("s2", "Fasting Glucose", "2345-7", tenant=False),
        bio("t1", "alb", "61151-7"),
        bio("t2", "Glucose", "2345-7", category="blood-laboratory"),
        bio("t3", "Sodium", "2947-0"),
        bio("s3", "Sodium", "2951-2", tenant=False),
    ]
    p = catalog.plan(rows, [], table)
    assert by_kind(p, "merge") == []
    assert p.left_alone[
        "the same test as Health Assistant's own biomarker; only a system admin can merge "
        "into that: kept apart"
    ] == [
        "alb (LOINC 61151-7) (system: Albumin (LOINC 1751-7))",
        "Glucose (LOINC 2345-7) (system: Fasting Glucose (LOINC 2345-7))",
    ]
    renames = {c.biomarker: c.name for c in by_kind(p, "rename")}
    # "Albumin" and "Sodium" are taken by system biomarkers: qualified
    assert renames == {"t1": "Albumin (BCG)", "t3": "Sodium (blood)"}
    assert {c.biomarker for c in p.changes} == {"t1", "t3"}


def test_names_kept_distinct(table: loinc.Table) -> None:
    rows = [
        bio("t1", "Na", "2951-2"),
        bio("t2", "Na blood", "2947-0"),
        bio("t3", "Sodium (blood)", None),  # takes the qualified name too
    ]
    renames = {c.biomarker: c.name for c in by_kind(catalog.plan(rows, [], table), "rename")}
    assert renames == {"t1": "Sodium"}  # t2 has nothing distinct left: keeps its name


def ranged(o: dict[str, Any], low: float | None, high: float | None, text: str = "") -> dict:
    entry: dict[str, Any] = {"text": text} if text else {}
    unit = o["value_quantity"]["unit"]
    if low is not None:
        entry["low"] = {"value": low, "unit": unit}
    if high is not None:
        entry["high"] = {"value": high, "unit": unit}
    return o | {"reference_range": [entry]}


def test_coding_by_the_importers_own_names(table: loinc.Table) -> None:
    rows = [
        bio("t1", "Calcium, corrected for albumin", None),
        bio("t2", "HGB", None),  # one of the names the importer reads hemoglobin by
        bio("t3", "Blood thing", None, aliases=("hct",)),  # only an alias matches
        bio("t4", "plt", None),  # platelets, but its readings are not in a count unit
        bio("t5", "mon%", None),  # no test of the importer's is named so
        bio("t6", "Glucose", "x-1", system="custom"),  # a code of its own: kept
        bio("s1", "Hemoglobin", "718-7", tenant=False, category="blood-laboratory"),
    ]
    readings = [
        obs("t1", "Corrected Calcium", unit="mg/dL"),
        obs("t2", "HGB", unit="g/dL"),
        obs("t4", "plt", unit="mg/dL"),
    ]
    p = catalog.plan(rows, readings, table, CONCEPTS)
    codes_ = {c.biomarker: c for c in by_kind(p, "code")}
    assert set(codes_) == {"t1", "t2", "t3"}
    assert codes_["t1"].apply
    assert (codes_["t1"].code, codes_["t1"].expect_code, codes_["t1"].readings) == (
        "46099-8",
        "",
        1,
    )
    assert codes_["t1"].before == "Calcium, corrected for albumin: no LOINC code"
    assert codes_["t1"].why.startswith(
        "its name \u201cCalcium, corrected for albumin\u201d is the importer's test"
    )
    assert "LOINC 46099-8" in codes_["t1"].why
    # The system's Hemoglobin has the code: coded, HGB would take its readings
    assert not codes_["t2"].apply
    assert codes_["t2"].code == "718-7"
    assert (
        codes_["t2"]
        .warnings[0]
        .startswith("Health Assistant's own Hemoglobin (LOINC 718-7) has this code")
    )
    assert not codes_["t3"].apply  # by an alias: proposed, not ticked
    assert codes_["t3"].warnings == ["matched by one of its aliases only"]
    assert "its alias \u201chct\u201d" in codes_["t3"].why
    # Planned with their new codes: applied after the code changes, not stale
    cats = {c.biomarker: c for c in by_kind(p, "categorize")}
    assert (cats["t1"].expect_code, cats["t1"].category_slug) == ("46099-8", "blood-laboratory")
    # HGB is the system's Hemoglobin: kept apart (a Manager cannot merge into it)
    kept = p.left_alone[
        "the same test as Health Assistant's own biomarker; only a system admin can merge "
        "into that: kept apart"
    ]
    assert kept == ["HGB (LOINC 718-7) (system: Hemoglobin (LOINC 718-7))"]
    renames = {c.biomarker: c for c in by_kind(p, "rename")}
    assert renames["t2"].name == "Hemoglobin (blood)"
    # ... planned with the code it is not (yet) given: unticked with it
    assert not renames["t2"].apply
    assert renames["t2"].warnings == ["planned with the code above, which is not ticked: tick both"]
    assert cats["t1"].apply
    assert p.left_alone[
        "named as one of the importer's tests, but its readings' units are not ones that "
        "test is reported in: left alone"
    ] == ["plt (\u201cPlatelets\u201d; mg/dL)"]
    assert p.left_alone["no LOINC code and no curated match, with no readings: left alone"] == [
        "mon%"
    ]
    assert p.left_alone["a code of its own, not LOINC: left alone"] == ["Glucose (code x-1)"]


def test_left_alone(table: loinc.Table) -> None:
    gone = absent_code()
    rows = [
        bio("t1", "Lot Number", None),
        bio("t2", "Smoking", "72166-2"),
        bio("t3", "Mystery", gone),
        bio("t4", "Bad code", "2951-3"),  # wrong check digit: not a LOINC code
    ]
    p = catalog.plan(rows, [obs("t1", "Lot Number")], table)
    assert p.left_alone == {
        "LOINC code not in LOINC's table: left alone": [f"Mystery (LOINC {gone})"],
        "a code of its own, not LOINC: left alone": ["Bad code (code 2951-3)"],
        "no LOINC code and no curated match, with readings: left alone": ["Lot Number"],
        "no category rule for its LOINC class: left uncategorized": ["Smoking (LOINC 72166-2)"],
    }
    assert p.changes == []  # Smoking is history (class type 2): its chart name stays


def test_ranges(table: loinc.Table) -> None:
    units = {"mg/dl": "unit-mg", "g/dl": "unit-g", "u/l": "unit-u"}
    rows = [
        bio("t1", "Calcium, corrected for albumin", None),
        bio("t2", "Sodium", "2951-2"),
        bio("t3", "Albumin", "1751-7"),
        bio("t4", "Glucose", "2345-7"),
        bio("t5", "ALP", "6768-6"),
        bio("t6", "Creatinine", "2160-0", value_type="string"),
        bio("t7", "Potassium", "2823-3"),
        bio("t8", "Calcium", "17861-6"),
        bio("t9", "INR", "6301-6"),
        bio("t10", "ALT", "1742-6"),
        bio("s1", "Fasting Glucose", "2345-7", tenant=False),
    ]
    rows[3]["reference_ranges"] = [{"low": 70, "high": 99, "unit_id": "unit-mg"}]
    rows[7]["reference_range_min"] = 8.6
    readings = [
        # the newest of those in its unit, all agreeing: ticked
        ranged(
            obs("t1", "Corrected Calcium", unit="mg/dL")
            | {"effective_datetime": "2025-01-14T08:00"},
            8.4,
            10.2,
        ),
        ranged(
            obs("t1", "Corrected Calcium", unit="mg/dl") | {"effective_datetime": "2024-06-01"},
            8.4,
            10.2,
        ),
        ranged(obs("t1", "Corrected Calcium", unit="mmol/L"), 2.1, 2.55),  # another unit
        # disagreeing: proposed, not ticked
        ranged(obs("t3", "Albumin") | {"effective_datetime": "2025-02-01"}, 3.5, 5.0),
        ranged(obs("t3", "Albumin") | {"effective_datetime": "2024-02-01"}, 3.4, 5.4),
        ranged(obs("t3", "Albumin") | {"effective_datetime": "2023-02-01"}, None, None, "see note"),
        ranged(obs("t4", "Glucose", unit="mg/dL"), 70, 99),  # has a range already
        ranged(obs("t5", "ALP", unit="U/L"), None, None, "Negative"),
        ranged(obs("t6", "Creatinine", unit="mg/dL"), 0.6, 1.2),  # not a number biomarker
        ranged(obs("t7", "K", unit="mEq/L"), 3.5, 5.1),  # a unit HA does not know
        ranged(obs("t8", "Calcium", unit="mg/dL"), 8.6, 10.3),  # a global min/max
        obs("t2", "Sodium", unit="mmol/L"),  # printed no range
        ranged(obs("t9", "INR", unit=""), 0.8, 1.2),  # printed with no unit: none
        ranged(obs("t10", "ALT", unit=""), 7, 52),  # no unit, but another reading has one
        obs("t10", "ALT", unit="U/L"),
    ]
    p = catalog.plan(rows, readings, table, CONCEPTS, units)
    got = {c.biomarker: c for c in by_kind(p, "range")}
    assert set(got) == {"t1", "t3", "t5", "t7", "t9"}
    t1 = got["t1"]
    assert t1.apply
    assert (t1.low, t1.high, t1.range_text, t1.unit, t1.unit_id, t1.sex) == (
        8.4,
        10.2,
        "",
        "mg/dL",
        "unit-mg",
        "",
    )
    assert t1.after.endswith(": range 8.4-10.2 mg/dL")
    # planned on the biomarker as it is (applied before its code change)
    assert (t1.before, t1.expect_code) == ("Calcium, corrected for albumin: no reference range", "")
    assert t1.why == (
        "printed on its reading of 2025-01-14; 2 of 2 readings in mg/dL printed it "
        "(1 in other units not counted)"
    )
    assert t1.readings == 2
    t3 = got["t3"]
    assert not t3.apply
    assert t3.warnings == ["2 of its readings printed another range"]
    assert (t3.low, t3.high) == (3.5, 5.0)
    assert (got["t5"].range_text, got["t5"].low) == ("Negative", None)
    # a unit Health Assistant does not know: planned, the unit added on apply
    t7 = got["t7"]
    assert (t7.apply, t7.unit, t7.unit_id) == (True, "mEq/L", "")
    assert t7.why.endswith("; adds the unit \u201cmEq/L\u201d to Health Assistant")
    t9 = got["t9"]
    assert (t9.apply, t9.unit, t9.unit_id, t9.low, t9.high) == (True, "", "", 0.8, 1.2)
    assert t9.why.endswith("; with no unit, as none of its readings has one")
    assert p.left_alone["readings print a range with no unit, but others have one: no range"] == [
        "ALT (LOINC 1742-6)"
    ]


def test_relinks(table: loinc.Table) -> None:
    rows = [
        bio("t1", "Albumin", "1751-7"),  # more readings than t4: t4 merges into it
        bio("t2", "Sodium", "2951-2", aliases=("sodium lvl",)),
        bio("t3", "Smoking", "72166-2", value_type="codeable_concept"),
        bio("t4", "alb", "61151-7"),  # merged into t1: not a relink target
        bio("s1", "Glucose", "2345-7", tenant=False),
    ]
    unlinked = [
        obs(None, "Albumin", "1751-7"),  # by code
        obs(None, "ALBUMIN"),  # by name
        obs(None, "Sodium lvl"),  # by alias
        obs(None, "Alb BCG", "61151-7"),  # by code: t4's, merged into t1
        obs(None, "Albumin dye", "77777-0"),  # a code nobody has: by the same test? no
        obs(None, "Glucose", "2345-7"),  # only a system biomarker: not ours to link to
        obs(None, "Smoker", "72166-2"),  # a number for a coded biomarker
        obs(None, "  "),  # no name: cannot be relinked
        obs(None, "Calcium", "17861-6"),  # in the table, nobody has its test
    ]
    p = catalog.plan(rows, [*unlinked, obs("t1", "Albumin"), obs("t1", "Albumin")], table)
    relinks = {c.texts[0]: c for c in by_kind(p, "relink")}
    assert {k: c.target for k, c in relinks.items()} == {
        "Albumin": "t1",
        "Alb BCG": "t1",
        "Sodium lvl": "t2",
    }
    assert relinks["Albumin"].readings == 2  # "Albumin" and "ALBUMIN": one name
    assert relinks["Albumin"].before == "2 readings named \u201cAlbumin\u201d with no biomarker"
    assert p.left_alone["readings with no biomarker, none to link them to"] == [
        "Albumin dye",
        "Calcium",
        "Glucose",
    ]
    assert p.left_alone["readings with no biomarker whose values do not fit one"] == ["Smoker"]


def test_misfits() -> None:
    assert catalog._misfit("quantity", {"value_codeable_concept": {}})
    assert not catalog._misfit("quantity", {"value_codeable_concept": {}, "value_quantity": {}})
    assert not catalog._misfit("quantity", {"value_string": "x"})
    assert catalog._misfit("string", {"value_quantity": {}})
    assert catalog._misfit("string", {"value_string": "x"})
    assert not catalog._misfit("codeable_concept", {"value_codeable_concept": {}})


def test_unread_readings(table: loinc.Table) -> None:
    p = catalog.plan(
        [bio("t1", "Na", "2951-2"), bio("t2", "Sodium (lab)", "2951-2"), {"name": "no id"}],
        None,
        table,
    )
    assert not p.counted
    assert {c.readings for c in p.changes} == {-1}
    (merge,) = by_kind(p, "merge")
    assert merge.apply  # no units known: none differ


def test_rows() -> None:
    row = catalog.Row.of({"id": 1, "slug": "x", "aliases": ["a", "", None], "code": "2951-2"})
    assert (row.id, row.name, row.aliases, row.loinc, row.tenant) == ("1", "x", ("a",), "", False)
    assert row.shown() == "x (code 2951-2)"
    assert catalog.Row.of(bio("t", "Na", "2951-2", system="http://loinc.org")).loinc == "2951-2"
    assert catalog.fingerprint([row]) == catalog.fingerprint([])  # system rows do not count
    assert catalog._unit({"value_quantity": {"code": "mg/dL"}}) == "mg/dL"
    assert catalog._unit({"value_quantity": {"unit": "zorks"}}) == "zorks"
    assert catalog._unit({}) == ""
    assert ranges.ucum_of("") == ""
    assert ranges.ucum_of("zorks") == "zorks"
    assert ranges.ucum_of("mEq/L") == "meq/L"
    assert ranges.ucum_of("K/uL") == "10*3/uL"
    assert ranges.ucum_of("thousand/ul") == "10*3/uL"  # as a printed report is read
    assert catalog._reading_loinc({"code": {"coding": ["junk", {"system": "x", "code": "1"}]}}) == (
        ""
    )


def test_like_escaped() -> None:
    assert catalog.like_escaped(r"50% of a_b\c") == r"50\% of a\_b\\c"


# ---- the plan file ------------------------------------------------------------------------


def test_plan_file_round_trip(table: loinc.Table) -> None:
    rows = [bio("t1", 'Na "quoted"', "2951-2"), bio("t2", "x", None)]
    p = catalog.plan(rows, [obs("t1", "Na")], table, CONCEPTS)
    text = catalog.dumps(p, "http://health.example.test")
    assert text.startswith("# Biomarker catalog plan")
    data = tomllib.loads(text)
    assert data["ha_url"] == "http://health.example.test"
    assert data["readings_counted"] is True
    assert data["left_alone"] == {
        "no LOINC code and no curated match, with no readings: left alone": ["x"]
    }
    changes, meta = catalog.loads(data)
    assert changes == p.changes
    assert meta["fingerprint"] == p.fingerprint
    assert "change" not in meta
    assert meta["planner"] == catalog.PLANNER
    version = {"planner": catalog.PLANNER}
    for bad in ({"change": [{"kind": "explode"}]}, {"change": ["x"]}):
        with pytest.raises(ValueError, match="change #1: not a change"):
            catalog.loads(version | bad)
    assert catalog.loads(version) == ([], version)
    # a plan by an older planner (or none recorded) is refused: its rules have changed
    for old in ({}, {"planner": catalog.PLANNER - 1}):
        with pytest.raises(ValueError, match="older version of the planner"):
            catalog.loads(old | {"change": data["change"]})


# ---- applying -----------------------------------------------------------------------------


@pytest.fixture
def fake() -> FakeHA:
    return FakeHA()


@pytest.fixture
def ha(fake: FakeHA, settings: Settings) -> HealthAssistant:
    return health.sign_in(settings, EMAIL, PASSWORD, fake.transport())


def _setup(fake: FakeHA) -> None:
    fake.biomarkers = [
        bio("t1", "alb", "61151-7", aliases=("ALB",)),
        bio("t2", "Albumin (lab)", "1751-7"),
        bio("t3", "Creat urine", "2161-8"),
        bio("t4", "Calcium, corrected for albumin", None),
        bio("s1", "Fasting Glucose", "2345-7", tenant=False, category="blood-laboratory"),
    ]
    fake.observations = [
        obs("t1", "alb"),
        obs("t1", "alb_%"),  # remap's wildcards, escaped
        *[obs("t2", "Albumin")] * 3,
        obs(None, "Albumin", "1751-7"),
        obs(None, "albx_%"),  # not "alb_%": not relinked by it
        obs("t4", "Corrected Calcium", unit="mg/dL"),
    ]
    fake.observations = [dict(o) for o in fake.observations]


def _plan(fake: FakeHA, ha: HealthAssistant, table: loinc.Table) -> list[catalog.Change]:
    p = catalog.plan(
        catalog.read_catalog(ha),
        catalog.read_observations(ha),
        table,
        catalog.read_concepts(ha),
        catalog.read_units(ha),
    )
    return [c for c in p.changes if c.apply]


def test_apply(fake: FakeHA, ha: HealthAssistant, table: loinc.Table) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    results = catalog.apply(ha, changes)
    outcomes = {(r.change.kind, r.change.biomarker): r.outcome for r in results}
    assert outcomes == {
        ("code", "t4"): "done",
        ("merge", "t1"): "done",
        ("relink", "t2"): "done",
        ("rename", "t2"): "done",
        ("rename", "t3"): "done",
        ("categorize", "t2"): "done",
        ("categorize", "t3"): "done",
        ("categorize", "t4"): "done",
    }
    assert [r.change.kind for r in results][:2] == ["code", "merge"]  # codes, merges first
    rows = {b["id"]: b for b in fake.biomarkers}
    assert "t1" not in rows  # merged away
    assert rows["t2"]["name"] == "Albumin"
    assert rows["t2"]["aliases"][:3] == ["alb", "alb_%", "Albumin (lab)"]
    assert rows["t2"]["class_concept_slug"] == "blood-laboratory"
    # urine-laboratory is not a biomarker class: set by concept id, which works
    assert rows["t3"]["class_concept_slug"] == "urine-laboratory"
    assert (rows["t4"]["code"], rows["t4"]["coding_system"]) == ("46099-8", "loinc")
    linked = [o["biomarker_id"] for o in fake.observations]
    assert linked == ["t2"] * 6 + [None, "t4"]
    assert catalog.check_unlinked(ha, results) == 0
    # Run again: every change is already done
    again = catalog.apply(ha, changes)
    assert {r.outcome for r in again} == {"already"}


def test_apply_after_a_partial_failure(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    fake.fail_writes = {"remap": 503}
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    merge = results["merge", "t1"]
    assert (merge.outcome, merge.detail) == ("failed", "Health Assistant remap: HTTP 503")
    assert "t1" not in {b["id"] for b in fake.biomarkers}  # deleted before the remap
    assert catalog.check_unlinked(ha, list(results.values())) == 3
    fake.fail_writes = {}
    again = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert (again["merge", "t1"].outcome, again["merge", "t1"].detail) == (
        "done",
        "2 readings relinked",
    )
    assert again["rename", "t2"].outcome == "already"
    assert catalog.check_unlinked(ha, list(again.values())) == 0


def test_apply_refuses_stale_changes(fake: FakeHA, ha: HealthAssistant, table: loinc.Table) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    rows = {b["id"]: b for b in fake.biomarkers}
    rows["t2"]["name"] = "Albumin, renamed meanwhile"
    rows["t3"].update(class_concept_id="concept-pathology", class_concept_name="Pathology")
    rows["t4"]["code"] = "1-8"
    rows["t4"]["coding_system"] = "loinc"
    fake.biomarkers.remove(rows["t1"])
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert {k: r.outcome for k, r in results.items()} == {
        ("code", "t4"): "stale",
        ("merge", "t1"): "already",  # gone, and its readings? none left unlinked by name
        ("relink", "t2"): "done",
        ("rename", "t2"): "stale",
        ("rename", "t3"): "done",
        ("categorize", "t2"): "done",
        ("categorize", "t3"): "stale",
        ("categorize", "t4"): "stale",
    }
    assert results["rename", "t2"].detail == (
        "it is now Albumin, renamed meanwhile (LOINC 1751-7): plan again"
    )
    assert results["categorize", "t3"].detail == "it is now in Pathology"


def test_apply_when_biomarkers_are_gone(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    fake.biomarkers = [b for b in fake.biomarkers if b["id"] not in ("t2", "t3", "t4")]
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert {r.outcome for r in results.values()} == {"stale"}
    assert results["code", "t4"].detail == "the biomarker is gone: plan again"
    assert results["merge", "t1"].detail == "the target biomarker is gone: plan again"
    assert results["relink", "t2"].detail == "the biomarker is gone: plan again"
    assert results["categorize", "t3"].detail == "the biomarker is gone or recoded: plan again"


def test_apply_failures(fake: FakeHA, ha: HealthAssistant, table: loinc.Table) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    fake.fail_writes = {"patch": 500, "delete:t1": 404}  # gone already: as deleted
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert results["rename", "t3"].outcome == "failed"
    assert results["merge", "t1"].outcome == "failed"  # its aliases: PATCH first
    fake.fail_writes = {"delete:t1": 404}
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert results["merge", "t1"].outcome == "mismatch"  # still listed: its readings stay
    assert results["merge", "t1"].detail == "0 of 2 readings relinked: run apply again"
    fake.fail_writes = {"delete": 500}
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    assert results["merge", "t1"].detail == "Health Assistant biomarker delete: HTTP 500"


def test_apply_when_the_connection_drops(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup(fake)
    changes = _plan(fake, ha, table)
    request = ha.http.request

    def drop(method: str, url: str, **kw: Any) -> httpx.Response:
        if method == "PATCH":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return request(method, url, **kw)

    monkeypatch.setattr(ha.http, "request", drop)
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, changes)}
    dropped = results["rename", "t3"]
    assert dropped.outcome == "failed"
    assert dropped.detail == "Health Assistant biomarker update: RemoteProtocolError"


def test_categorize_by_slug_without_concepts(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    fake.biomarkers = [bio("t1", "Creatinine, urine", "2161-8"), bio("t2", "Sodium", "2951-2")]
    p = catalog.plan(catalog.read_catalog(ha), [], table)  # no concept ids
    results = {r.change.biomarker: r for r in catalog.apply(ha, p.changes)}
    # Health Assistant resolves a slug only among biomarker classes
    assert results["t1"].outcome == "failed"
    assert results["t2"].outcome == "done"


def test_check_unlinked_without_merges(ha: HealthAssistant) -> None:
    assert catalog.check_unlinked(ha, []) == 0


def test_reading_the_catalog(fake: FakeHA, ha: HealthAssistant) -> None:
    fake.observations = [obs("t1", "x")] * (catalog.PAGE + 1)
    assert len(catalog.read_observations(ha)) == catalog.PAGE + 1
    assert catalog.read_concepts(ha) == {
        "blood-laboratory": "concept-blood-laboratory",
        "vital-signs": "concept-vital-signs",
        "urine-laboratory": "concept-urine-laboratory",
        "laboratory-tests": "concept-laboratory-tests",
    }
    fake.fail_lists = {"biomarkers": 500}
    with pytest.raises(catalog.SyncError, match="biomarkers: HTTP 500"):
        catalog.read_catalog(ha)


def test_odd_answers(ha: HealthAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    class Answer:
        status_code = 200
        content = b"x"

        def __init__(self, data: Any) -> None:
            self.data = data

        def json(self) -> Any:
            return self.data

    for data in ({"items": None}, "junk"):
        monkeypatch.setattr(ha.http, "get", lambda *a, data=data, **k: Answer(data))
        assert catalog.read_catalog(ha) == []
        assert catalog.read_concepts(ha) == {}
        assert catalog.read_observations(ha) == []
    empty = Answer(None)
    empty.content = b""
    assert catalog._ok(empty, "x") == {}


def test_readings_with_no_unit(table: loinc.Table) -> None:
    rows = [bio("t1", "Na", "2951-2"), bio("t2", "Na (lab)", "2951-2")]
    readings = [obs("t1", "Na", value_string="see note"), obs("t2", "Na", unit="mmol/L")]
    (merge,) = by_kind(catalog.plan(rows, readings, table), "merge")
    assert merge.apply


def test_apply_puts_back_a_dropped_alias(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    _setup(fake)
    changes = [c for c in _plan(fake, ha, table) if c.kind == "rename"]
    catalog.apply(ha, changes)
    rows = {b["id"]: b for b in fake.biomarkers}
    rows["t3"]["aliases"] = rows["t3"]["aliases"][1:]
    results = {r.change.biomarker: r.outcome for r in catalog.apply(ha, changes)}
    assert results == {"t2": "already", "t3": "done"}


def test_apply_refuses_a_changed_duplicate(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    _setup(fake)
    changes = [c for c in _plan(fake, ha, table) if c.kind == "merge"]
    fake.biomarkers[0]["name"] = "alb, renamed meanwhile"
    (result,) = catalog.apply(ha, changes)
    assert (result.outcome, result.detail) == (
        "stale",
        "it is now alb, renamed meanwhile (LOINC 61151-7): plan again",
    )


def test_apply_ranges(fake: FakeHA, ha: HealthAssistant, table: loinc.Table) -> None:
    fake.biomarkers = [
        bio("t1", "Calcium, corrected for albumin", None),
        bio("t2", "Albumin", "1751-7"),
    ]
    fake.observations = [
        ranged(obs("t1", "Corrected Calcium", unit="mg/dL"), 8.4, 10.2),
        ranged(obs("t2", "Albumin"), None, None, "see note"),
    ]
    changes = [c for c in _plan(fake, ha, table) if c.kind in ("code", "range")]
    p = catalog.Plan(changes)
    changes, _ = catalog.loads(tomllib.loads(catalog.dumps(p, "x")))  # floats survive
    assert {c.biomarker: (c.low, c.high, c.range_text) for c in changes if c.kind == "range"} == {
        "t1": (8.4, 10.2, ""),
        "t2": (None, None, "see note"),
    }
    results = {(r.change.kind, r.change.biomarker): r.outcome for r in catalog.apply(ha, changes)}
    assert results == {("code", "t1"): "done", ("range", "t1"): "done", ("range", "t2"): "done"}
    rows = {b["id"]: b for b in fake.biomarkers}
    assert rows["t1"]["reference_ranges"] == [
        {
            "id": "range-t1-0",
            "low": 8.4,
            "high": 10.2,
            "text": None,
            "unit_id": "unit-0",
            "sex": None,
        }
    ]
    assert rows["t2"]["reference_ranges"][0]["text"] == "see note"
    again = {
        r.change.biomarker: r.outcome
        for r in catalog.apply(ha, changes)
        if r.change.kind == "range"
    }
    assert again == {"t1": "already", "t2": "already"}
    # One with another range by now: stale
    rows["t2"]["reference_ranges"] = []
    rows["t2"]["reference_range_max"] = 5
    (late,) = [r for r in catalog.apply(ha, changes) if r.change.biomarker == "t2"]
    assert (late.outcome, late.detail) == ("stale", "it has a range now: plan again")
    rows["t2"]["name"] = "renamed"
    (late,) = [r for r in catalog.apply(ha, changes) if r.change.biomarker == "t2"]
    assert late.outcome == "stale"


def test_apply_adds_the_unit_a_range_needs(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    fake.units = [u for u in fake.units if u["symbol"] not in ("mEq/L", "U/L")]
    fake.biomarkers = [
        bio("t1", "K", "2823-3"),
        bio("t2", "Sodium", "2951-2"),
        bio("t3", "ALP", "6768-6"),
    ]
    fake.observations = [
        ranged(obs("t1", "K", unit="mEq/L"), 3.5, 5.1),
        ranged(obs("t2", "Sodium", unit="MEQ/L"), 135, 145),  # the same unit, by then
        ranged(obs("t3", "ALP", unit="U/L"), 40, 129),
    ]
    fake.biomarkers.append(bio("t4", "INR", "6301-6"))
    fake.observations.append(ranged(obs("t4", "INR", unit=""), 0.8, 1.2))
    changes = [c for c in _plan(fake, ha, table) if c.kind == "range"]
    assert {c.unit_id for c in changes} == {""}
    fake.fail_writes = {"units": 400}  # as 0.17.1: its seed-provenance write fails
    results = {r.change.biomarker: (r.outcome, r.detail) for r in catalog.apply(ha, changes)}
    assert results["t1"] == ("failed", "Health Assistant unit \u201cmEq/L\u201d: HTTP 400")
    fake.fail_writes = {}
    assert results["t4"] == ("done", "")  # no unit: none to add
    results = {r.change.biomarker: r.outcome for r in catalog.apply(ha, changes)}
    assert results == {"t1": "done", "t2": "done", "t3": "done", "t4": "already"}
    made = {u["symbol"]: u for u in fake.units if u["symbol"] in ("mEq/L", "U/L")}
    assert made["mEq/L"] | {"id": ""} == {
        "id": "",
        "symbol": "mEq/L",
        "name": "Milliequivalents per liter",
        "quantity_type": "OTHER",
    }
    assert made["U/L"]["name"] == "Units per liter"
    assert len([u for u in fake.units if u["symbol"].lower() == "meq/l"]) == 1
    rows = {b["id"]: b for b in fake.biomarkers}
    assert rows["t2"]["reference_ranges"][0]["unit_id"] == made["mEq/L"]["id"]
    assert rows["t4"]["reference_ranges"][0]["unit_id"] is None


def test_new_units() -> None:
    def new(unit: str) -> dict[str, str] | None:
        return ranges.new_unit(ranges.Printed(1, 2, unit=unit))

    assert new("") is None
    assert new("NG/mL") == {
        "symbol": "ng/mL",
        "name": "Nanograms per milliliter",
        "quantity_type": "MASS_CONCENTRATION",
    }
    kinds = {
        u: (new(u) or {})["quantity_type"]
        for u in ("%", "nmol/L", "K/uL", "10^3/mm^3", "mmHg", "Deg F", "fL", "pg", "seconds")
    }
    assert kinds == {
        "%": "PERCENTAGE",
        "nmol/L": "MOLAR_CONCENTRATION",
        "K/uL": "NUMBER_CONCENTRATION",
        "10^3/mm^3": "NUMBER_CONCENTRATION",
        "mmHg": "PRESSURE",
        "Deg F": "TEMPERATURE",
        "fL": "VOLUME",
        "pg": "MASS",
        "seconds": "TIME",
    }
    assert new("mg/g") == {
        "symbol": "mg/g",
        "name": "Milligrams per gram",
        "quantity_type": "RATIO",
    }
    assert new("zorks") == {"symbol": "zorks", "name": "zorks", "quantity_type": "OTHER"}


def test_reading_units(fake: FakeHA, ha: HealthAssistant) -> None:
    assert catalog.read_units(ha)["mg/dl"] == "unit-0"


def test_coding_by_name_when_readings_are_not_counted(table: loinc.Table) -> None:
    p = catalog.plan([bio("t1", "Calcium, corrected for albumin", None)], None, table)
    (code,) = by_kind(p, "code")
    assert not code.apply
    assert code.warnings == ["its readings could not be read: their units are not checked"]


def test_a_system_admin_merges_into_the_systems_own(table: loinc.Table) -> None:
    rows = [
        bio("t2", "HGB", None),
        bio("t3", "Hgb (Main Office)", "718-7"),
        bio("s1", "Hemoglobin", "718-7", tenant=False, category="blood-laboratory"),
    ]
    readings = [obs("t2", "HGB", unit="g/dL"), obs("t3", "Hgb", unit="g/dL")]
    p = catalog.plan(rows, readings, table, CONCEPTS, system_admin=True)
    assert by_kind(p, "code") == []  # merged away: no code needed
    merges = {c.biomarker: c for c in by_kind(p, "merge")}
    assert set(merges) == {"t2", "t3"}
    assert {c.target for c in merges.values()} == {"s1"}
    assert merges["t2"].apply
    assert merges["t2"].expect_code == ""  # as it is
    assert merges["t2"].why.startswith("its name \u201cHGB\u201d is the importer's test")
    assert by_kind(p, "rename") == by_kind(p, "categorize") == []
    assert not any("kept apart" in k for k in p.left_alone)


def test_applying_a_merge_into_the_systems_own(
    fake: FakeHA, ha: HealthAssistant, table: loinc.Table
) -> None:
    fake.role = "SYSTEM_ADMIN"
    fake.biomarkers = [
        bio("t2", "HGB", None),
        bio("s1", "Hemoglobin", "718-7", tenant=False, category="blood-laboratory"),
    ]
    fake.observations = [obs("t2", "HGB", unit="g/dL"), obs("t2", "HGB", unit="g/dL")]
    assert catalog.is_system_admin(ha)
    p = catalog.plan(
        catalog.read_catalog(ha),
        catalog.read_observations(ha),
        table,
        CONCEPTS,
        system_admin=catalog.is_system_admin(ha),
    )
    results = {(r.change.kind, r.change.biomarker): r for r in catalog.apply(ha, p.changes)}
    assert {k: r.outcome for k, r in results.items()} == {("merge", "t2"): "done"}
    assert [b["id"] for b in fake.biomarkers] == ["s1"]
    assert {o["biomarker_id"] for o in fake.observations} == {"s1"}
    assert "HGB" in fake.biomarkers[0]["aliases"]
    # Signed in as a Manager the relink is refused before anything is deleted
    fake.role = "MANAGER"
    fake.biomarkers.append(bio("t9", "HGB again", "718-7"))
    fake.observations.append(obs("t9", "HGB again", unit="g/dL"))
    merge = catalog.Change(
        id="merge:t9",
        before="",
        after="",
        why="",
        kind="merge",
        apply=True,
        biomarker="t9",
        target="s1",
        readings=1,
        expect_name="HGB again",
        expect_code="718-7",
        texts=["HGB again"],
    )
    (result,) = catalog.apply(ha, [merge])
    assert result.outcome == "failed"
    assert "t9" in [b["id"] for b in fake.biomarkers]
    assert fake.observations[-1]["biomarker_id"] == "t9"


def test_a_merge_takes_the_doubts_of_a_code_by_alias(table: loinc.Table) -> None:
    rows = [bio("t1", "Blood thing", None, aliases=("hct",)), bio("t2", "Hematocrit", "4544-3")]
    readings = [obs("t2", "Hct", unit="%"), obs("t2", "Hct", unit="%")]
    p = catalog.plan(rows, readings, table, CONCEPTS)
    assert by_kind(p, "code") == []
    (merge,) = by_kind(p, "merge")
    assert (merge.biomarker, merge.target, merge.apply) == ("t1", "t2", False)
    assert merge.warnings[0] == "matched by one of its aliases only"


def test_writes_go_on_a_connection_of_their_own(
    fake: FakeHA, ha: HealthAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Health Assistant 0.17.1 drops the connection after a write it fails on."""
    fake.biomarkers = [bio("t1", "Na", "2951-2")]
    catalog.patch(ha, "t1", {"aliases": ["x"]})
    (sent,) = [r for r in fake.requests if r.method == "PATCH"]
    assert sent.headers["connection"] == "close"

    def dropped(*_: object, **__: object) -> None:
        raise httpx.RemoteProtocolError("Server disconnected")

    monkeypatch.setattr(ha.http, "request", dropped)
    with pytest.raises(SyncError, match="biomarker update: RemoteProtocolError"):
        catalog.patch(ha, "t1", {"aliases": ["y"]})
