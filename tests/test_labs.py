"""labs: results lines, OCR consensus across passes, and corrections.

The OCR passes here are written by hand, with the kinds of misreads OCR makes
(a digit read differently at one resolution, a test name garbled, a line missed).
"""

from __future__ import annotations

import re

import pytest

from ha_importer import labs
from ha_importer.codes import LOINC
from ha_importer.model import Item


def _consensus(*texts: str, ocr: bool) -> dict[str, labs.Result]:
    results = labs.consensus([labs.parse(t) for t in texts], ocr=ocr)
    return {r.key: r for r in results}


def _issues(result: labs.Result) -> list[tuple[str, str]]:
    return [(i.level, i.message) for i in result.issues]


@pytest.mark.parametrize(
    ("raw", "number"),
    [
        ("138", "138"),
        ("5,.120", "5.120"),
        ("5.,120", "5.120"),
        ("1,234", "1234"),
        ("5,0", "5.0"),
        ("1,234,5", "1234.5"),
    ],
)
def test_number_text(raw: str, number: str) -> None:
    assert labs.number_text(raw) == number


@pytest.mark.parametrize(
    ("text", "bounds"),
    [
        ("3.5-5.0", ("3.5", "5.0")),
        ("3.5 - 5.0 mEq/L", ("3.5", "5.0")),
        ("<200", ("", "200")),
        ("< = 200", ("", "200")),
        (">59", ("59", "")),
        ("see note", ("", "")),
        ("> = 7", ("7", "")),
        ("3--5", ("3", "-5")),
        ("-3 - -5.5", ("-3", "-5.5")),
        ("1-1.5x", ("1", "1")),  # the high end stops where a word boundary is
        ("<=7.25b", ("", "7")),
        ("15x-3", ("", "")),
    ],
)
def test_range(text: str, bounds: tuple[str, str]) -> None:
    assert labs._range(text) == bounds


def test_parse_a_report_with_panels() -> None:
    report = labs.parse(
        "\n".join(
            [
                "Patient: Jane Q Sample [123456]",
                "Orphan              5 mg/dL",  # before any panel: not a result
                "Date Collected: 01/14/2025 8:25 AM",
                "Collection Date: 01/01/2020",  # only the first date counts
                "Tests: (1) Basic Metabolic Panel (80048)",
                "  Sodium              138 mEq/L          136-145",
                "  Potassium       [L] 3.3 mEq/L          3.5-5.0",
                "  HDL                 >=59 mg/dL",
                "  Glucose        *H   112 mg/dL          70-99",
                "Tests: (2) Lipids.",
                "  Cholesterol    {H}  210 mg/dL          <200",
                "Patient Note: Fasting specimen.",
                "Patient Note: Drawn at 8 AM.",
                "  Performed at Example Reference Lab (A)",
                "Some free text with no value",
            ]
        )
    )
    assert report.panels == {1: "Basic Metabolic Panel", 2: "Lipids"}
    assert report.collected == ("01/14/2025", "8:25 AM")
    assert report.notes == ["Fasting specimen.", "Drawn at 8 AM."]
    assert report.performer == "Example Reference Lab"
    got = [
        (r.panel, r.name, r.flag, r.comparator, r.value, r.unit, r.low, r.high)
        for r in report.readings
    ]
    assert got == [
        (1, "Sodium", "", "", "138", "mEq/L", "136", "145"),
        (1, "Potassium", "L", "", "3.3", "mEq/L", "3.5", "5.0"),
        (1, "HDL", "", ">=", "59", "mg/dL", "", ""),
        (1, "Glucose", "H", "", "112", "mg/dL", "70", "99"),
        (2, "Cholesterol", "H", "", "210", "mg/dL", "", "200"),
    ]
    assert report.readings[0].line == "Sodium              138 mEq/L          136-145"
    assert report.readings[0].range_text == "136-145"


def test_parse_numbers_panels_in_order_not_by_the_printed_digit() -> None:
    report = labs.parse(
        "\n".join(
            [
                "Tests: (3) Lipid Panel (80061)",
                "  Triglycerides       120 mg/dL          <150",
                "Tests: (8) CBC (85027)",  # "(4)", misread
                "  WBC                 6.1 K/uL           4.0-10.5",
            ]
        )
    )
    assert report.panels == {1: "Lipid Panel", 2: "CBC"}
    assert [r.panel for r in report.readings] == [1, 2]


def test_parse_without_panels_puts_every_line_in_one() -> None:
    report = labs.parse("Collected 01/14/2025\nSodium   138 mEq/L\n")
    assert report.panels == {1: "Results"}
    assert report.collected == ("01/14/2025", "")
    assert [r.panel for r in report.readings] == [1]


@pytest.mark.parametrize(
    ("line", "parts"),
    [
        ("Calcium  Corrected  9.4", ("Calcium  Corrected", "", "", "9.4", "", "")),
        ("Sodium  x  138", ("Sodium  x", "", "", "138", "", "")),
        ("Foo  5 a b  6", ("Foo  5 a b", "", "", "6", "", "")),
        ("Foo  5  mg/dL 1-2", ("Foo", "", "", "5", "", "mg/dL 1-2")),  # no unit: one range
        ("Na+  12  see  note  ", ("Na+", "", "", "12", "see", "note")),
        ("Glucose  |H| 250 mg/dL", ("Glucose", "H", "", "250", "mg/dL", "")),
        ("X  ((LH)) -5,,3.2", ("X", "LH", "", "-53.2", "", "")),
        ("Sodium\t\t< 138", ("Sodium", "", "<", "138", "", "")),
        ("Sodium  138 mEq/L 136-145", None),  # one space before the range
        ("Sodium  138mg", None),
        ("Sodium 138", None),
        ("Sodium  x", None),
        ("Sodium;  138", None),
    ],
)
def test_where_the_name_ends(line: str, parts: tuple[str, ...] | None) -> None:
    """The name runs to the first gap after which the rest reads as a result."""
    got = [
        (r.name, r.flag, r.comparator, r.value, r.unit, r.range_text)
        for r in labs.parse(line).readings
    ]
    assert got == ([parts] if parts else [])


@pytest.mark.parametrize(
    ("line", "name"),
    [
        ("Tests: (1) Foo (a) (b)", "Foo (a)"),
        ("Tests: (1) (X)", "(X)"),
        ("Tests: (1) Foo (a)b)", "Foo (a)b)"),
        ("Test: (3) CBC ()", "CBC"),
        ("TESTS:(2)Lipids (x) .", "Lipids (x)"),
        ("Tests: (1)   ", ""),
        ("Tests: (1)\t", "\t"),
        ("Tests: (1)", None),
    ],
)
def test_panel_names(line: str, name: str | None) -> None:
    panels = labs.parse(f"{line}\nSodium  1").panels
    assert panels == ({1: name} if name is not None else {1: "Results"})


@pytest.mark.parametrize(
    ("line", "notes", "performer"),
    [
        ("Patient Note:   x  ", ["x"], ""),
        ("Patient Note:   ", [], ""),
        ("Performed at Lab Two  ", [], "Lab Two"),
        ("Performed at Lab \t (1)", [], "Lab"),
        ("Performed at Lab (A) ", [], ""),
    ],
)
def test_notes_and_performer(line: str, notes: list[str], performer: str) -> None:
    report = labs.parse(line)
    assert report.notes == notes
    assert report.performer == performer


def test_a_name_with_a_colon_is_not_a_result(monkeypatch: pytest.MonkeyPatch) -> None:
    """ROW_NAME leaves ':' out already; _reading refuses one too ("ID: EXAMPLE  000123"),
    should ROW_NAME ever let one through."""
    monkeypatch.setattr(labs, "ROW_NAME", re.compile(r"[A-Za-z][A-Za-z0-9 :]*"))
    report = labs.parse("ID: EXAMPLE  000123\nSodium   138 mEq/L")
    assert [r.name for r in report.readings] == ["Sodium"]


TEXT_LAYER = "\n".join(
    [
        "Collected: 01/14/2025 13:06",
        "Sodium              138 mEq/L          136-145",
        "Chloride        [H] 101 mEq/L          98-107",
        "Glucose             250 mg/dL          70-99",
        "Creatinine          0.9 mo/dL          0.6-1.2",
        "Albumin             4.1 mg/dL          3.5-5.0",
        "Widgetase           12 zorks           1-20",
        "Magnesium           42 mg/dL           1.6-2.6",
        "HDL                 >59 mg/dL",
        "TSH             [A] 9.1 uIU/mL         0.4-4.0",
        "Free T4             1.2 ng/dL          >0.8",
        "Vitamin D 25-OH  [L] 18 ng/mL          >30",
        "Triglycerides       90 mg/dL           <150",
        "Corrected Calcium   9.4 mg/dL",
        "Ferritin            80 ng/mL           see note",
        "A/G Ratio           1.5",
        "Sodium              139 mEq/L          136-145",
    ]
)


def test_text_layer_results_and_their_checks() -> None:
    r = _consensus(TEXT_LAYER, ocr=False)
    assert list(r) == [
        "sodium#1",
        "chloride#1",
        "glucose#1",
        "creatinine#1",
        "albumin#1",
        "widgetase#1",
        "magnesium#1",
        "hdl#1",
        "tsh#1",
        "free-t4#1",
        "vitamin-d-25oh#1",
        "triglycerides#1",
        "corrected-calcium#1",
        "ferritin#1",
        "ag-ratio#1",
        "sodium#2",
    ]
    clean = ["sodium#1", "hdl#1", "tsh#1", "free-t4#1", "vitamin-d-25oh#1", "triglycerides#1"]
    for key in [*clean, "corrected-calcium#1", "ferritin#1", "ag-ratio#1", "sodium#2"]:
        assert r[key].issues == [], key
    assert r["sodium#1"].display == "Sodium"
    assert r["sodium#1"].panel_name == "Results"
    assert (r["sodium#2"].value, r["sodium#1"].value) == ("139", "138")
    assert _issues(r["chloride#1"]) == [
        ("warning", "the report marks it high, but 101 against 98-107 is normal")
    ]
    assert _issues(r["glucose#1"]) == [
        ("warning", "the report marks it normal, but 250 against 70-99 is high")
    ]
    assert _issues(r["creatinine#1"]) == [("info", "unit 'mo/dL' read as mg/dL")]
    assert r["creatinine#1"].unit.ucum == "mg/dL"
    assert _issues(r["albumin#1"]) == [("warning", "mg/dL is not a unit Albumin is reported in")]
    assert _issues(r["widgetase#1"]) == [
        ("warning", "unit 'zorks' not recognised: kept as printed"),
        ("info", "not in the code table: imported under its printed name, without a LOINC code"),
    ]
    assert r["widgetase#1"].display == "Widgetase"
    assert _issues(r["magnesium#1"]) == [
        (
            "error",
            "42 is outside anything a lab reports for Magnesium: a misread decimal point?",
        ),
        ("warning", "the report marks it normal, but 42 against 1.6-2.6 is high"),
    ]
    assert (r["hdl#1"].comparator, r["hdl#1"].value) == (">", "59")
    assert r["ag-ratio#1"].unit is None
    assert r["ag-ratio#1"].unit_raw == ""


def test_ocr_takes_what_two_passes_agree_on() -> None:
    a = "\n".join(
        [
            "Tests: (1) Basic Metabolic Panel",
            "Sodium        138 mEq/L     136-145",
            "Potassium  [L] 3.3 mEq/L     3.5-5.0",
            "Glucose       90 mo/dL      70-99",
        ]
    )
    b = "\n".join(
        [
            "Tests: (1) Basic Metabolic Panel",
            "Sodium        138 mEq/L",  # range not made out: does not vote
            "Potassium  [L] 8.4 mEq/L     3.5-5.0",  # outvoted
            "Glucose       90 mg/dL      70-99",
        ]
    )
    c = "\n".join(
        [
            "Tests: (1) Basic Metabolic Panel",
            "Sodium        138 mEq/L     136-145",
            "Potassium  [L] 3.3 mEq/L     3.5-5.0",
            "Glucose       90 mg/dL      70-99",
        ]
    )
    r = _consensus(a, b, c, ocr=True)
    assert r["sodium#1"].issues == []
    assert (r["sodium#1"].low, r["sodium#1"].high) == ("136", "145")
    assert r["sodium#1"].range_text == "136-145"
    assert r["potassium#1"].value == "3.3"
    assert r["potassium#1"].read_as == ["3.3", "8.4"]
    assert r["potassium#1"].line == "Potassium  [L] 3.3 mEq/L     3.5-5.0"
    assert r["potassium#1"].issues == []
    assert r["glucose#1"].unit_raw == "mg/dL"
    assert r["glucose#1"].issues == []  # no "read as" note with OCR


def test_ocr_disagreements_are_errors() -> None:
    a = "Potassium  [L] 3.3 mEq/L  3.5-5.0\nSodium    [H] 138 mEq/L  136-145"
    b = "Potassium  [L] 8.4 mEq/L  3.5-5.0\nSodium       138 mEq/L  136-145"
    r = _consensus(a, b, ocr=True)
    assert _issues(r["potassium#1"]) == [
        ("error", "OCR passes disagree on the value: 3.3 (x1) / 8.4 (x1)")
    ]
    assert _issues(r["sodium#1"]) == [
        ("error", "OCR passes disagree on the flag: H (x1) / none (x1)")
    ]
    c = "Potassium  [L] 3.9 mEq/L  3.5-5.0\nSodium    [H] 138 mEq/L  13-145"
    r = _consensus(a, b, c, ocr=True)
    assert "3.3 (x1) / 8.4 (x1) / 3.9 (x1)" in r["potassium#1"].issues[0].message
    # Two of three agree on the flag and on the range; the flag contradicts them.
    assert _issues(r["sodium#1"]) == [
        ("error", "the report marks it high, but 138 against 136-145 is normal")
    ]


def test_ocr_ties_on_the_range_are_errors() -> None:
    a = "Sodium   138 mEq/L  136-145"
    b = "Sodium   138 mEq/L  13-145"
    r = _consensus(a, b, ocr=True)
    assert _issues(r["sodium#1"]) == [
        ("error", "OCR passes disagree on the range: 136-145 (x1) / 13-145 (x1)")
    ]


def test_ocr_lines_are_aligned_across_passes() -> None:
    lines = [
        "Tests: (1) Chemistry",
        "Sodium        138 mEq/L     136-145",
        "BUN           14 mg/dL      7-20",
        "Chloride      101 mEq/L     98-107",
        "Tests: (2) Minerals",
        "Calcium       9.6 mg/dL     8.6-10.3",
        "Phosphorus    3.5 mg/dL     2.5-4.5",
    ]
    # The pass with the most lines sets the slots; the others are fitted into them.
    a = "\n".join([*lines, "Zzqx          7 mg/dL"])  # a line only this pass found
    b = "\n".join(
        [
            "Tests: (1) Chemistry",
            "Sodium        138 mEq/L     136-145",
            "BUM           14 mg/dL      7-20",  # BUN, misread: fitted into its slot
            "BUN           14 mg/dL      7-20",  # the slot is taken: a second match is dropped
            "Tests: (2) Minerals",  # Chloride missed: its slot is open, in another panel
            "Calclum       9.6 mg/dL     8.6-10.3",
            "Phosphorus    3.5 mg/dL     2.5-4.5",
        ]
    )
    c = "\n".join(lines).replace("Phosphorus    3.5", "Phosphorus    3.6")
    r = _consensus(a, b, c, ocr=True)
    assert list(r) == [
        "sodium#1",
        "bun#1",
        "chloride#1",
        "calcium#1",
        "phosphorus#1",
        "zzqx#1",
    ]
    assert r["bun#1"].issues == []
    assert r["bun#1"].name == "Urea nitrogen"
    assert r["calcium#1"].issues == []
    assert r["chloride#1"].issues == []  # two of three found it
    assert r["phosphorus#1"].value == "3.5"
    assert _issues(r["zzqx#1"]) == [
        ("error", "only 1 of 3 OCR passes found this line"),
        ("error", "OCR passes disagree on the value: 7 (x1)"),
        ("error", "OCR passes disagree on the flag: none (x1)"),
        ("error", "OCR passes disagree on the range: none (x1)"),
        ("info", "not in the code table: imported under its printed name, without a LOINC code"),
    ]
    assert r["zzqx#1"].panel_name == "Minerals"


PANELS = [
    "Tests: (1) Lipid Panel (80061)",
    "Triglycerides       120 mg/dL     <150",
    "Tests: (2) Hemoglobin A1c (83036)",
    "Hemoglobin A1c  [H] 6.1 %         4.0-5.6",
    "Tests: (3) CBC (85027)",
    "WBC                 6.1 K/uL      4.0-10.5",
    "Platelets           240 K/uL      150-400",
]


def test_a_misread_panel_number_does_not_split_the_panel() -> None:
    a = "\n".join(PANELS)
    b = a.replace("Tests: (3)", "Tests: (8)")
    c = a.replace("Tests: (2)", "Tests: (7)")
    r = _consensus(a, b, c, ocr=True)
    assert list(r) == ["triglycerides#1", "hba1c#1", "wbc#1", "platelets#1"]
    assert all(res.issues == [] for res in r.values())
    assert [(res.panel, res.panel_name) for res in r.values()] == [
        (1, "Lipid Panel"),
        (2, "Hemoglobin A1c"),
        (3, "CBC"),
        (3, "CBC"),
    ]


def test_panel_names_are_voted_across_passes() -> None:
    a = "\n".join(PANELS).replace("Panel (", "Pane1 (")
    b = "\n".join(PANELS).replace("A1c (", "Aic (")
    c = "\n".join(PANELS)
    reports = [labs.parse(t) for t in (a, c, b)]
    assert labs.panel_names(reports) == {1: "Lipid Panel", 2: "Hemoglobin A1c", 3: "CBC"}
    r = _consensus(a, c, b, ocr=True)
    assert r["hba1c#1"].panel_name == "Hemoglobin A1c"  # not the last pass's "Aic"
    # A tie goes to the earliest pass.
    assert labs.panel_names([labs.parse(b), labs.parse(c)])[2] == "Hemoglobin Aic"
    assert labs.panel_names([labs.parse(c), labs.parse(b)])[2] == "Hemoglobin A1c"


def test_a_test_only_a_later_pass_found_gets_its_own_slot() -> None:
    a = "Sodium   138 mEq/L\nChloride   101 mEq/L"
    b = "Sodium   138 mEq/L\nPotassium   4.1 mEq/L"
    r = _consensus(a, b, ocr=True)
    assert list(r) == ["sodium#1", "chloride#1", "potassium#1"]
    assert "only 1 of 2" in r["potassium#1"].issues[0].message


def test_one_ocr_pass_is_a_warning_and_contradictions_are_errors() -> None:
    r = _consensus("Glucose   [L] 90 mg/dL   70-99\nSodium   138 mEq/L   136-145", ocr=True)
    assert _issues(r["sodium#1"]) == [
        ("warning", "read once by OCR, with nothing to compare: check it")
    ]
    assert _issues(r["glucose#1"])[-1] == (
        "error",
        "the report marks it low, but 90 against 70-99 is normal",
    )


def _item(line: str, when: str = "2025-01-14", notes: list[str] | None = None) -> Item:
    (result,) = labs.consensus([labs.parse(line)], ocr=False)
    return labs.item("rid", result, when=when, notes=notes or [], ocr=False)


def test_observation_and_item() -> None:
    entry = _item(
        "Potassium       [L] 3.3 mEq/L          3.5-5.0",
        when="2025-01-14T08:25:00-05:00",
        notes=["Fasting specimen."],
    )
    obs = entry.resource
    assert obs["code"]["coding"] == [{"system": LOINC, "code": "2823-3", "display": "Potassium"}]
    assert obs["valueQuantity"] == {
        "value": 3.3,
        "unit": "mEq/L",
        "system": "http://unitsofmeasure.org",
        "code": "meq/L",
    }
    assert obs["issued"] == obs["effectiveDateTime"] == "2025-01-14T08:25:00-05:00"
    assert obs["interpretation"][0]["coding"][0]["code"] == "L"
    assert obs["referenceRange"] == [
        {
            "low": {
                "value": 3.5,
                "unit": "mEq/L",
                "system": "http://unitsofmeasure.org",
                "code": "meq/L",
            },
            "high": {
                "value": 5.0,
                "unit": "mEq/L",
                "system": "http://unitsofmeasure.org",
                "code": "meq/L",
            },
            "text": "3.5-5.0",
        }
    ]
    assert obs["note"] == [{"text": "Fasting specimen."}]
    assert entry.section == "Lab results: Results"
    assert entry.value == "3.3 mEq/L · low · range 3.5-5.0"
    assert entry.correctable
    assert entry.meta == {
        "read_as": ["3.3"],
        "unit": "mEq/L",
        "range_text": "3.5-5.0",
        "document_flag": "L",
        "plausible": [1, 10],
        "known": True,
        "ocr": False,
    }


def test_observations_without_codes_ranges_or_flags() -> None:
    bare = _item("Widgetase           12 zorks").resource
    assert bare["code"] == {"text": "Widgetase"}
    assert bare["valueQuantity"] == {"value": 12, "unit": "zorks"}
    assert not {"issued", "interpretation", "referenceRange", "note"} & set(bare)
    corrected = _item("Corrected Calcium   9.4 mg/dL").resource
    assert corrected["code"] == {"text": "Calcium, corrected for albumin"}
    below = _item("Triglycerides       90 mg/dL           <150").resource
    assert set(below["referenceRange"][0]) == {"high", "text"}
    above = _item("Free T4             1.2 ng/dL          >0.8").resource
    assert set(above["referenceRange"][0]) == {"low", "text"}
    text_only = _item("Ferritin            80 ng/mL           see note").resource
    assert text_only["referenceRange"] == [{"text": "see note"}]
    hdl = _item("HDL                 <5 mg/dL").resource
    assert hdl["valueQuantity"]["comparator"] == "<"
    unknown = _item("Widgetase           12").meta
    assert unknown["plausible"] is None
    assert unknown["known"] is False
    assert unknown["unit"] == ""


def test_a_range_without_its_text() -> None:
    (result,) = labs.consensus([labs.parse("Sodium   138 mEq/L   136-145")], ocr=False)
    result.range_text = ""
    assert labs._range_json(result) == [
        {
            "low": {
                "value": 136,
                "unit": "mEq/L",
                "system": "http://unitsofmeasure.org",
                "code": "meq/L",
            },
            "high": {
                "value": 145,
                "unit": "mEq/L",
                "system": "http://unitsofmeasure.org",
                "code": "meq/L",
            },
        }
    ]


def test_describe() -> None:
    assert labs.describe("5", "<", "mg/dL", "N", "") == "<5 mg/dL"
    assert labs.describe("5", "", "", "HH", "1-4") == "5 · critical high · range 1-4"


def test_correct_works_the_flag_out_again() -> None:
    entry = _item("Potassium       [L] 34 mEq/L          3.5-5.0")
    assert entry.blocked  # 34 is not a potassium
    labs.correct(entry, " 3.3 ")
    assert not entry.blocked
    assert entry.resource["valueQuantity"]["value"] == 3.3
    assert entry.resource["interpretation"][0]["coding"][0]["code"] == "L"
    assert entry.value == "3.3 mEq/L · low · range 3.5-5.0"
    assert [i.message for i in entry.issues] == ["entered by you (the document was read as 34)"]
    assert entry.meta["entered"] == "3.3"
    labs.correct(entry, "6")
    assert entry.resource["interpretation"][0]["coding"][0]["code"] == "H"
    labs.correct(entry, "4")
    assert "interpretation" not in entry.resource
    assert entry.value == "4 mEq/L · range 3.5-5.0"


def test_correct_with_a_comparator_keeps_the_documents_flag() -> None:
    entry = _item("Potassium       [L] 34 mEq/L          3.5-5.0")
    labs.correct(entry, "<3.5")
    quantity = entry.resource["valueQuantity"]
    assert (quantity["comparator"], quantity["value"]) == ("<", 3.5)
    assert entry.resource["interpretation"][0]["coding"][0]["code"] == "L"
    labs.correct(entry, "3.3")
    assert "comparator" not in entry.resource["valueQuantity"]


def test_correct_checks_the_new_value() -> None:
    entry = _item("Potassium           34 mEq/L")
    entry.meta["read_as"] = []
    labs.correct(entry, "40")
    assert [(i.level, i.message) for i in entry.issues] == [
        ("info", "entered by you (the document was read as nothing)"),
        ("error", "40 is outside anything a lab reports for Potassium"),
    ]
    assert "interpretation" not in entry.resource

    unknown = _item("Widgetase       [H] 12 zorks")
    labs.correct(unknown, "13")
    assert unknown.issues[-1].message.startswith("not in the code table")
    assert unknown.resource["interpretation"][0]["coding"][0]["code"] == "H"  # no range
    with pytest.raises(ValueError, match="'twelve' is not a number"):
        labs.correct(unknown, "twelve")
