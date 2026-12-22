"""biomarkers: names, categories and same-test keys from LOINC terms (made-up rows)."""

from __future__ import annotations

import pytest

from ha_importer import biomarkers as rules
from ha_importer import loinc
from ha_importer.loinc import Term


@pytest.fixture
def table() -> loinc.Table:
    return loinc.require("")


def term(code: str = "1-8", **parts: object) -> Term:
    base = {"component": "Widget", "property": "MCnc", "time": "Pt", "system": "Ser/Plas"}
    return Term(code, "made up", "ACTIVE", **{**base, "scale": "Qn", **parts})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("code", "slug"),
    [
        ("2951-2", "blood-laboratory"),  # Ser/Plas, a lab test
        ("2947-0", "blood-laboratory"),  # Bld
        ("2161-8", "urine-laboratory"),
        ("2162-6", "urine-laboratory"),  # 24-hour urine
        ("5803-2", "urine-laboratory"),  # UA class
        ("2880-3", "laboratory-tests"),  # CSF
        ("8302-2", "vital-signs"),  # BDYHGT.ATOM
        ("39156-5", "vital-signs"),
        ("8867-4", "vital-signs"),
        ("9279-1", "vital-signs"),
        ("8310-5", "vital-signs"),
        ("85354-9", "vital-signs"),  # PANEL.VITALS
        ("8480-6", "vital-signs"),
        ("2708-6", "vital-signs"),  # arterial blood chemistry, but the importer's SpO2
        ("59408-5", "vital-signs"),  # PULM, pulse oximetry
    ],
)
def test_category(table: loinc.Table, code: str, slug: str) -> None:
    found = rules.category(table.get(code))
    assert found is not None
    assert found[0] == slug
    assert found[1]  # always says why


def test_no_category() -> None:
    assert rules.category(term(classtype=2, klass="H&P.HX")) is None
    assert rules.category(term(classtype=2, klass="PULM", component="Tidal volume")) is None


@pytest.mark.parametrize(
    ("code", "name"),
    [
        ("2951-2", "Sodium"),  # the importer's own name
        ("46099-8", "Calcium, corrected for albumin"),
        ("2947-0", "Sodium"),  # Bld: component words, blood not named
        ("2161-8", "Creatinine, urine"),  # the importer's
        ("2162-6", "Creatinine (24-hour urine)"),
        ("2880-3", "Protein (CSF)"),
        ("8480-6", "Systolic blood pressure"),
    ],
)
def test_good_name(table: loinc.Table, code: str, name: str) -> None:
    assert rules.good_name(table.get(code)) == name


def test_names_from_parts() -> None:
    assert rules.good_name(term(consumer="Widget level")) == "Widget level"
    assert rules.good_name(term(component="")) == "made up"
    assert rules.component_words("Calcium^^corrected for albumin") == (
        "Calcium, corrected for albumin"
    )
    assert rules.component_words("Cholesterol.in LDL") == "Cholesterol in LDL"
    assert rules.component_words("Bilirubin.direct") == "Bilirubin, direct"
    assert rules.component_words("Parathyrin.intact") == "Parathyrin, intact"
    assert rules.component_words("Thing^post dose") == "Thing post dose"
    # the component alone names nothing: its property says what is measured
    esr = term(component="Erythrocyte", property="Sedimentation Rate", system="Bld")
    assert rules.good_name(esr) == "Erythrocyte sedimentation rate"
    color = term(component="Observation", property="Color", system="Urine")
    assert rules.good_name(color) == "Color (urine)"


def test_renamable() -> None:
    """LOINC's name replaces a chart's only for a laboratory test that is no ratio,
    or a curated test."""
    assert rules.renamable(term(classtype=1))
    assert not rules.renamable(term(classtype=2))  # a vital sign, history: "Pulse"
    assert not rules.renamable(term(classtype=4))  # a questionnaire item
    assert not rules.renamable(term(component="Cholesterol.in HDL/Cholesterol.total", classtype=1))
    assert rules.renamable(term("2951-2", classtype=0))  # curated: Sodium


def test_qualifier_and_short_forms(table: loinc.Table) -> None:
    assert rules.qualifier(table.get("2161-8")) == "urine"
    assert rules.qualifier(term(system="Bld")) == "blood"
    assert rules.qualifier(term(method="BCG")) == "BCG"
    assert rules.qualifier(term()) == ""
    assert rules.short_forms(table.get("2951-2")) == ["na", "sodium, serum", "Sodium"]
    assert rules.short_forms(term(display="ALP [Catalytic activity/Vol]")) == ["ALP"]
    assert rules.short_forms(term(display="x" * 41)) == []
    assert rules.is_curated("2951-2")
    assert not rules.is_curated("2947-0")


def test_same_test(table: loinc.Table) -> None:
    def key(code: str) -> rules.Key:
        return rules.same_test_key(table.get(code), "quantity")

    assert key("1751-7") == key("61151-7")  # the method is ignored
    assert key("6768-6") == key("77141-0")
    assert key("2028-9") == key("1963-8")  # bicarbonate is total CO2 on a panel
    assert key("2951-2") != key("2947-0")  # serum is not whole blood
    assert key("2161-8") != key("2162-6")  # a random urine is not a 24-hour one
    assert key("2951-2") != rules.same_test_key(table.get("2951-2"), "string")
    assert rules.same_test_key(term(component=""), "quantity").parts == ("code", "1-8")
    assert rules.system_group("Ser/Plas/Bld") == rules.system_group("Ser") == "Ser/Plas"


def test_merged_aliases_never_drop_one() -> None:
    assert rules.merged_aliases(
        ["Na", "na"], ["NA ", "sodium,  serum", "", "Sodium"], "Sodium"
    ) == [
        "Na",
        "na",
        "sodium, serum",
    ]
    assert rules.merged_aliases(["Sodium"], ["x"], "Sodium") == ["Sodium", "x"]
    assert rules.fold("  Sodium   Serum ") == "sodium serum"


@pytest.mark.parametrize(
    ("display", "short"),
    [
        ("TSH [Units/volume]", "TSH"),
        ("TSH Qn", "TSH Qn"),
        ("ALT [Enzymatic activity/volume]\n", "ALT"),
        ("A [b [c]", "A"),  # the bracket holds everything after the last "]"
        ("A [b] c]", "A [b] c]"),  # the brackets do not close at the end: kept
        ("A [b", "A [b"),
        ("[Units]", ""),
        (" " * 20_000 + "x", "x"),  # no backtracking on a long run of spaces
    ],
)
def test_a_display_name_loses_its_bracketed_property(display: str, short: str) -> None:
    assert rules._without_bracket(display) == short
