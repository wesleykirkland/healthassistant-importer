"""Code tables: lab tests and vital signs to LOINC, units to UCUM.

A result is matched by the name the report prints (any alias, case and spacing
ignored). A test missing here is still imported, under its printed name and
without a LOINC code; add it here to give it one. Only codes checked against LOINC
belong in this table: a wrong code files a value under the wrong biomarker.

``plausible`` is the range any lab could report for the test, not a normal range:
a value outside it is almost certainly a misread (a dropped decimal point), and is
held back for a person to check.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

# Code system URIs: FHIR names each system by this exact string, so http:// is right
# (an identifier, never fetched).
LOINC = "http://loinc.org"  # NOSONAR
UCUM = "http://unitsofmeasure.org"
SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"


# Unit spellings (lower case, no spaces) that more than one table names.
MEQ_L = "meq/l"
MMOL_L = "mmol/l"
NG_DL = "ng/dl"
PG_ML = "pg/ml"
NG_ML = "ng/ml"
X10E3_UL = "x10e3/ul"
KG_M2 = "kg/m2"


@dataclass(frozen=True)
class Unit:
    display: str
    ucum: str


# Spelling on a report (lower case, no spaces) -> the unit.
UNITS: dict[str, Unit] = {
    MEQ_L: Unit("mEq/L", "meq/L"),
    MMOL_L: Unit("mmol/L", "mmol/L"),
    "mg/dl": Unit("mg/dL", "mg/dL"),
    "g/dl": Unit("g/dL", "g/dL"),
    "ug/dl": Unit("ug/dL", "ug/dL"),
    NG_DL: Unit("ng/dL", "ng/dL"),
    "mg/l": Unit("mg/L", "mg/L"),
    "iu/l": Unit("IU/L", "[IU]/L"),
    "u/l": Unit("U/L", "U/L"),
    PG_ML: Unit("pg/mL", "pg/mL"),
    NG_ML: Unit("ng/mL", "ng/mL"),
    "uiu/ml": Unit("uIU/mL", "u[IU]/mL"),
    "miu/l": Unit("mIU/L", "m[IU]/L"),
    "ml/min/1.73m2": Unit("mL/min/1.73m2", "mL/min/{1.73_m2}"),
    "%": Unit("%", "%"),
    "fl": Unit("fL", "fL"),
    "pg": Unit("pg", "pg"),
    "k/ul": Unit("K/uL", "10*3/uL"),
    X10E3_UL: Unit("x10E3/uL", "10*3/uL"),
    "m/ul": Unit("M/uL", "10*6/uL"),
    "x10e6/ul": Unit("x10E6/uL", "10*6/uL"),
}

_POUND = Unit("lb", "[lb_av]")

_CHEM = ("mg/dl",)


@dataclass(frozen=True)
class Test:
    key: str
    display: str
    loinc: str | None
    units: tuple[str, ...]  # UNITS keys the test is reported in
    plausible: tuple[float, float]
    aliases: tuple[str, ...] = ()


TESTS: tuple[Test, ...] = (
    Test("sodium", "Sodium", "2951-2", (MEQ_L, MMOL_L), (90, 200), ("na",)),
    Test("potassium", "Potassium", "2823-3", (MEQ_L, MMOL_L), (1, 10), ("k",)),
    Test("chloride", "Chloride", "2075-0", (MEQ_L, MMOL_L), (50, 150), ("cl",)),
    Test(
        "co2",
        "Carbon dioxide, total",
        "2028-9",
        (MEQ_L, MMOL_L),
        (2, 60),
        ("carbon dioxide", "total co2", "bicarbonate", "hco3"),
    ),
    Test("glucose", "Glucose", "2345-7", _CHEM, (5, 2000)),
    Test("bun", "Urea nitrogen", "3094-0", _CHEM, (0.5, 300), ("urea nitrogen",)),
    Test("creatinine", "Creatinine", "2160-0", _CHEM, (0.05, 40)),
    Test(
        "egfr",
        "eGFR (CKD-EPI 2021)",
        "98979-8",
        ("ml/min/1.73m2",),
        (1, 250),
        ("gfr", "egfr non-afr. american", "egfr ckd-epi"),
    ),
    Test("calcium", "Calcium", "17861-6", _CHEM, (2, 20), ("ca",)),
    Test("corrected-calcium", "Calcium, corrected for albumin", None, _CHEM, (2, 20)),
    Test(
        "bilirubin-total",
        "Bilirubin, total",
        "1975-2",
        _CHEM,
        (0, 60),
        ("total bilirubin", "t. bilirubin", "bilirubin"),
    ),
    Test(
        "protein-total",
        "Protein, total",
        "2885-2",
        ("g/dl",),
        (1, 20),
        ("t. protein", "total protein", "protein"),
    ),
    Test("albumin", "Albumin", "1751-7", ("g/dl",), (0.5, 10), ("alb",)),
    Test("globulin", "Globulin", "10834-0", ("g/dl",), (0.5, 10)),
    Test("ag-ratio", "Albumin/Globulin ratio", "1759-0", (), (0.1, 10), ("a/g ratio",)),
    Test("ast", "AST", "1920-8", ("iu/l", "u/l"), (1, 20000), ("sgot",)),
    Test("alt", "ALT", "1742-6", ("iu/l", "u/l"), (1, 20000), ("sgpt",)),
    Test(
        "alkaline-phosphatase",
        "Alkaline phosphatase",
        "6768-6",
        ("iu/l", "u/l"),
        (1, 5000),
        ("alkaline phos", "alk phos", "alp"),
    ),
    Test("magnesium", "Magnesium", "19123-9", _CHEM, (0.2, 10), ("mg",)),
    Test("phosphorus", "Phosphorus", "2777-1", _CHEM, (0.2, 20), ("phosphate", "phos")),
    Test("uric-acid", "Uric acid", "3084-1", _CHEM, (0.1, 30)),
    Test(
        "pth-intact",
        "Parathyroid hormone, intact",
        "2731-8",
        (PG_ML,),
        (0.5, 5000),
        ("ipth", "pth", "pth intact", "intact pth"),
    ),
    Test(
        "vitamin-d-25oh",
        "Vitamin D, 25-hydroxy (D2+D3)",
        "62292-8",
        (NG_ML,),
        (1, 300),
        ("vit d oh-25", "vitamin d 25-oh", "25-oh vitamin d", "vitamin d, 25-hydroxy"),
    ),
    Test("tsh", "TSH", "3016-3", ("uiu/ml", "miu/l"), (0.001, 200)),
    Test("free-t4", "Free T4", "3024-7", (NG_DL,), (0.05, 10), ("ft4", "t4 free")),
    Test("hba1c", "Hemoglobin A1c", "4548-4", ("%",), (2, 25), ("a1c", "hgb a1c")),
    Test("cholesterol", "Cholesterol, total", "2093-3", _CHEM, (20, 1000), ("total cholesterol",)),
    Test("hdl", "HDL cholesterol", "2085-9", _CHEM, (2, 300), ("hdl cholesterol",)),
    Test("ldl", "LDL cholesterol (calculated)", "13457-7", _CHEM, (1, 800), ("ldl calc",)),
    Test("triglycerides", "Triglycerides", "2571-8", _CHEM, (5, 10000), ("trig",)),
    Test(
        "testosterone",
        "Testosterone, total",
        "2986-8",
        (NG_DL,),
        (1, 3000),
        ("total testosterone",),
    ),
    Test("b12", "Vitamin B12", "2132-9", (PG_ML,), (20, 10000), ("vitamin b12",)),
    Test("ferritin", "Ferritin", "2276-4", (NG_ML,), (1, 100000)),
    Test("wbc", "WBC", "6690-2", ("k/ul", X10E3_UL), (0.1, 500)),
    Test("rbc", "RBC", "789-8", ("m/ul", "x10e6/ul"), (0.5, 10)),
    Test("hemoglobin", "Hemoglobin", "718-7", ("g/dl",), (1, 30), ("hgb",)),
    Test("hematocrit", "Hematocrit", "4544-3", ("%",), (5, 80), ("hct",)),
    Test("platelets", "Platelets", "777-3", ("k/ul", X10E3_UL), (1, 3000), ("plt",)),
    Test("mcv", "MCV", "787-2", ("fl",), (40, 150)),
    Test("mch", "MCH", "785-6", ("pg",), (10, 60)),
    Test("mchc", "MCHC", "786-4", ("g/dl",), (20, 45)),
    Test("rdw", "RDW", "788-0", ("%",), (5, 40)),
)


def norm_name(name: str) -> str:
    """A printed test name as compared: lower case, single spaces, no trailing dots."""
    return re.sub(r"\s+", " ", name.strip().lower()).strip(" .:")


_BY_NAME: dict[str, Test] = {}
for _t in TESTS:
    for _n in (_t.key, _t.display, *_t.aliases):
        _BY_NAME.setdefault(norm_name(_n), _t)


def find_test(name: str) -> Test | None:
    """The test a printed name stands for: exact (any alias), else a close spelling."""
    key = norm_name(name)
    if key in _BY_NAME:
        return _BY_NAME[key]
    close = difflib.get_close_matches(key, list(_BY_NAME), n=1, cutoff=0.88)
    return _BY_NAME[close[0]] if close else None


def norm_unit(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def find_unit(text: str, expected: tuple[str, ...] = ()) -> tuple[Unit | None, bool]:
    """The unit a printed spelling stands for, and whether it was an exact spelling.

    OCR misreads units most of all (``mo/dl``, ``ulU/ML``), so a spelling not in the
    table is matched to the closest one the test is reported in (any, when the test
    is unknown)."""
    key = norm_unit(text)
    if key in UNITS:
        return UNITS[key], True
    pool = list(expected) or list(UNITS)
    close = difflib.get_close_matches(key, pool, n=1, cutoff=0.6)
    return (UNITS[close[0]], False) if close else (None, False)


@dataclass(frozen=True)
class Vital:
    key: str
    display: str
    loinc: str
    units: dict[str, Unit]  # spelling on the document -> unit


VITALS: dict[str, Vital] = {
    "height": Vital(
        "height",
        "Body height",
        "8302-2",
        {"inches": Unit("in", "[in_i]"), "in": Unit("in", "[in_i]"), "cm": Unit("cm", "cm")},
    ),
    "weight": Vital(
        "weight",
        "Body weight",
        "29463-7",
        {
            "pounds": _POUND,
            "lbs": _POUND,
            "lb": _POUND,
            "kg": Unit("kg", "kg"),
        },
    ),
    "bmi": Vital("bmi", "Body mass index", "39156-5", {KG_M2: Unit(KG_M2, KG_M2)}),
    "pulse": Vital("pulse", "Heart rate", "8867-4", {"/minute": Unit("/min", "/min")}),
    "respiration": Vital(
        "respiration", "Respiratory rate", "9279-1", {"/minute": Unit("/min", "/min")}
    ),
    "temperature": Vital(
        "temperature",
        "Body temperature",
        "8310-5",
        {"degf": Unit("degF", "[degF]"), "degc": Unit("Cel", "Cel")},
    ),
    "spo2": Vital("spo2", "Oxygen saturation", "2708-6", {"%": Unit("%", "%")}),
}

BLOOD_PRESSURE = ("85354-9", "Blood pressure panel")
SYSTOLIC = ("8480-6", "Systolic blood pressure")
DIASTOLIC = ("8462-4", "Diastolic blood pressure")
MM_HG = Unit("mmHg", "mm[Hg]")

SMOKING_STATUS = ("72166-2", "Tobacco smoking status")
# Phrase on the document -> SNOMED CT finding.
SMOKING: tuple[tuple[str, str, str], ...] = (
    ("never smoked", "266919005", "Never smoker"),
    ("never smoker", "266919005", "Never smoker"),
    ("former smoker", "8517006", "Ex-smoker"),
    ("quit smoking", "8517006", "Ex-smoker"),
    ("current every day smoker", "449868002", "Smokes tobacco daily"),
    ("current some day smoker", "428041000124106", "Occasional tobacco smoker"),
)

# Relation on a family history -> HL7 v3 RoleCode.
RELATIONS: dict[str, tuple[str, str]] = {
    "mother": ("MTH", "mother"),
    "father": ("FTH", "father"),
    "sister": ("SIS", "sister"),
    "brother": ("BRO", "brother"),
    "daughter": ("DAU", "daughter"),
    "son": ("SONC", "son"),
    "maternal grandmother": ("MGRMTH", "maternal grandmother"),
    "maternal grandfather": ("MGRFTH", "maternal grandfather"),
    "paternal grandmother": ("PGRMTH", "paternal grandmother"),
    "paternal grandfather": ("PGRFTH", "paternal grandfather"),
    "maternal aunt": ("MAUNT", "maternal aunt"),
    "paternal aunt": ("PAUNT", "paternal aunt"),
    "maternal uncle": ("MUNCLE", "maternal uncle"),
    "paternal uncle": ("PUNCLE", "paternal uncle"),
    "aunt": ("AUNT", "aunt"),
    "uncle": ("UNCLE", "uncle"),
    "grandmother": ("GRMTH", "grandmother"),
    "grandfather": ("GRFTH", "grandfather"),
    "cousin": ("COUSN", "cousin"),
}
