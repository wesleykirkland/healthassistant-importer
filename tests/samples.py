"""Synthetic, fictional documents in the athenaPractice layout. No real person or
practice: Jane Q Sample, Alex Rivera MD and Example Endocrinology are made up."""

from __future__ import annotations

from ha_importer.document import Document

PROVIDER = "Alex Rivera MD ( Main Office )"
PATIENT = "Patient: Jane Q Sample [123456]"
DOB = "DOB: 01/02/1990"


def header(kind: str = "Office Visit: Hypothyroidism ( 01/15/2025 )") -> list[str]:
    return [PROVIDER, kind, PATIENT, DOB]


VISIT_BODY = [
    "",
    "History of Present Illness:",
    "  Here to follow up on thyroid levels. Feels well.",
    "Past Medical History:",
    "  Hypothyroidism",
    "  Seasonal allergies",
    "  Past medical history were reviewed and updated.",
    "  Childhood illnesses:",
    "Past Surgical History:",
    "  Appendectomy",
    "Family History:",
    "Mother",
    "  Osteoporosis",
    "  Hypertension",
    "Godparent",
    "  Gout",
    "Brother",
    "",
    "Social History:",
    "  Never smoked",
    "  Drinks two cups of coffee a day",
    "Review of Systems:",
    "  Negative except as noted above.",
    "Vital Signs:",
    "  Height: 64 in",
    "  Weight: 150 lbs",
    "  BMI: 22.1 kg/m2",
    "  Pulse rate: 72 /minute",
    "  Temperature: 98.6 furlongs",
    "  BP Sitting: 120/80 (right arm)",
    "  BP Standing: 118/76",
    "  BP Lying: not taken",
    "  Glasgow score: 15",
    "  O2 sat: normal",
    "  Taken by the nurse",
    "Allergies: Penicillin",
    "  Sulfa drugs",
    "  NKA to latex",
    "Physical Exam:",
    "  Alert and oriented.",
    "Impression & Recommendations:",
    "Problem # 1: Hypothyroidism, unspecified (ICD10-E03.9)",
    "  Continue calcium and vitamin D.",
    "Problem # 2: Vitamin D deficiency",
    "  25 minutes in encounter",
    "Medication List:",
    "  Vitamin D3 (cholecalciferol) 1000 unit tablet  1 tablet daily",
    "",
    "  Calcium carbonate",
    "Medications:",
    "  Started Vitamin D3 1000 unit tablet",
    "Page 1 of 2",
    *header(),
    "Electronically signed by Alex Rivera MD on 01/15/2025 at 3:15 PM",
    "Page 2 of 2",
]

# A chart note that is not a visit: no encounter, so nothing links to one.
PHONE_BODY = [
    "Social History:",
    "  Former smoker",
    "Vital Signs:",
    "  Weight: 70 kg",
    "Allergies:",
    "  No known drug allergies",
    "Assessment:",
    "Problem # 1: Vitamin D deficiency (ICD-10: E55.9)",
    "Active Medication List:",
    "  Calcium carbonate",
    "Electronically signed by Alex Rivera MD on 01/16/2025",
]

LAB_BODY = [
    "",
    "Date Collected: 01/14/2025 8:25 AM",
    "Tests: (1) Basic Metabolic Panel (80048)",
    "  Sodium              138 mEq/L          136-145",
    "  Potassium       [L] 3.3 mEq/L          3.5-5.0",
    "  Glucose         [H] 112 mg/dL          70-99",
    "  Calcium             9.6 mg/dL          8.6-10.3",
    "Tests: (2) Parathyroid Hormone, Intact (PTH)",
    "  PTH, Intact         45 pg/mL           15-65",
    "  Calcium             9.6 mg/dL          8.6-10.3",
    "Patient Note: Fasting specimen.",
    "  Performed at Example Reference Lab",
]


def lines(kind: str, body: list[str]) -> list[str]:
    return [*header(kind), *body]


def text(kind: str, body: list[str]) -> str:
    return "\n".join(lines(kind, body))


def doc(text_layer: str = "", ocr: list[str] | None = None, name: str = "doc.pdf") -> Document:
    """A PDF Document whose text layer (and OCR passes) are given instead of read."""
    return Document(name, b"%PDF-1.4 synthetic", _text=text_layer, _ocr=ocr)


VISIT = text("Office Visit: Hypothyroidism ( 01/15/2025 )", VISIT_BODY)
PHONE = text("Telephone Note: ( 01/16/2025 )", PHONE_BODY)
LAB = text("Lab Report: Basic Metabolic Panel, PTH ( 01/15/2025 )", LAB_BODY)
