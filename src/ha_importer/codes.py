"""Code tables: lab tests and vital signs to LOINC, units to UCUM.

A result is matched by the name the report prints (any alias, case and spacing
ignored). A test missing here is still imported, under its printed name and
without a LOINC code; add it here to give it one. Only codes checked against LOINC
belong in this table: a wrong code files a value under the wrong biomarker. Each
code's check digit is tested, and ``ha-importer check`` checks them all against
LOINC's own table when one is configured (ha_importer.loinc).

This table, not LOINC's, decides which code a printed name gets: LOINC has dozens of
codes a lab might print as "Sodium" (serum, blood, urine, 24-hour urine, ...). The
specimen and method of each code here are those a lab report means by the name.

A unit is read from UNITS (the spellings labs print), else by UCUM's grammar
(ha_importer.ucum), so any unit UCUM can write is kept with its UCUM code.

``plausible`` is the range any lab could report for the test, not a normal range:
a value outside it is almost certainly a misread (a dropped decimal point), and is
held back for a person to check.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

from ha_importer import ucum

# Code system URIs: FHIR names each system by this exact string, so http:// is right
# (an identifier, never fetched).
LOINC = "http://loinc.org"  # NOSONAR
UCUM = "http://unitsofmeasure.org"
SNOMED = "http://snomed.info/sct"
ICD10CM = "http://hl7.org/fhir/sid/icd-10-cm"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"  # NOSONAR


# Unit spellings (lower case, no spaces) that more than one table names.
MEQ_L = "meq/l"
MMOL_L = "mmol/l"
UMOL_L = "umol/l"
NMOL_L = "nmol/l"
MG_DL = "mg/dl"
G_DL = "g/dl"
UG_DL = "ug/dl"
NG_DL = "ng/dl"
MG_L = "mg/l"
PG_ML = "pg/ml"
NG_ML = "ng/ml"
U_L = "u/l"
IU_L = "iu/l"
U_ML = "u/ml"
IU_ML = "iu/ml"
MIU_ML = "miu/ml"
UIU_ML = "uiu/ml"
MG_G = "mg/g"
K_UL = "k/ul"
X10E3_UL = "x10e3/ul"
M_UL = "m/ul"
X10E6_UL = "x10e6/ul"
HPF = "/hpf"
MOSM_KG = "mosm/kg"
SECONDS = "s"
KG_M2 = "kg/m2"
MG_MG = "mg/mg"
PERCENT = "%"


# UCUM codes that more than one unit spelling maps to.
UCUM_10E3_UL = "10*3/uL"
UCUM_10E6_UL = "10*6/uL"


@dataclass(frozen=True)
class Unit:
    display: str
    ucum: str


def _units(*rows: tuple[str, str, tuple[str, ...]]) -> dict[str, Unit]:
    """Each unit under its display spelling and every other spelling a report uses.
    Spellings are compared in lower case, so two units may not share one: "G/L"
    (giga per liter, for cell counts) would take "g/L" (grams per liter) away."""
    out: dict[str, Unit] = {}
    for display, code, spellings in rows:
        unit = Unit(display, code)
        for spelling in (display, *spellings):
            key = norm_unit(spelling)
            if out.get(key, unit) != unit:
                raise ValueError(f"{spelling!r} spells both {out[key].display} and {display}")
            out[key] = unit
    return out


def norm_unit(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


# Spelling on a report (lower case, no spaces) -> the unit. Any other unit is read by
# its UCUM grammar (ha_importer.ucum); these are the spellings labs print, which an
# OCR misreading is matched against.
UNITS: dict[str, Unit] = _units(
    # Amount of substance
    ("mEq/L", "meq/L", ()),
    ("mmol/L", "mmol/L", ()),
    ("umol/L", "umol/L", ("µmol/L", "μmol/L", "mcmol/L")),
    ("nmol/L", "nmol/L", ()),
    ("pmol/L", "pmol/L", ()),
    ("mOsm/kg", "mosm/kg", ("mOsm/kg H2O", "mOsm/kgH2O")),
    # Mass
    ("g/dL", "g/dL", ()),
    ("mg/dL", "mg/dL", ()),
    ("ug/dL", "ug/dL", ("mcg/dL", "µg/dL", "μg/dL")),
    ("ng/dL", "ng/dL", ()),
    ("g/L", "g/L", ()),
    ("mg/L", "mg/L", ()),
    ("ug/L", "ug/L", ("mcg/L", "µg/L", "μg/L")),
    ("ng/L", "ng/L", ()),
    ("mg/mL", "mg/mL", ()),
    ("ug/mL", "ug/mL", ("mcg/mL", "µg/mL", "μg/mL")),
    ("ng/mL", "ng/mL", ()),
    ("pg/mL", "pg/mL", ()),
    ("ug/mL FEU", "ug/mL{FEU}", ("mcg/mL FEU", "µg/mL FEU", "ug/mL{FEU}")),
    ("mg/L FEU", "mg/L{FEU}", ("mg/L{FEU}",)),
    ("ng/mL FEU", "ng/mL{FEU}", ("ng/mL{FEU}",)),
    ("ng/mL/h", "ng/mL/h", ("ng/mL/hr", "ng/mL/hour")),
    ("mg/24 h", "mg/(24.h)", ("mg/24h", "mg/24hr", "mg/24 hrs", "mg/d", "mg/day")),
    ("g/24 h", "g/(24.h)", ("g/24h", "g/24hr", "g/d", "g/day")),
    ("mg/g", "mg/g", ("mg/g creat", "mg/gcreat", "mg/g{creat}", "mg/g creatinine")),
    ("mg/mmol", "mg/mmol", ("mg/mmol creat", "mg/mmol{creat}")),
    (MG_MG, MG_MG, ("mg/mg creat", "mg/mg{creat}")),
    # Units of activity
    ("U/L", "U/L", ()),
    ("IU/L", "[IU]/L", ()),
    ("U/mL", "U/mL", ()),
    ("IU/mL", "[IU]/mL", ()),
    ("kU/L", "kU/L", ()),
    ("kIU/L", "k[IU]/L", ()),
    ("mIU/mL", "m[IU]/mL", ()),
    ("mIU/L", "m[IU]/L", ()),
    ("uIU/mL", "u[IU]/mL", ("µIU/mL", "μIU/mL", "mcIU/mL")),
    ("AU/mL", "[arb'U]/mL", ()),
    ("EU/dL", "[EU]/dL", ("Ehrlich U/dL",)),
    # Counts
    (
        "K/uL",
        UCUM_10E3_UL,
        (
            "K/µL",
            "K/mcL",
            "K/mm3",
            "thou/uL",
            "thou/mm3",
            "10^3/uL",
            "Thousand/uL",
            UCUM_10E3_UL,
        ),
    ),
    ("x10E3/uL", UCUM_10E3_UL, ("x10^3/uL", "x10(3)/uL", "10E3/uL", "x10E3/µL", "x10*3/uL")),
    (
        "M/uL",
        UCUM_10E6_UL,
        (
            "M/µL",
            "M/mcL",
            "M/mm3",
            "mil/uL",
            "mill/uL",
            "10^6/uL",
            "Million/uL",
            UCUM_10E6_UL,
        ),
    ),
    ("x10E6/uL", UCUM_10E6_UL, ("x10^6/uL", "x10(6)/uL", "10E6/uL", "x10E6/µL", "x10*6/uL")),
    ("x10E9/L", "10*9/L", ("x10^9/L", "10^9/L", "10*9/L", "10E9/L")),
    ("x10E12/L", "10*12/L", ("x10^12/L", "10^12/L", "10*12/L", "10E12/L", "T/L")),
    ("/uL", "/uL", ("cells/uL", "/µL", "cells/µL", "/mcL", "cells/mcL")),
    ("/mm3", "/mm3", ("cells/mm3", "/cmm")),
    ("/HPF", "/[HPF]", ("/hpf", "per HPF", "cells/HPF")),
    ("/LPF", "/[LPF]", ("/lpf", "per LPF")),
    ("/100 WBC", "/100{WBCs}", ("/100WBC", "/100 WBCs", "per 100 WBC")),
    # Others
    ("%", "%", ()),
    ("fL", "fL", ()),
    ("pg", "pg", ()),
    ("mm/h", "mm/h", ("mm/hr", "mm/hour")),
    ("s", "s", ("sec", "secs", "second", "seconds")),
    ("mL/min/1.73m2", "mL/min/{1.73_m2}", ("mL/min/1.73 m2", "mL/min/1.73m^2", "mL/min/1.73m²")),
    ("mL/min", "mL/min", ()),
    ("ratio", "{ratio}", ()),
    ("index", "{index}", ()),
    ("titer", "{titer}", ()),
    ("mmHg", "mm[Hg]", ("mm Hg",)),
    (KG_M2, KG_M2, ("kg/m^2", "kg/m²")),
)

_POUND = Unit("lb", "[lb_av]")

_CHEM = (MG_DL,)
_ENZYME = (U_L, IU_L)
_COUNT_K = (K_UL, X10E3_UL, "x10e9/l")
_COUNT_M = (M_UL, X10E6_UL, "x10e12/l")


@dataclass(frozen=True)
class Test:
    key: str
    display: str
    loinc: str | None
    units: tuple[str, ...]  # UNITS keys the test is reported in
    plausible: tuple[float, float]
    aliases: tuple[str, ...] = ()

    def reports_in(self, unit: Unit) -> bool:
        """Whether ``unit`` is one the test is reported in, however it is spelled."""
        return not self.units or unit.ucum in {UNITS[u].ucum for u in self.units}


# Serum or plasma unless the LOINC name says otherwise; the units are those US labs
# report in. ``plausible`` takes in every unit listed (CRP in mg/L or mg/dL, say).
TESTS: tuple[Test, ...] = (
    # Electrolytes and kidney
    Test("sodium", "Sodium", "2951-2", (MEQ_L, MMOL_L), (90, 200), ("na", "sodium, serum")),
    Test("potassium", "Potassium", "2823-3", (MEQ_L, MMOL_L), (1, 10), ("k", "potassium, serum")),
    Test("chloride", "Chloride", "2075-0", (MEQ_L, MMOL_L), (50, 150), ("cl", "chloride, serum")),
    Test(
        "co2",
        "Carbon dioxide, total",
        "2028-9",
        (MEQ_L, MMOL_L),
        (2, 60),
        ("carbon dioxide", "total co2", "bicarbonate", "hco3", "co2, total"),
    ),
    Test("anion-gap", "Anion gap", "33037-3", (MEQ_L, MMOL_L), (-10, 80), ("agap",)),
    Test(
        "osmolality",
        "Osmolality",
        "2692-2",
        (MOSM_KG,),
        (150, 500),
        ("osmolality, serum", "serum osmolality"),
    ),
    Test(
        "glucose",
        "Glucose",
        "2345-7",
        _CHEM,
        (5, 2000),
        ("glucose, serum", "glucose, fasting", "fasting glucose", "glucose, plasma"),
    ),
    Test(
        "bun",
        "Urea nitrogen",
        "3094-0",
        _CHEM,
        (0.5, 300),
        ("blood urea nitrogen",),
    ),
    Test("creatinine", "Creatinine", "2160-0", _CHEM, (0.05, 40), ("creatinine, serum",)),
    Test(
        "bun-creatinine-ratio",
        "BUN/Creatinine ratio",
        "3097-3",
        (),
        (1, 200),
        ("bun/creat ratio", "urea nitrogen/creatinine ratio"),
    ),
    Test(
        "egfr",
        "eGFR (CKD-EPI 2021)",
        "98979-8",
        ("ml/min/1.73m2",),
        (1, 250),
        ("gfr", "egfr non-afr. american", "egfr ckd-epi"),
    ),
    Test("cystatin-c", "Cystatin C", "33863-2", (MG_L,), (0.1, 15)),
    Test("calcium", "Calcium", "17861-6", _CHEM, (2, 20), ("ca", "calcium, serum")),
    Test(
        "corrected-calcium",
        "Calcium, corrected for albumin",
        "46099-8",  # [Mass/volume] in Serum or Plasma: the mg/dL one (29265-6 is mmol/L)
        _CHEM,
        (4, 16),
        (
            "corrected calcium",
            "calcium, corrected",
            "calcium corrected for albumin",
            "ca corrected",
            "ca, corrected",
            "calcium (corrected)",
            "albumin-corrected calcium",
        ),
    ),
    Test(
        "calcium-ionized",
        "Calcium, ionized",
        "17863-2",
        (MG_DL, MMOL_L),
        (0.2, 10),
        ("ionized calcium", "ica", "calcium, ionized, serum"),
    ),
    Test("magnesium", "Magnesium", "19123-9", _CHEM, (0.2, 10), ("mg", "magnesium, serum")),
    Test("phosphorus", "Phosphorus", "2777-1", _CHEM, (0.2, 20), ("phosphate", "phos")),
    Test("uric-acid", "Uric acid", "3084-1", _CHEM, (0.1, 30), ("urate",)),
    # Liver, pancreas, muscle
    Test(
        "bilirubin-total",
        "Bilirubin, total",
        "1975-2",
        _CHEM,
        (0, 60),
        ("total bilirubin", "t. bilirubin", "bilirubin"),
    ),
    Test(
        "bilirubin-direct",
        "Bilirubin, direct",
        "1968-7",
        _CHEM,
        (0, 40),
        ("direct bilirubin", "d. bilirubin", "conjugated bilirubin"),
    ),
    Test(
        "bilirubin-indirect",
        "Bilirubin, indirect",
        "1971-1",
        _CHEM,
        (0, 40),
        ("indirect bilirubin", "unconjugated bilirubin"),
    ),
    Test(
        "protein-total",
        "Protein, total",
        "2885-2",
        (G_DL,),
        (1, 20),
        ("t. protein", "total protein", "protein"),
    ),
    Test("albumin", "Albumin", "1751-7", (G_DL,), (0.5, 10), ("alb", "albumin, serum")),
    Test("globulin", "Globulin", "10834-0", (G_DL,), (0.5, 10), ("globulin, total",)),
    Test(
        "ag-ratio",
        "Albumin/Globulin ratio",
        "1759-0",
        (),
        (0.1, 10),
        ("a/g ratio",),
    ),
    Test("ast", "AST", "1920-8", _ENZYME, (1, 20000), ("sgot", "ast (sgot)")),
    Test("alt", "ALT", "1742-6", _ENZYME, (1, 20000), ("sgpt", "alt (sgpt)")),
    Test(
        "alkaline-phosphatase",
        "Alkaline phosphatase",
        "6768-6",
        _ENZYME,
        (1, 5000),
        ("alkaline phos", "alk phos", "alp"),
    ),
    Test(
        "ggt",
        "GGT",
        "2324-2",
        _ENZYME,
        (1, 20000),
        ("gamma-glutamyl transferase", "gamma glutamyl transferase", "gamma gt", "ggtp"),
    ),
    # 2532-0 (no method) is DISCOURAGED; LOINC maps it to the lactate-to-pyruvate
    # method most labs run (MapTo.csv, LOINC 2.83).
    Test("ldh", "LDH", "14804-9", _ENZYME, (10, 50000), ("lactate dehydrogenase", "ld")),
    Test(
        "ck",
        "Creatine kinase",
        "2157-6",
        _ENZYME,
        (1, 500000),
        ("cpk", "ck, total", "creatine kinase, total"),
    ),
    Test("amylase", "Amylase", "1798-8", _ENZYME, (1, 20000), ("amylase, serum",)),
    Test("lipase", "Lipase", "3040-3", _ENZYME, (1, 50000), ("lipase, serum",)),
    Test("ammonia", "Ammonia", "16362-6", (UMOL_L,), (1, 2000), ("nh3", "ammonia, plasma")),
    Test("lactate", "Lactate", "2524-7", (MMOL_L,), (0.1, 40), ("lactic acid",)),
    Test("prealbumin", "Prealbumin", "14338-8", (MG_DL,), (1, 100), ("transthyretin",)),
    # Diabetes
    Test(
        "hba1c",
        "Hemoglobin A1c",
        "4548-4",
        (PERCENT,),
        (2, 25),
        ("a1c", "hgb a1c", "glycohemoglobin", "glycated hemoglobin"),
    ),
    Test(
        "eag",
        "Estimated average glucose",
        "27353-2",
        _CHEM,
        (20, 800),
        ("estim. avg glu (eag)",),
    ),
    Test(
        "insulin",
        "Insulin",
        "20448-7",
        (UIU_ML, "miu/l"),
        (0.1, 3000),
        ("insulin, fasting", "fasting insulin"),
    ),
    Test("c-peptide", "C-peptide", "1986-9", (NG_ML,), (0.01, 50), ("c peptide",)),
    Test("fructosamine", "Fructosamine", "15069-8", (UMOL_L,), (50, 2000)),
    Test(
        "beta-hydroxybutyrate",
        "Beta-hydroxybutyrate",
        "6873-4",
        (MMOL_L,),
        (0, 30),
        ("beta hydroxybutyrate", "bhb"),
    ),
    # Lipids
    Test(
        "cholesterol",
        "Cholesterol, total",
        "2093-3",
        _CHEM,
        (20, 1000),
        ("total cholesterol",),
    ),
    Test("hdl", "HDL cholesterol", "2085-9", _CHEM, (2, 300), ("hdl-c",)),
    Test(
        "ldl",
        "LDL cholesterol (calculated)",
        "13457-7",
        _CHEM,
        (1, 800),
        ("ldl calc", "ldl cholesterol", "ldl-c", "ldl chol calc (nih)", "ldl cholesterol calc"),
    ),
    Test(
        "ldl-direct",
        "LDL cholesterol, direct",
        "18262-6",
        _CHEM,
        (1, 800),
        ("direct ldl", "ldl direct", "ldl-c, direct"),
    ),
    Test(
        "vldl",
        "VLDL cholesterol (calculated)",
        "13458-5",
        _CHEM,
        (1, 1000),
        ("vldl cholesterol", "vldl cholesterol cal", "vldl calc", "vldl-c"),
    ),
    Test(
        "non-hdl",
        "Non-HDL cholesterol",
        "43396-1",
        _CHEM,
        (5, 1000),
        ("non hdl cholesterol", "non-hdl-c", "cholesterol, non-hdl"),
    ),
    Test(
        "chol-hdl-ratio",
        "Cholesterol/HDL ratio",
        "9830-1",
        (),
        (0.5, 50),
        ("chol/hdlc ratio", "chol/hdl ratio", "total cholesterol/hdl ratio", "t. chol/hdl ratio"),
    ),
    Test("triglycerides", "Triglycerides", "2571-8", _CHEM, (5, 10000), ("trig", "triglyceride")),
    Test("apob", "Apolipoprotein B", "1884-6", _CHEM, (5, 500), ("apo b",)),
    Test(
        "lpa",
        "Lipoprotein (a)",
        "43583-4",
        (NMOL_L,),
        (0, 1500),
        ("lp(a)", "lipoprotein(a)", "lipoprotein a"),
    ),
    # Thyroid
    Test(
        "tsh",
        "TSH",
        "3016-3",
        (UIU_ML, "miu/l"),
        (0.001, 200),
        ("thyroid stimulating hormone", "thyrotropin"),
    ),
    Test(
        "free-t4",
        "Free T4",
        "3024-7",
        (NG_DL,),
        (0.05, 10),
        ("ft4", "t4 free", "t4, free", "t4,free(direct)", "free thyroxine", "thyroxine, free"),
    ),
    Test(
        "t4-total",
        "T4, total",
        "3026-2",
        (UG_DL,),
        (0.5, 40),
        ("t4", "total t4", "thyroxine", "thyroxine (t4)", "thyroxine, total"),
    ),
    Test(
        "free-t3",
        "Free T3",
        "3051-0",
        (PG_ML,),
        (0.2, 50),
        ("ft3", "t3 free", "t3, free", "triiodothyronine, free", "triiodothyronine (t3), free"),
    ),
    Test(
        "t3-total",
        "T3, total",
        "3053-6",
        (NG_DL,),
        (10, 1500),
        ("t3", "total t3", "triiodothyronine", "triiodothyronine (t3)"),
    ),
    Test(
        "reverse-t3",
        "Reverse T3",
        "3052-8",
        (NG_DL,),
        (1, 500),
        ("rt3", "t3, reverse", "reverse t3, serum"),
    ),
    Test(
        "t3-uptake",
        "T3 uptake",
        "3050-2",
        (PERCENT,),
        (5, 80),
        ("t3 resin uptake", "t3ru"),
    ),
    Test(
        "free-t4-index",
        "Free T4 index",
        "32215-6",
        (),
        (0.2, 20),
        ("free thyroxine index", "fti", "t7", "free t4 index (t7)"),
    ),
    Test(
        "tpo-ab",
        "Thyroid peroxidase antibodies",
        "8099-4",
        (IU_ML,),
        (0, 10000),
        ("tpo antibodies", "thyroid peroxidase (tpo) ab", "anti-tpo", "tpo ab"),
    ),
    Test(
        "tg-ab",
        "Thyroglobulin antibodies",
        "8098-6",
        (IU_ML,),
        (0, 10000),
        ("thyroglobulin antibody", "thyroglobulin ab", "antithyroglobulin ab", "tg ab"),
    ),
    Test("thyroglobulin", "Thyroglobulin", "3013-0", (NG_ML,), (0, 100000)),
    # Hormones
    Test(
        "pth-intact",
        "Parathyroid hormone, intact",
        "2731-8",
        (PG_ML,),
        (0.5, 5000),
        ("ipth", "pth", "pth intact", "intact pth", "pth, intact"),
    ),
    Test(
        "testosterone",
        "Testosterone, total",
        "2986-8",
        (NG_DL,),
        (1, 3000),
        (
            "total testosterone",
            "testosterone, serum",
            "testosterone, total, serum",
            "testost",
        ),
    ),
    Test(
        "testosterone-free",
        "Testosterone, free",
        "2991-8",
        (PG_ML,),
        (0, 2000),
        ("free testosterone", "free testosterone (direct)", "testosterone, free, direct"),
    ),
    Test(
        "testosterone-bioavailable",
        "Testosterone, bioavailable",
        "2990-0",
        (NG_DL,),
        (0, 2000),
        ("bioavailable testosterone",),
    ),
    Test(
        "shbg",
        "Sex hormone binding globulin",
        "13967-5",
        (NMOL_L,),
        (1, 500),
        ("sex horm binding glob, serum", "sex hormone binding glob"),
    ),
    Test("estradiol", "Estradiol", "2243-4", (PG_ML,), (0, 50000), ("e2",)),
    Test("progesterone", "Progesterone", "2839-9", (NG_ML,), (0, 1000)),
    Test("lh", "LH", "10501-5", (MIU_ML,), (0, 500), ("luteinizing hormone",)),
    Test(
        "fsh",
        "FSH",
        "15067-2",
        (MIU_ML,),
        (0, 500),
        ("follicle stimulating hormone", "follicle-stimulating hormone"),
    ),
    Test("prolactin", "Prolactin", "2842-3", (NG_ML,), (0.1, 50000)),
    Test(
        "dhea-s",
        "DHEA sulfate",
        "2191-5",
        (UG_DL,),
        (1, 2000),
        ("dhea-sulfate", "dheas"),
    ),
    Test(
        "cortisol",
        "Cortisol",
        "2143-6",
        (UG_DL,),
        (0.1, 200),
        ("cortisol, total", "cortisol, am", "am cortisol"),
    ),
    Test("acth", "ACTH", "2141-0", (PG_ML,), (1, 5000), ("corticotropin", "acth, plasma")),
    Test(
        "igf-1",
        "IGF-1",
        "2484-4",
        (NG_ML,),
        (5, 2000),
        ("igf-i", "insulin-like growth factor i", "insulin-like growth factor 1", "somatomedin c"),
    ),
    Test(
        "hcg",
        "hCG, beta subunit",
        "21198-7",
        (MIU_ML,),
        (0, 500000),
        ("beta hcg", "b-hcg", "hcg, beta subunit, quant", "hcg, quantitative", "hcg beta"),
    ),
    Test(
        "amh",
        "Anti-Mullerian hormone",
        "38476-8",
        (NG_ML,),
        (0, 100),
        ("antimullerian hormone", "mullerian inhibiting substance"),
    ),
    Test("aldosterone", "Aldosterone", "1763-2", (NG_DL,), (0, 500)),
    Test(
        "renin",
        "Renin activity",
        "2915-7",
        ("ng/ml/h",),
        (0, 200),
        ("plasma renin activity", "pra"),
    ),
    # Prostate and tumor markers
    Test(
        "psa",
        "PSA",
        "2857-1",
        (NG_ML,),
        (0, 10000),
        ("prostate specific ag", "prostate specific antigen", "psa, total", "total psa"),
    ),
    Test("psa-free", "PSA, free", "10886-0", (NG_ML,), (0, 1000), ("free psa",)),
    Test(
        "psa-free-percent",
        "PSA, % free",
        "12841-3",
        (PERCENT,),
        (0, 100),
        ("% free psa", "percent free psa", "free psa %"),
    ),
    Test("cea", "CEA", "2039-6", (NG_ML,), (0, 100000), ("carcinoembryonic antigen",)),
    Test("ca-125", "CA 125", "10334-1", (U_ML,), (0, 100000), ("ca125", "cancer antigen 125")),
    Test("ca-19-9", "CA 19-9", "24108-3", (U_ML,), (0, 1000000), ("ca19-9", "cancer antigen 19-9")),
    Test(
        "afp",
        "AFP",
        "1834-1",
        (NG_ML,),
        (0, 1000000),
        ("alpha-fetoprotein", "alpha fetoprotein", "afp, tumor marker"),
    ),
    # Vitamins, minerals, iron
    Test(
        "vitamin-d-25oh",
        "Vitamin D, 25-hydroxy (D2+D3)",
        "62292-8",
        (NG_ML,),
        (1, 300),
        (
            "vit d oh-25",
            "vitamin d 25-oh",
            "25-oh vitamin d",
            "vitamin d, 25-hydroxy",
            "vitamin d, 25-oh, total",
            "vitamin d,25-oh,total,ia",
        ),
    ),
    Test(
        "vitamin-d-125",
        "Vitamin D, 1,25-dihydroxy",
        "62290-2",
        (PG_ML,),
        (1, 1000),
        ("1,25-dihydroxy vitamin d", "1,25-dihydroxyvitamin d", "vitamin d 1,25-dihydroxy"),
    ),
    Test(
        "b12",
        "Vitamin B12",
        "2132-9",
        (PG_ML,),
        (20, 10000),
        ("vitamin b-12", "cobalamin"),
    ),
    Test(
        "folate",
        "Folate",
        "2284-8",
        (NG_ML,),
        (0.1, 100),
        ("folic acid", "folate, serum", "serum folate"),
    ),
    Test(
        "mma",
        "Methylmalonic acid",
        "13964-2",
        (NMOL_L,),
        (10, 100000),
        ("methylmalonic acid, serum",),
    ),
    Test("vitamin-a", "Vitamin A", "2923-1", (UG_DL,), (1, 500), ("retinol",)),
    Test("homocysteine", "Homocysteine", "13965-9", (UMOL_L,), (1, 500), ("homocyst(e)ine",)),
    Test("zinc", "Zinc", "5763-8", (UG_DL,), (5, 1000), ("zinc, serum",)),
    Test("copper", "Copper", "5631-7", (UG_DL,), (5, 1000), ("copper, serum",)),
    Test("ferritin", "Ferritin", "2276-4", (NG_ML,), (1, 100000), ("ferritin, serum",)),
    Test("iron", "Iron", "2498-4", (UG_DL,), (2, 2000), ("iron, total", "serum iron", "fe")),
    Test(
        "tibc",
        "Iron binding capacity",
        "2500-7",
        (UG_DL,),
        (20, 1500),
        ("total iron binding capacity", "iron bind.cap.(tibc)"),
    ),
    Test(
        "uibc",
        "Unsaturated iron binding capacity",
        "2501-5",
        (UG_DL,),
        (0, 1500),
        (),
    ),
    Test(
        "iron-saturation",
        "Iron saturation",
        "2502-3",
        (PERCENT,),
        (0, 100),
        ("transferrin saturation", "tsat", "% saturation", "iron % saturation"),
    ),
    Test("transferrin", "Transferrin", "3034-6", (MG_DL,), (20, 1000)),
    # Inflammation, immunology
    Test(
        "crp",
        "C-reactive protein",
        "1988-5",
        (MG_L, MG_DL),
        (0, 1000),
        ("c reactive protein",),
    ),
    Test(
        "hs-crp",
        "C-reactive protein, high sensitivity",
        "30522-7",
        (MG_L,),
        (0, 1000),
        ("hscrp", "c-reactive protein, cardiac", "crp, high sensitivity", "cardio crp"),
    ),
    Test(
        "esr",
        "Sedimentation rate",
        "4537-7",
        ("mm/h",),
        (0, 200),
        ("sed rate", "sedimentation rate-westergren", "erythrocyte sedimentation rate"),
    ),
    Test(
        "rf",
        "Rheumatoid factor",
        "11572-5",
        (IU_ML,),
        (0, 10000),
        ("ra latex turbid.", "rheumatoid factor, quant"),
    ),
    Test(
        "ccp-ab",
        "Cyclic citrullinated peptide antibodies",
        "53027-9",
        (U_ML,),
        (0, 1000),
        ("anti-ccp", "ccp antibodies", "cyclic citrullin peptide ab", "ccp ab"),
    ),
    Test("iga", "IgA", "2458-8", (MG_DL,), (1, 10000), ("immunoglobulin a", "iga, serum")),
    Test("igg", "IgG", "2465-3", (MG_DL,), (10, 10000), ("immunoglobulin g", "igg, serum")),
    Test("igm", "IgM", "2472-9", (MG_DL,), (1, 10000), ("immunoglobulin m", "igm, serum")),
    Test(
        "ige",
        "IgE",
        "19113-0",
        (IU_ML, "kiu/l"),
        (0, 100000),
        ("immunoglobulin e", "ige, total", "total ige", "ige, serum"),
    ),
    Test("c3", "Complement C3", "4485-9", (MG_DL,), (5, 500), ("c3 complement",)),
    Test("c4", "Complement C4", "4498-2", (MG_DL,), (1, 200), ("c4 complement",)),
    Test("haptoglobin", "Haptoglobin", "4542-7", (MG_DL,), (0, 1000)),
    Test("ceruloplasmin", "Ceruloplasmin", "2064-4", (MG_DL,), (1, 200)),
    Test(
        "hbsab",
        "Hepatitis B surface antibody, quantitative",
        "16935-9",
        (MIU_ML,),
        (0, 100000),
        ("anti-hbs", "hep b surface ab, quant", "hbsab, quant"),
    ),
    # 5671-3 (blood) is DISCOURAGED; LOINC maps it to venous or capillary blood: a
    # lab's draw is venous (MapTo.csv, LOINC 2.83).
    Test("lead", "Lead, blood", "77307-7", (UG_DL,), (0, 500), ("blood lead",)),
    # Heart
    Test(
        "troponin-i",
        "Troponin I, cardiac",
        "10839-9",
        (NG_ML,),
        (0, 1000),
        ("troponin i", "ctni", "tni"),
    ),
    Test(
        "bnp",
        "BNP",
        "30934-4",
        (PG_ML,),
        (0, 100000),
        ("b-type natriuretic peptide", "brain natriuretic peptide", "natriuretic peptide b"),
    ),
    Test(
        "nt-probnp",
        "NT-proBNP",
        "33762-6",
        (PG_ML,),
        (0, 300000),
        ("nt-pro bnp", "probnp", "pro-bnp", "n-terminal pro-bnp"),
    ),
    # Coagulation
    Test(
        "pt",
        "Prothrombin time",
        "5902-2",
        (SECONDS,),
        (5, 200),
        ("pro time", "protime"),
    ),
    Test("inr", "INR", "6301-6", (), (0.5, 20), ("inr(pt)",)),
    Test(
        "ptt",
        "aPTT",
        "3173-2",
        (SECONDS,),
        (10, 300),
        (
            "activated ptt",
            "partial thromboplastin time",
            "activated partial thromboplastin time",
        ),
    ),
    Test("fibrinogen", "Fibrinogen", "3255-7", (MG_DL,), (10, 2000), ("fibrinogen activity",)),
    Test(
        "d-dimer",
        "D-dimer (FEU)",
        "48065-7",
        ("ug/mlfeu", "mg/lfeu", "ng/mlfeu"),
        (0, 100000),
        ("d dimer", "fibrin d-dimer", "d-dimer, quant"),
    ),
    # Blood count
    Test(
        "wbc",
        "WBC",
        "6690-2",
        _COUNT_K,
        (0.1, 500),
        ("white blood cell count", "white blood cells", "leukocytes", "wbc count"),
    ),
    Test(
        "rbc",
        "RBC",
        "789-8",
        _COUNT_M,
        (0.5, 10),
        ("red blood cell count", "red blood cells", "erythrocytes", "rbc count"),
    ),
    Test("hemoglobin", "Hemoglobin", "718-7", (G_DL,), (1, 30), ("hgb", "hb")),
    Test("hematocrit", "Hematocrit", "4544-3", (PERCENT,), (5, 80), ("hct",)),
    Test(
        "platelets",
        "Platelets",
        "777-3",
        _COUNT_K,
        (1, 3000),
        ("plt", "platelet count", "platelet"),
    ),
    Test("mcv", "MCV", "787-2", ("fl",), (40, 150), ("mean corpuscular volume",)),
    Test("mch", "MCH", "785-6", ("pg",), (10, 60), ("mean corpuscular hemoglobin",)),
    Test("mchc", "MCHC", "786-4", (G_DL,), (20, 45)),
    Test("rdw", "RDW", "788-0", (PERCENT,), (5, 40), ("rdw-cv",)),
    Test("mpv", "MPV", "32623-1", ("fl",), (3, 30), ("mean platelet volume",)),
    Test(
        "neutrophils",
        "Neutrophils (%)",
        "770-8",
        (PERCENT,),
        (0, 100),
        ("neutrophils %", "neut %", "% neutrophils", "segs", "polys", "ne%", "neut%"),
    ),
    Test(
        "lymphocytes",
        "Lymphocytes (%)",
        "736-9",
        (PERCENT,),
        (0, 100),
        ("lymphs", "lymphocytes %", "lymph %", "% lymphocytes", "ly%", "lymph%"),
    ),
    Test(
        "monocytes",
        "Monocytes (%)",
        "5905-5",
        (PERCENT,),
        (0, 100),
        ("monos", "monocytes %", "mono %", "% monocytes", "mo%", "mono%"),
    ),
    Test(
        "eosinophils",
        "Eosinophils (%)",
        "713-8",
        (PERCENT,),
        (0, 100),
        ("eos", "eosinophils %", "eos %", "% eosinophils", "eo%", "eos%"),
    ),
    Test(
        "basophils",
        "Basophils (%)",
        "706-2",
        (PERCENT,),
        (0, 100),
        ("basos", "basophils %", "baso %", "% basophils", "ba%", "baso%"),
    ),
    Test(
        "immature-granulocytes",
        "Immature granulocytes (%)",
        "71695-1",
        (PERCENT,),
        (0, 100),
        ("immature granulocytes", "immature grans", "immature granulocytes %", "ig %"),
    ),
    Test(
        "neutrophils-absolute",
        "Neutrophils (absolute)",
        "751-8",
        _COUNT_K,
        (0, 500),
        (
            "neutrophils, absolute",
            "absolute neutrophils",
            "anc",
            "neut #",
            "neutrophils (abs)",
            "ne#",
        ),
    ),
    Test(
        "lymphocytes-absolute",
        "Lymphocytes (absolute)",
        "731-0",
        _COUNT_K,
        (0, 500),
        (
            "lymphs (absolute)",
            "lymphocytes, absolute",
            "absolute lymphocytes",
            "alc",
            "lymph #",
            "lymphocytes (abs)",
            "ly#",
        ),
    ),
    Test(
        "monocytes-absolute",
        "Monocytes (absolute)",
        "742-7",
        _COUNT_K,
        (0, 100),
        (
            "monocytes(absolute)",
            "monocytes, absolute",
            "absolute monocytes",
            "mono #",
            "monocytes (abs)",
            "mo#",
        ),
    ),
    Test(
        "eosinophils-absolute",
        "Eosinophils (absolute)",
        "711-2",
        _COUNT_K,
        (0, 100),
        (
            "eos (absolute)",
            "eosinophils, absolute",
            "absolute eosinophils",
            "eos #",
            "eosinophils (abs)",
            "eo#",
        ),
    ),
    Test(
        "basophils-absolute",
        "Basophils (absolute)",
        "704-7",
        _COUNT_K,
        (0, 100),
        (
            "baso (absolute)",
            "basophils, absolute",
            "absolute basophils",
            "baso #",
            "basophils (abs)",
            "ba#",
        ),
    ),
    Test(
        "immature-granulocytes-absolute",
        "Immature granulocytes (absolute)",
        "53115-2",
        _COUNT_K,
        (0, 100),
        ("immature grans (abs)", "immature granulocytes, absolute", "ig #"),
    ),
    Test(
        "nrbc",
        "Nucleated RBC",
        "58413-6",
        ("/100wbc",),
        (0, 500),
        ("nucleated red blood cells", "nrbc %"),
    ),
    Test(
        "reticulocytes",
        "Reticulocytes (%)",
        "4679-7",
        (PERCENT,),
        (0, 50),
        ("reticulocyte count", "retic count", "retic %"),
    ),
    Test(
        "reticulocytes-absolute",
        "Reticulocytes (absolute)",
        "60474-4",
        (*_COUNT_K, *_COUNT_M),
        (0, 1000),
        ("reticulocytes, absolute", "absolute retic", "retic abs", "reticulocyte, absolute"),
    ),
    # Urine
    Test(
        "urine-specific-gravity",
        "Specific gravity, urine",
        "5811-5",
        (),
        (1.0, 1.08),
        ("specific gravity", "sp gravity", "urine specific gravity"),
    ),
    Test("urine-ph", "pH, urine", "5803-2", (), (3, 11), ("urine ph", "ph (urine)")),
    Test(
        "urine-albumin",
        "Albumin, urine",
        "14957-5",
        (MG_L, "ug/ml"),
        (0, 10000),
        (
            "microalbumin",
            "urine albumin",
            "microalbumin, urine",
            "microalb",
            "albumin, random urine",
        ),
    ),
    Test(
        "urine-creatinine",
        "Creatinine, urine",
        "2161-8",
        _CHEM,
        (1, 1000),
        ("urine creatinine", "creatinine, random urine", "creatinine urine"),
    ),
    Test(
        "uacr",
        "Albumin/Creatinine ratio, urine",
        "9318-7",
        (MG_G,),
        (0, 50000),
        (
            "acr",
            "albumin/creatinine ratio",
            "microalb/creat ratio",
            "microalbumin/creatinine ratio",
        ),
    ),
    Test(
        "upcr",
        "Protein/Creatinine ratio, urine",
        "2890-2",
        (MG_G, MG_MG),
        (0, 50000),
        ("protein/creatinine ratio", "protein/creat ratio"),
    ),
    Test(
        "urine-wbc",
        "WBC, urine",
        "5821-4",
        (HPF,),
        (0, 1000),
        ("urine wbc", "wbc/hpf", "wbc (urine)"),
    ),
    Test(
        "urine-rbc",
        "RBC, urine",
        "13945-1",
        (HPF,),
        (0, 1000),
        ("urine rbc", "rbc/hpf", "rbc (urine)"),
    ),
    Test(
        "urine-osmolality",
        "Osmolality, urine",
        "2695-5",
        (MOSM_KG,),
        (20, 2000),
        ("urine osmolality",),
    ),
    Test(
        "urine-sodium",
        "Sodium, urine",
        "2955-3",
        (MEQ_L, MMOL_L),
        (1, 400),
        ("urine sodium", "sodium, random urine"),
    ),
    Test(
        "urine-potassium",
        "Potassium, urine",
        "2828-2",
        (MEQ_L, MMOL_L),
        (1, 300),
        ("urine potassium", "potassium, random urine"),
    ),
)


def norm_name(name: str) -> str:
    """A printed test name as compared: lower case, single spaces, no dots or stray
    punctuation at the end ("WBC.", OCR's "ne#.,")."""
    return re.sub(r"\s+", " ", name.strip().lower()).strip(" .:,;")


_BY_NAME: dict[str, Test] = {}
for _t in TESTS:
    for _n in (_t.key, _t.display, *_t.aliases):
        _BY_NAME.setdefault(norm_name(_n), _t)


# Characters OCR takes for one another in a short name ("pit" for "plt", "e0%" for
# "eo%"), which a close spelling misses: three letters with one wrong are not close.
_OCR_ALIKE = str.maketrans({"1": "l", "i": "l", "|": "l", "!": "l", "0": "o"})
# Each name with those read alike -> its test (None: two tests read alike, so neither).
_BY_ALIKE: dict[str, Test | None] = {}
for _n, _t in _BY_NAME.items():
    _k = _n.translate(_OCR_ALIKE)
    _BY_ALIKE[_k] = _t if _BY_ALIKE.get(_k, _t) is _t else None


def find_test(name: str) -> Test | None:
    """The test a printed name stands for: exact (any alias), else the same with the
    characters OCR confuses read alike, else a close spelling."""
    key = norm_name(name)
    if key in _BY_NAME:
        return _BY_NAME[key]
    alike = _BY_ALIKE.get(key.translate(_OCR_ALIKE))
    if alike is not None:
        return alike
    close = difflib.get_close_matches(key, list(_BY_NAME), n=1, cutoff=0.88)
    return _BY_NAME[close[0]] if close else None


def find_unit(text: str, expected: tuple[str, ...] = ()) -> tuple[Unit | None, bool]:
    """The unit a printed spelling stands for, and whether it was read as printed.

    In order: a spelling in UNITS; for a known test, the closest of the units it is
    reported in, since OCR misreads units most of all (``mo/dl``, which UCUM would
    take for months per deciliter); any unit UCUM's grammar reads (ha_importer.ucum);
    else the closest spelling in UNITS (``ulU/ML``)."""
    key = norm_unit(text)
    if key in UNITS:
        return UNITS[key], True
    close = difflib.get_close_matches(key, list(expected), n=1, cutoff=0.6)
    if close:
        return UNITS[close[0]], False
    code = ucum.parse(text)
    if code:
        return Unit(ucum.display(code), code), True
    close = difflib.get_close_matches(key, list(UNITS), n=1, cutoff=0.6)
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
    "bmi": Vital("bmi", "Body mass index", "39156-5", {KG_M2: UNITS[KG_M2]}),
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
