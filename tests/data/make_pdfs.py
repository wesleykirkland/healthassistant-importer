"""Makes the fixture documents in tests/data (stored with Git LFS).

Everything in them is made up: Robin T Example, born 07/04/1985, chart 900001,
seen by Sam Okafor DO at Example Family Medicine. No real person, practice, lab or
result. The documents imitate an athenaPractice chart print (a visit note with a text
layer, a lab report as text and as a scan at two resolutions), a patient portal's
printed test results (cards, as text and as a scan), two reference labs' reports (a
scan and a text layer), and one letter no reader knows (kept as a file only), as a
PDF and as a photo-like PNG.

    uv run python tests/data/make_pdfs.py                  # rewrite every file
    uv run python tests/data/make_pdfs.py portal-cbc.pdf   # or only those named
    UPDATE_R2R=1 uv run pytest tests/test_r2r.py           # then what they read as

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

# A test result as a patient portal prints it from the browser (the layout of
# athenahealth's portal): the browser's header and footer on every page, a card per
# result, a sidebar beside the first card, a button the print keeps, and a card
# split across the page break.
PORTAL_HEAD = (
    "Test Results - EXAMPLE FAMILY MEDICINE"
    "                         https://portal.example.test/test-results#/detail/X1"
)
PORTAL_SIDEBAR = "                                        "


def portal_foot(page: int, pages: int) -> str:
    return f"{page} of {pages}                                                03/10/25, 9:00 AM"


def card(name: str, status: str, low: str, high: str, value: str) -> list[str]:
    return [
        name,
        f"  {status}",
        f"Expected range: {low}-{high}",
        f"            {value}",
        f"      {low}             {high}",
        "",
    ]


PORTAL_CBC = [
    [
        PORTAL_HEAD,
        "CBC w/ auto diff",
        "Ordered by Sam Okafor, DO",
        "March 3, 2025",
        "View results over time",
        f"{PORTAL_SIDEBAR}Message your provider if you have",
        f"{PORTAL_SIDEBAR}questions about your test results.",
        *card("WBC.", "Normal", "3.8", "11.0", "6.4 K/uL"),
        *card("ne%.", "Normal", "43.9", "78.2", "58.0 %"),
        *card("ly#.", "High", "0.4", "4.8", "5.2 K/uL"),
        "HGB.",
        f"  Normal{PORTAL_SIDEBAR}Ask AI",
        "Expected range: 13.5-17.1",
        portal_foot(1, 2),
    ],
    [
        PORTAL_HEAD,
        "            14.8 g/dL",
        "      13.5            17.1",
        "",
        *card("plt.", "Low", "140", "400", "128 K/uL"),
        "ba#.",
        "  Normal",
        "Expected range: 0.0-0.2",
        "            0.0",
        f"{PORTAL_SIDEBAR}Ask AI",
        portal_foot(2, 2),
    ],
]

# One result, with the sidebar falling between its name and its card and the lab's
# comment under it.
PORTAL_SINGLE = [
    [
        PORTAL_HEAD,
        "testosterone, total, serum",
        "Ordered by Sam Okafor, DO",
        "March 3, 2025",
        "View results over time",
        f"{PORTAL_SIDEBAR}Message your",
        f"testost{PORTAL_SIDEBAR}questions about",
        "  Normal",
        f"{PORTAL_SIDEBAR}your test results.",
        "Expected range: 264-916",
        "            512 NG/dL",
        "",
        "      264             916",
        "This result is from an immunoassay and is made up",
        "for a test. A result near the low end of the range",
        "should be repeated on a morning sample.",
        "",
        "",
        f"{PORTAL_SIDEBAR}Ask AI",
        portal_foot(1, 1),
    ]
]

# A reference lab's own report, scanned: labelled fields in columns, then a results
# line per test with in-range and out-of-range columns and the lab's code last.
REFERENCE_LAB = [
    [
        "EXAMPLE REFERENCE LABORATORY                              Report Status: Final",
        "Patient: EXAMPLE, ROBIN T        DOB: 07/04/1985         Patient ID: 900001",
        "Collected: 03/03/2025 / 07:50    Received: 03/03/2025    Reported: 03/04/2025",
        "Ordering Physician: SAM OKAFOR DO",
        "",
        "Test Name                   In Range    Out Of Range    Reference Range     Lab",
        "LIPID PANEL",
        "  CHOLESTEROL, TOTAL                    212 H           <200 mg/dL          EX",
        "  HDL CHOLESTEROL           52                          > OR = 40 mg/dL     EX",
        "  TRIGLYCERIDES             98                          <150 mg/dL          EX",
        "GLUCOSE                     89                          65-99 mg/dL         EX",
        "SODIUM                      140                         135-146 mmol/L      EX",
        "TSH                         1.84                        0.40-4.50 mIU/L     EX",
        "VITAMIN D,25-OH,TOTAL,IA                24 L            30-100 ng/mL        EX",
    ]
]

# Another reference lab's layout, as text: a footnote code after each name, a flag in
# words, a previous result and its date before the unit.
REFERENCE_LAB_2 = [
    [
        "Patient Report                                       Example Reference Laboratory",
        "Patient Name: Example, Robin T     Patient ID: 900001     DOB: 07/04/1985",
        "Date Collected: 03/03/2025 07:50   Date Received: 03/03/2025   Date Reported: 03/04/2025",
        "Ordering Physician: Sam Okafor DO",
        "",
        "Test                 Current Result and Flag   Previous Result and Date   Units      "
        "Reference Interval",
        "CBC With Differential/Platelet",
        "WBC 01               6.1                       5.8   02/01/2024           x10E3/uL   "
        "3.4-10.8",
        "RBC 01               4.71                                                 x10E6/uL   "
        "4.14-5.80",
        "Hemoglobin 01        14.2                                                 g/dL       "
        "13.0-17.7",
        "Platelets 01         248                                                  x10E3/uL   "
        "150-450",
        "Hemoglobin A1c 01    5.9  High                 5.6   02/01/2024           %          "
        "4.8-5.6",
        "",
        "01  EX  Example Reference Laboratory, 1 Example Way, Springfield",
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


def main(names: list[str]) -> None:
    files = {
        "athena-visit.pdf": pdfgen.text_pdf(VISIT),
        "athena-labs-text.pdf": pdfgen.text_pdf(LAB),
        # A scan as a copier makes it, and as a portal's low-resolution print.
        "athena-labs-scan.pdf": pdfgen.image_pdf(LAB, dpi=300),
        "athena-labs-scan-lowres.pdf": pdfgen.image_pdf(LAB, dpi=150),
        "portal-cbc.pdf": pdfgen.text_pdf(PORTAL_CBC, font="Helvetica", size=11),
        "portal-cbc-scan.pdf": pdfgen.image_pdf(PORTAL_CBC, dpi=200),
        "portal-single.pdf": pdfgen.text_pdf(PORTAL_SINGLE, font="Helvetica", size=11),
        "reference-lab-scan.pdf": pdfgen.image_pdf(REFERENCE_LAB, dpi=300, size=9),
        "reference-lab-text.pdf": pdfgen.text_pdf(REFERENCE_LAB_2),
        "letter.pdf": pdfgen.text_pdf(LETTER, font="Helvetica", size=11),
        "letter-photo.png": pdfgen.png(LETTER[0]),
    }
    unknown = set(names) - set(files)
    if unknown:
        raise SystemExit(f"no such fixture: {', '.join(sorted(unknown))}")
    for name, data in files.items():
        if names and name not in names:
            continue
        (HERE / name).write_bytes(data)
        print(f"{name}: {len(data)} bytes")


if __name__ == "__main__":
    main(sys.argv[1:])
