"""The lab report readers: any layout, and athenahealth's patient portal (made-up reports).

Robin T Example, Sam Okafor DO and Example Reference Laboratory are fictional; every
value is made up.
"""

from __future__ import annotations

import json

import pdfgen
import pytest
import samples

from ha_importer import readers
from ha_importer.config import Settings, Source
from ha_importer.document import Document
from ha_importer.ids import record_id
from ha_importer.model import Extraction
from ha_importer.readers.lab_report import (
    FIRST_DATE,
    NO_DATE,
    RESULTED,
    AthenaPortal,
    LabReport,
    portal_heading,
)

GENERIC = LabReport()
PORTAL = AthenaPortal()

HEAD = [
    "EXAMPLE REFERENCE LABORATORY",
    "Patient: EXAMPLE, ROBIN T        DOB: 07/04/1985         Patient ID: 900001",
    "Ordering Physician: SAM OKAFOR DO",
]
RESULTS = [
    "GLUCOSE                     89                          65-99 mg/dL         EX",
    "CHOLESTEROL, TOTAL                      212 H           <200 mg/dL          EX",
]
COLLECTED = "Collected: 03/03/2025 07:50    Reported: 03/04/2025"


def _text(*lines: str) -> str:
    return "\n".join(lines)


def _read(reader: LabReport, doc: Document, settings: Settings, source: Source) -> Extraction:
    assert reader.matches(doc)
    return reader.read(doc, source, settings)


def _issues(extraction: Extraction, section: str) -> list[list[tuple[str, str]]]:
    return [
        [(i.level, i.message) for i in item.issues]
        for item in extraction.items
        if item.section == section
    ]


def test_a_lab_report_of_any_layout(settings: Settings, source: Source) -> None:
    doc = samples.doc(_text(*HEAD, COLLECTED, *RESULTS))
    found = _read(GENERIC, doc, settings, source)
    assert (found.reader, found.kind, found.title, found.date) == (
        "lab report (any layout)",
        "Lab report",
        "",
        "2025-03-03",
    )
    assert found.how_read == "text layer"
    assert (found.patient.name, found.patient.birth_date, found.patient.chart_number) == (
        "EXAMPLE, ROBIN T",
        "1985-07-04",
        "900001",
    )
    when = "2025-03-03T07:50:00-05:00"
    glucose, cholesterol, report, file = found.items
    assert glucose.resource["id"] == record_id("900001", "lab", when, "Lab results", "glucose#1")
    assert glucose.resource["effectiveDateTime"] == when
    assert (cholesterol.label, cholesterol.value) == (
        "Cholesterol, total",
        "212 mg/dL · high · range <200 mg/dL",
    )
    assert (glucose.section, report.label) == ("Lab results: Lab results", "Lab results")
    # A panel with no name of its own is told apart by what is in it.
    keys = ["cholesterol#1", "glucose#1"]
    assert report.resource["id"] == record_id("900001", "lab-panel", when, "Lab results", *keys)
    assert report.issues == []
    assert file.resource["id"] == record_id("900001", "file", "2025-03-03", "Lab report", *keys)
    assert file.resource["type"] == {"text": "Lab report"}
    assert [(s.section, s.text) for s in found.skipped] == [("Ordered by", "SAM OKAFOR DO")]


def test_panels_name_the_report(settings: Settings, source: Source) -> None:
    doc = samples.doc(
        _text(
            "Collected 03/03/2025",
            "Tests: (1) Lipid Panel",
            "Cholesterol   212 mg/dL   <200",
            "Tests: (2) Glucose",
            "Glucose   89 mg/dL   65-99",
            "Patient Note: Fasting.",
            "Performed at Example Reference Laboratory",
        )
    )
    found = _read(GENERIC, doc, settings, source)
    assert found.title == "Lipid Panel, Glucose"
    assert found.patient.birth_date == ""
    reports = [i for i in found.items if i.section == "Lab reports"]
    assert [r.label for r in reports] == ["Lipid Panel", "Glucose"]
    assert reports[0].resource["id"] == record_id("", "lab-panel", "2025-03-03", "Lipid Panel")
    assert reports[0].resource["conclusion"] == (
        "Fasting.; Performed at Example Reference Laboratory"
    )
    assert found.items[0].resource["note"] == [{"text": "Fasting."}]
    assert found.skipped == []


@pytest.mark.parametrize(
    ("dates", "when", "issue"),
    [
        (["Reported: 03/04/2025"], "2025-03-04", [("info", RESULTED)]),
        (["Printed March 5, 2025"], "2025-03-05", [("warning", FIRST_DATE)]),
    ],
)
def test_dated_without_a_collection_date(
    dates: list[str], when: str, issue: list, settings: Settings, source: Source
) -> None:
    found = _read(GENERIC, samples.doc(_text(*dates, *RESULTS)), settings, source)
    assert found.items[0].resource["effectiveDateTime"] == when
    assert _issues(found, "Lab reports") == [issue]
    assert _issues(found, "Lab results: Lab results") == [[], []]


def test_a_report_with_no_date_is_held_back(settings: Settings, source: Source) -> None:
    found = _read(GENERIC, samples.doc(_text(*RESULTS)), settings, source)
    assert found.date == ""
    held = [i for i in found.items if i.section != "Original document"]
    assert [(i.blocked, i.correctable) for i in held] == [(True, False)] * 3
    assert all(("error", NO_DATE) in [(x.level, x.message) for x in i.issues] for i in held)
    assert "effectiveDateTime" not in held[0].resource
    assert "effectiveDateTime" not in held[-1].resource
    file = found.items[-1]
    assert not file.blocked
    assert file.resource["date"].endswith("T00:00:00Z")  # the day it is read


def test_ocr_passes_that_disagree_on_the_date_hold_it_back(
    settings: Settings, source: Source
) -> None:
    passes = [
        _text("Collected: 03/03/2025", *RESULTS),
        _text("Collected: 03/08/2025", *RESULTS),
        _text("Collected: 03/09/2025", *RESULTS),
    ]
    found = _read(GENERIC, samples.doc(ocr=passes), settings, source)
    assert found.how_read == "OCR, 3 passes compared"
    assert found.items[0].blocked
    assert ("error", "OCR passes disagree on the report's date: not imported") in [
        (i.level, i.message) for i in found.items[0].issues
    ]


LETTER = "To whom it may concern: a made-up letter with a text layer."


@pytest.mark.parametrize(
    "doc",
    [
        Document("export.json", json.dumps({"resourceType": "Patient"}).encode()),
        samples.doc(_text(LETTER, "Sodium was fine.", "Weight   180 lbs")),
        # Results, but none plainly a lab's: no test the table knows, or no range or unit.
        samples.doc(_text(LETTER, "Widgetase   12 U/L   1-20", "Sodium   140")),
    ],
)
def test_what_is_not_a_lab_report(doc: Document) -> None:
    assert not GENERIC.matches(doc)
    assert not PORTAL.matches(doc)


PORTAL_PRINT = [
    "Test Results - EXAMPLE CLINIC        https://portal.example.test/results",
    "CBC w/ auto diff",
    "Ordered by Sam Okafor, DO",
    "March 3, 2025",
    "View results over time",
    "WBC.",
    "  Normal",
    "Expected range: 3.8-11.0",
    "            6.4 K/uL",
    "",
    "plt.",
    "  Low",
    "Expected range: 140-400",
    "            128 K/uL",
    "Ask AI",
]


def test_the_athenahealth_portal(settings: Settings, source: Source) -> None:
    found = _read(PORTAL, samples.doc(_text(*PORTAL_PRINT)), settings, source)
    assert (found.reader, found.title, found.date) == (
        "athenahealth patient portal test result",
        "CBC w/ auto diff",
        "2025-03-03",
    )
    wbc, plt, report, _file = found.items
    assert (wbc.section, wbc.label, wbc.value) == (
        "Lab results: CBC w/ auto diff",
        "WBC",
        "6.4 K/uL · range 3.8-11.0",
    )
    assert plt.value == "128 K/uL · low · range 140-400"
    assert wbc.resource["id"] == record_id("", "lab", "2025-03-03", "CBC w/ auto diff", "wbc#1")
    assert report.resource["id"] == record_id("", "lab-panel", "2025-03-03", "CBC w/ auto diff")
    # The portal's own date: no note on how the report was dated.
    assert report.issues == []
    assert [(s.section, s.text) for s in found.skipped] == [("Ordered by", "Sam Okafor, DO")]


def test_the_portal_read_by_ocr(settings: Settings, source: Source) -> None:
    one = _text(*PORTAL_PRINT)
    misread = one.replace("March 3, 2025", "March 8, 2025")
    found = _read(PORTAL, samples.doc(ocr=[one, one, misread]), settings, source)
    assert found.date == "2025-03-03"
    assert not found.items[0].blocked
    # Passes that agree on no date: held back.
    other = one.replace("March 3, 2025", "March 9, 2025")
    found = _read(PORTAL, samples.doc(ocr=[one, misread, other]), settings, source)
    assert found.date == ""
    assert found.items[0].blocked


def test_the_portal_needs_its_heading_and_cards() -> None:
    no_cards = _text(*PORTAL_PRINT).replace("Expected range:", "Range:")
    assert not PORTAL.matches(samples.doc(no_cards))
    no_heading = _text(*PORTAL_PRINT).replace("Ordered by", "Ordered:")
    assert not PORTAL.matches(samples.doc(no_heading))
    # The generic reader still reads it: its cards are plainly results.
    assert GENERIC.matches(samples.doc(no_heading))


@pytest.mark.parametrize(
    ("lines", "heading"),
    [
        (
            ["Lipids", "Ordered by Sam Okafor, DO", "March 3, 2025"],
            ("Lipids", "Sam Okafor, DO", "2025-03-03"),
        ),
        (["Ordered by Sam Okafor, DO", "March 3, 2025"], None),  # no test's name before it
        (["Lipids", "Ordered by Sam Okafor, DO"], None),  # nothing after it
        (["Lipids", "Ordered by Sam Okafor, DO", "View results over time"], None),  # no date
        ([*[f"line {n}" for n in range(15)], "Lipids", "Ordered by X", "March 3, 2025"], None),
    ],
)
def test_portal_heading(lines: list[str], heading: tuple[str, str, str] | None) -> None:
    assert portal_heading(_text(*lines)) == heading


def test_readers_are_tried_in_order(settings: Settings, source: Source) -> None:
    portal = Document("portal.pdf", pdfgen.text_pdf([PORTAL_PRINT]))
    lab = Document("lab.pdf", pdfgen.text_pdf([[*HEAD, COLLECTED, *RESULTS]]))
    athena = samples.doc(samples.LAB)
    assert readers.read(portal, source, settings).reader == AthenaPortal.name
    assert readers.read(lab, source, settings).reader == LabReport.name
    assert readers.read(athena, source, settings).reader == "athenaPractice chart document"


def test_one_test_in_two_panels_is_two_readings(settings: Settings, source: Source) -> None:
    doc = samples.doc(
        _text(
            "Collected 03/03/2025",
            "Tests: (1) Glucose, fasting",
            "Glucose   92 mg/dL   65-99",
            "Tests: (2) Glucose, 2 hours",
            "Glucose   131 mg/dL   65-139",
        )
    )
    found = _read(GENERIC, doc, settings, source)
    fasting, later = (i for i in found.items if i.label == "Glucose")
    assert fasting.resource["id"] != later.resource["id"]
