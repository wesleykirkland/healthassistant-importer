"""Makes the fixture documents in tests/data (stored with Git LFS).

Everything in them is made up: Robin T Example, born 07/04/1985, chart 900001,
seen by Sam Okafor DO at Example Family Medicine. No real person, practice, lab or
result. The documents imitate an athenaPractice chart print (a visit note with a text
layer, a lab report as text and as a scan at two resolutions) and one letter no
reader knows (kept as a file only), as a PDF and as a photo-like PNG.

    uv run python tests/data/make_pdfs.py          # rewrite the files
    UPDATE_R2R=1 uv run pytest tests/test_r2r.py   # then rewrite what they read as

The rendering (poppler) differs a little between versions, so the scans are made
once and committed rather than made at test time: the tests then read the same
pixels everywhere.
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import pdfgen  # noqa: E402

PROVIDER = "Sam Okafor DO ( North Clinic )"
PATIENT = "Patient: Robin T Example [900001]"
DOB = "DOB: 07/04/1985"


def header(kind: str) -> list[str]:
    return [PROVIDER, kind, PATIENT, DOB]


VISIT_KIND = "Office Visit: Type 2 diabetes follow-up ( 03/04/2025 )"
VISIT = [
    [
        *header(VISIT_KIND),
        "",
        "History of Present Illness:",
        "  Routine diabetes follow-up. Checks sugars twice a week, mostly 110-140.",
        "Past Medical History:",
        "  Type 2 diabetes mellitus",
        "  Hyperlipidemia",
        "  Past medical history was reviewed and updated.",
        "Past Surgical History:",
        "  Tonsillectomy",
        "  Knee arthroscopy",
        "Family History:",
        "Father",
        "  Type 2 diabetes",
        "  Coronary artery disease",
        "Sister",
        "  Asthma",
        "Social History:",
        "  Former smoker",
        "  Walks 30 minutes most days",
        "Review of Systems:",
        "  No chest pain or shortness of breath. No numbness in the feet.",
        "Vital Signs:",
        "  Height: 66 in",
        "  Weight: 182 lbs",
        "  BMI: 29.4 kg/m2",
        "  Pulse rate: 78 /minute",
        "  Temperature: 98.2 deg F",
        "  BP Sitting: 128/82 (left arm)",
        "Page 1 of 2",
    ],
    [
        *header(VISIT_KIND),
        "Allergies:",
        "  Penicillin",
        "Physical Exam:",
        "  Well appearing. Feet: normal monofilament sensation, no ulcers.",
        "Impression & Recommendations:",
        "Problem # 1: Type 2 diabetes mellitus without complications (ICD10-E11.9)",
        "  A1c reviewed. Continue metformin. Recheck in three months.",
        "Problem # 2: Hyperlipidemia, unspecified (ICD10-E78.5)",
        "  Continue atorvastatin.",
        "  20 minutes in encounter",
        "Medication List:",
        "  metformin 500 mg tablet (metformin)  1 tablet by mouth twice a day",
        "  atorvastatin 20 mg tablet (atorvastatin)  1 tablet by mouth at bedtime",
        "Medications:",
        "  Refilled metformin 500 mg tablet",
        "Electronically signed by Sam Okafor DO on 03/04/2025 at 10:40 AM",
        "Page 2 of 2",
    ],
]

LAB_KIND = "Lab Report: Lipid Panel, A1c, CBC, TSH ( 03/04/2025 )"
LAB = [
    [
        *header(LAB_KIND),
        "",
        "Date Collected: 03/03/2025 7:50 AM",
        "Tests: (1) Lipid Panel (80061)",
        "  Cholesterol          [H] 212 mg/dL          <200",
        "  Triglycerides        [H] 168 mg/dL          <150",
        "  HDL Cholesterol          46 mg/dL           >39",
        "  LDL Calc             [H] 132 mg/dL          <100",
        "Tests: (2) Hemoglobin A1c (83036)",
        "  Hemoglobin A1c       [H] 7.2 %              4.0-5.6",
        "Tests: (3) CBC (85027)",
        "  WBC                      6.8 K/uL           4.0-10.5",
        "  Hemoglobin               14.6 g/dL          13.0-17.0",
        "  Hematocrit               43.9 %             39.0-50.0",
        "  Platelets                251 K/uL           150-400",
        "Tests: (4) TSH (84443)",
        "  TSH                      2.140 uIU/mL       0.450-4.500",
        "Patient Note: Fasting specimen.",
        "  Performed at Example Regional Lab",
    ]
]

LETTER = [
    [
        "Example Family Medicine",
        "100 Main Street, Springfield",
        "",
        "March 10, 2025",
        "",
        "To whom it may concern:",
        "Robin T Example was seen in our office on March 4, 2025 and may return",
        "to work without restrictions.",
        "",
        "Sam Okafor DO",
    ]
]


def main() -> None:
    files = {
        "athena-visit.pdf": pdfgen.text_pdf(VISIT),
        "athena-labs-text.pdf": pdfgen.text_pdf(LAB),
        # A scan as a copier makes it, and as a portal's low-resolution print.
        "athena-labs-scan.pdf": pdfgen.image_pdf(LAB, dpi=300),
        "athena-labs-scan-lowres.pdf": pdfgen.image_pdf(LAB, dpi=150),
        "letter.pdf": pdfgen.text_pdf(LETTER, font="Helvetica", size=11),
        "letter-photo.png": pdfgen.png(LETTER[0]),
    }
    for name, data in files.items():
        (HERE / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes")


if __name__ == "__main__":
    main()
