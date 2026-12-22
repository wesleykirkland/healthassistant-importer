"""The athenaPractice reader: chart notes and lab reports (synthetic documents)."""

from __future__ import annotations

import base64

import pdfgen
import pytest
import samples

from ha_importer.config import Settings, Source
from ha_importer.document import Document
from ha_importer.ids import record_id
from ha_importer.model import Extraction
from ha_importer.readers.athenapractice import AthenaPractice, body, header, sections, tidy

READER = AthenaPractice()


def _read(doc: Document, settings: Settings, source: Source) -> Extraction:
    assert READER.matches(doc)
    return READER.read(doc, source, settings)


def _by(extraction: Extraction, section: str) -> list:
    return [i for i in extraction.items if i.section == section]


def test_header() -> None:
    assert header("Alex Rivera MD ( Main Office )\nPatient: x [1]") is None
    head = header("\n".join(["  1 of 3", "", *samples.header(), "Body"]))
    assert head is not None
    assert (head.provider, head.location) == ("Alex Rivera MD", "Main Office")
    assert (head.kind, head.title, head.date) == ("Office Visit", "Hypothyroidism", "2025-01-15")
    assert (head.patient, head.chart, head.dob) == ("Jane Q Sample", "123456", "1990-01-02")
    assert head.lines == tuple(samples.header())
    # A title that ends in a dot, and one that is empty.
    assert header(samples.text("Office Visit: Follow up. ( 01/15/2025 )", [])).title == (
        "Follow up"
    )
    assert header(samples.text("Office Visit: ( 01/15/2025 )", [])).title == ""
    # Spaces and tabs around every part.
    spaced = header(
        "\n".join(
            [
                "  Alex Rivera MD \t (  Main Office\t)  ",
                "Office Visit: Hypothyroidism ( 01/15/2025 )",
                "  Patient: \t Jane Q Sample   [123456]  ",
                "DOB: 01/02/1990",
            ]
        )
    )
    assert spaced is not None
    assert (spaced.provider, spaced.location) == ("Alex Rivera MD", "Main Office")
    assert (spaced.patient, spaced.chart) == ("Jane Q Sample", "123456")


def test_body_drops_the_repeated_header_and_page_numbers() -> None:
    head = header(samples.VISIT)
    lines = body(samples.VISIT, head)
    assert not any(line.strip() in head.lines for line in lines)
    assert not any(line.strip().startswith("Page ") for line in lines)
    assert tidy(["", "a", "", " ", "", "b", ""]) == "a\n\nb"


def test_sections() -> None:
    parts = sections(
        [
            "intro",
            "  Vital Signs:",  # indented: not a heading
            "Allergies: Penicillin",
            "Plan:",
            "  rest",
            "Electronically signed by Alex Rivera MD on 01/15/2025",
        ]
    )
    assert parts == {
        "preamble": ["intro", "  Vital Signs:"],
        "allergies": ["Allergies: Penicillin"],
        "assessment": ["  rest"],
        "signature": ["Electronically signed by Alex Rivera MD on 01/15/2025"],
    }


def test_not_an_athenapractice_document(settings: Settings, source: Source) -> None:
    doc = samples.doc("Just some letter\nwith no header at all\n" * 3)
    assert not READER.matches(doc)
    with pytest.raises(ValueError, match="not an athenaPractice chart document"):
        READER.read(doc, source, settings)


def test_an_office_visit(settings: Settings, source: Source) -> None:
    ex = _read(samples.doc(samples.VISIT, name="visit.pdf"), settings, source)
    assert (ex.reader, ex.kind, ex.title, ex.date) == (
        "athenaPractice chart document",
        "Office Visit",
        "Hypothyroidism",
        "2025-01-15",
    )
    assert ex.source_key == "ha-importer:endo"
    assert (ex.patient.name, ex.patient.birth_date, ex.patient.chart_number) == (
        "Jane Q Sample",
        "1990-01-02",
        "123456",
    )
    assert ex.how_read == "text layer"
    assert not ex.file_only

    org, doctor = _by(ex, "Provider")
    assert org.resource == {
        "resourceType": "Organization",
        "id": record_id("organization"),
        "name": "Example Endocrinology",
        "alias": ["Main Office"],
    }
    assert doctor.resource["name"][0]["family"] == "Rivera"
    assert doctor.resource["id"] == record_id("practitioner", "Alex Rivera")

    (visit,) = _by(ex, "Visit")
    enc = visit.resource
    assert visit.label == "Office Visit: Hypothyroidism"
    assert visit.value == "2025-01-15 · Alex Rivera MD · Example Endocrinology"
    assert enc["reasonCode"] == [{"text": "Hypothyroidism"}]
    assert enc["length"]["value"] == 25
    assert enc["serviceProvider"] == {
        "reference": f"Organization/{org.resource['id']}",
        "display": "Example Endocrinology",
    }
    enc_ref = {"reference": f"Encounter/{enc['id']}"}

    first, second = _by(ex, "Assessment")
    assert first.value == "Hypothyroidism, unspecified (E03.9)"
    assert first.resource["code"]["coding"][0]["code"] == "E03.9"
    assert first.resource["encounter"] == enc_ref
    assert first.source == "Problem # 1: Hypothyroidism, unspecified (ICD10-E03.9)"
    assert second.resource["code"] == {"text": "Vitamin D deficiency"}

    assert [i.value for i in _by(ex, "Past medical history")] == [
        "Hypothyroidism",
        "Seasonal allergies",
    ]
    (surgery,) = _by(ex, "Past surgical history")
    assert surgery.resource["resourceType"] == "Procedure"
    assert surgery.value == "Appendectomy"

    family = {i.label: i for i in _by(ex, "Family history")}
    assert list(family) == ["Mother", "Godparent", "Brother"]
    assert family["Mother"].value == "Osteoporosis, Hypertension"
    assert family["Mother"].resource["relationship"]["coding"][0]["code"] == "MTH"
    assert family["Godparent"].resource["relationship"] == {"text": "Godparent"}
    assert family["Brother"].value == "(none listed)"
    assert "condition" not in family["Brother"].resource

    (smoking,) = _by(ex, "Social history")
    assert smoking.value == "Never smoker"
    assert smoking.resource["valueCodeableConcept"]["coding"][0]["code"] == "266919005"
    assert smoking.resource["encounter"] == enc_ref

    vitals = [(i.label, i.value) for i in _by(ex, "Vital signs")]
    assert vitals == [
        ("Body height", "64 in"),
        ("Body weight", "150 lb"),
        ("Body mass index", "22.1 kg/m2"),
        ("Heart rate", "72 /min"),
        ("Body temperature", "98.6 furlongs"),
        ("Blood pressure", "120/80 mmHg (BP Sitting, right arm)"),
        ("Blood pressure", "118/76 mmHg"),
    ]
    temp = _by(ex, "Vital signs")[4]
    assert temp.issues[0].message == "unit 'furlongs' not recognised: kept as printed"
    assert temp.resource["valueQuantity"] == {"value": 98.6, "unit": "furlongs"}
    sitting = _by(ex, "Vital signs")[5].resource
    assert sitting["bodySite"] == {"text": "right arm"}
    assert [c["valueQuantity"]["value"] for c in sitting["component"]] == [120, 80]
    assert sitting["encounter"] == enc_ref

    assert [i.value for i in _by(ex, "Allergies")] == ["Penicillin", "Sulfa drugs"]

    meds = _by(ex, "Active medications")
    assert [(m.label, m.value) for m in meds] == [
        ("Vitamin D3 (cholecalciferol)", "1000 unit tablet  1 tablet daily"),
        ("Calcium carbonate", "(no directions)"),
    ]
    assert meds[0].resource["dosage"] == [{"text": "1000 unit tablet  1 tablet daily"}]
    assert "dosage" not in meds[1].resource
    assert meds[0].resource["context"] == enc_ref

    (note,) = _by(ex, "Note")
    assert note.value.endswith("characters, kept on the visit's notes")
    text = base64.b64decode(note.resource["content"][0]["attachment"]["data"]).decode()
    assert text.startswith("History of Present Illness:")
    assert "Page 1 of 2" not in text
    assert note.resource["date"] == "2025-01-15T15:15:00-05:00"
    assert note.resource["context"] == {"encounter": [enc_ref]}

    (original,) = _by(ex, "Original document")
    assert original.label == "visit.pdf"
    assert original.value == "application/pdf, 1 KB"
    assert original.resource["type"] == {"text": "Office Visit: Hypothyroidism"}
    assert original.resource["context"] == {"encounter": [enc_ref]}

    assert [(s.section, s.text) for s in ex.skipped] == [
        ("Social history", "Drinks two cups of coffee a day"),
        ("History of present illness", ""),
        ("Review of systems", ""),
        ("Physical exam", ""),
        ("Assessment and plan", ""),
        ("Medication changes", ""),
    ]


def test_medication_and_vital_lines(settings: Settings, source: Source) -> None:
    """Where a drug's name ends, and labels and values with spaces and tabs around them."""
    body = [
        "Vital Signs:",
        "  Heart rate\t: 72 /min  ",
        "  BP Sitting :  120/80 (left arm)  ",
        "Medication List:",
        # The first parenthesis with directions after it ends the name.
        "  Levothyroxine (Synthroid)(brand) 50 mcg daily",
        "  Iron (ferrous sulfate)",
        "  Fish oil (omega-3)\t1 capsule\t",
        "  (OTC) Zinc (gluconate) 50 mg  ",
        # Indented, the parenthesis may open the line; at the margin it may not.
        "  (OTC) fish oil 1 capsule",
        "(Rx) Aspirin 81 mg",
    ]
    ex = _read(samples.doc(samples.text("Telephone Note: ( 01/16/2025 )", body)), settings, source)
    assert [(i.label, i.value) for i in _by(ex, "Vital signs")] == [
        ("Heart rate", "72 /min"),
        ("Blood pressure", "120/80 mmHg (BP Sitting, left arm)"),
    ]
    assert [(i.label, i.value) for i in _by(ex, "Active medications")] == [
        ("Levothyroxine (Synthroid)(brand)", "50 mcg daily"),
        ("Iron (ferrous sulfate)", "(no directions)"),
        ("Fish oil (omega-3)", "1 capsule"),
        ("(OTC) Zinc (gluconate)", "50 mg"),
        ("(OTC)", "fish oil 1 capsule"),
        ("(Rx) Aspirin 81 mg", "(no directions)"),
    ]


def test_a_note_that_is_not_a_visit(settings: Settings, source: Source) -> None:
    ex = _read(samples.doc(samples.PHONE), settings, source)
    assert (ex.kind, ex.title) == ("Telephone Note", "")
    assert not _by(ex, "Visit")
    for item in ex.items:
        assert "encounter" not in item.resource
        assert "context" not in item.resource
    assert [i.value for i in _by(ex, "Assessment")] == ["Vitamin D deficiency (E55.9)"]
    assert _by(ex, "Social history")[0].value == "Ex-smoker"
    assert _by(ex, "Vital signs")[0].value == "70 kg"
    assert _by(ex, "Active medications")[0].label == "Calcium carbonate"
    (note,) = _by(ex, "Note")
    assert note.value.endswith("kept as a note")
    assert note.resource["type"] == {"text": "Telephone Note (note)"}
    # Signed without a time: the note is dated by the document.
    assert note.resource["date"] == "2025-01-16T00:00:00Z"
    assert _by(ex, "Original document")[0].resource["type"] == {"text": "Telephone Note"}
    assert [(s.section, s.reason) for s in ex.skipped] == [
        ("Allergies", "no known allergies: nothing to record"),
        ("Assessment and plan", "diagnoses are records; the plan is in the note"),
    ]


def test_a_bare_visit(settings: Settings, source: Source) -> None:
    ex = _read(
        samples.doc(samples.text("Office Visit: ( 01/15/2025 )", ["Seen."])), settings, source
    )
    (visit,) = _by(ex, "Visit")
    assert visit.label == "Office Visit"
    assert "reasonCode" not in visit.resource
    assert "length" not in visit.resource
    assert _by(ex, "Note")[0].resource["date"] == "2025-01-15T00:00:00Z"
    assert ex.skipped == []


def test_a_lab_report_from_its_text_layer(settings: Settings, source: Source) -> None:
    ex = _read(samples.doc(samples.LAB, name="labs.pdf"), settings, source)
    assert (ex.kind, ex.title, ex.how_read) == (
        "Lab report",
        "Basic Metabolic Panel, PTH",
        "text layer",
    )
    results = [i for i in ex.items if i.section.startswith("Lab results")]
    assert [(i.label, i.value) for i in results] == [
        ("Sodium", "138 mEq/L · range 136-145"),
        ("Potassium", "3.3 mEq/L · low · range 3.5-5.0"),
        ("Glucose", "112 mg/dL · high · range 70-99"),
        ("Calcium", "9.6 mg/dL · range 8.6-10.3"),
        ("Parathyroid hormone, intact", "45 pg/mL · range 15-65"),
    ]
    assert all(not i.issues for i in results)
    when = "2025-01-14T08:25:00-05:00"
    assert results[0].resource["effectiveDateTime"] == when
    assert results[0].resource["note"] == [{"text": "Fasting specimen."}]
    bmp, pth = _by(ex, "Lab reports")
    assert (bmp.label, bmp.value, pth.label, pth.value) == (
        "Basic Metabolic Panel",
        "4 results",
        "Parathyroid Hormone, Intact",
        "2 results",
    )
    # Calcium, printed in both panels, is one reading both reports point at.
    calcium = f"Observation/{results[3].resource['id']}"
    assert calcium in [r["reference"] for r in pth.resource["result"]]
    assert pth.resource["conclusion"] == "Fasting specimen.; Performed at Example Reference Lab"
    assert pth.resource["issued"] == when
    assert [s.reason for s in ex.skipped] == [
        "Calcium 9.6 is the same result as in Basic Metabolic Panel: imported once"
    ]
    (original,) = _by(ex, "Original document")
    assert "context" not in original.resource
    assert original.resource["type"] == {"text": "Lab Report: Basic Metabolic Panel, PTH"}


def test_a_lab_report_read_by_ocr(settings: Settings, source: Source) -> None:
    """Three hand-written OCR passes (no tesseract): a date with no time, one misread."""
    body = [
        "Collection Date: 01/14/2025",
        "Sodium        138 mEq/L     136-145",
        "Potassium     4.1 mEq/L     3.5-5.0",
    ]
    passes = [samples.text("Lab Report: Chemistry ( 01/15/2025 )", body) for _ in range(3)]
    passes[0] = passes[0].replace("4.1", "4.7")
    ex = _read(samples.doc("", passes), settings, source)
    assert ex.how_read == "OCR, 3 passes compared"
    sodium, potassium = (i for i in ex.items if i.section == "Lab results: Results")
    assert sodium.resource["effectiveDateTime"] == "2025-01-14"
    assert "issued" not in sodium.resource
    assert potassium.value.startswith("4.1 mEq/L")
    assert potassium.meta["read_as"] == ["4.1", "4.7"]
    (report,) = _by(ex, "Lab reports")
    assert "conclusion" not in report.resource
    assert "issued" not in report.resource


def test_ocr_passes_that_misread_a_panel_agree_on_it(settings: Settings, source: Source) -> None:
    """One pass reads "(2)" as "(8)", two read "A1c" as "Aic" (the last one among them):
    still two panels, each named as most passes read it, every result agreed."""
    body = [
        "Collection Date: 03/03/2025",
        "Tests: (1) Lipid Panel (80061)",
        "  Triglycerides       120 mg/dL          <150",
        "Tests: (2) Hemoglobin A1c (83036)",
        "  Hemoglobin A1c  [H] 6.1 %              4.0-5.6",
    ]
    clean = samples.text("Lab Report: Lipid Panel, A1c ( 03/04/2025 )", body)
    passes = [
        clean,
        clean.replace("Tests: (2)", "Tests: (8)"),
        clean.replace("A1c (", "Aic ("),
        clean,
        clean.replace("A1c (", "Aic ("),
    ]
    ex = _read(samples.doc("", passes), settings, source)
    results = [i for i in ex.items if i.section.startswith("Lab results")]
    assert [(i.section, i.label, i.blocked) for i in results] == [
        ("Lab results: Lipid Panel", "Triglycerides", False),
        ("Lab results: Hemoglobin A1c", "Hemoglobin A1c", False),
    ]
    assert [(i.label, i.value) for i in _by(ex, "Lab reports")] == [
        ("Lipid Panel", "1 results"),
        ("Hemoglobin A1c", "1 results"),
    ]


def test_a_lab_report_with_no_results(settings: Settings, source: Source) -> None:
    ex = _read(
        samples.doc(samples.text("Lab Report: ( 01/15/2025 )", ["Specimen lost."] * 4)),
        settings,
        source,
    )
    assert [i.section for i in ex.items] == ["Original document"]
    assert ex.items[0].resource["type"] == {"text": "Lab Report"}
    assert [(s.section, s.reason) for s in ex.skipped] == [
        ("Results", "no results lines found in this report")
    ]


def test_a_lab_report_with_an_unreadable_time_is_dated_by_its_day(
    settings: Settings, source: Source
) -> None:
    body = ["Date Collected: 01/14/2025 25:99", "Sodium        138 mEq/L     136-145"]
    ex = _read(
        samples.doc(samples.text("Lab Report: Chemistry ( 01/15/2025 )", body)), settings, source
    )
    assert ex.items[0].resource["effectiveDateTime"] == "2025-01-14"


def test_a_lab_report_without_a_collection_date_is_dated_by_the_document(
    settings: Settings, source: Source
) -> None:
    body = ["Sodium        138 mEq/L     136-145"]
    ex = _read(
        samples.doc(samples.text("Lab Report: Chemistry ( 01/15/2025 )", body)), settings, source
    )
    assert ex.items[0].resource["effectiveDateTime"] == "2025-01-15"


def test_a_real_text_pdf(settings: Settings, source: Source) -> None:
    """The visit as a PDF with a text layer, read back by pdftotext."""
    pages = [samples.lines("Office Visit: Hypothyroidism ( 01/15/2025 )", samples.VISIT_BODY)]
    doc = Document("visit.pdf", pdfgen.text_pdf(pages))
    ex = _read(doc, settings, source)
    assert ex.how_read == "text layer"
    assert len(_by(ex, "Vital signs")) == 7
    assert [i.label for i in _by(ex, "Family history")] == ["Mother", "Godparent", "Brother"]
    assert len(_by(ex, "Active medications")) == 2


def test_a_real_scanned_lab_report(settings: Settings, source: Source) -> None:
    """The lab report as an image-only PDF: six real OCR passes that agree."""
    pages = [samples.lines("Lab Report: Basic Metabolic Panel ( 01/15/2025 )", samples.LAB_BODY)]
    doc = Document("scan.pdf", pdfgen.image_pdf(pages))
    ex = _read(doc, settings, source)
    assert ex.how_read == "OCR, 6 passes compared"
    assert ex.patient.chart_number == "123456"
    results = [i for i in ex.items if i.section.startswith("Lab results")]
    assert [(i.label, i.value) for i in results][:3] == [
        ("Sodium", "138 mEq/L · range 136-145"),
        ("Potassium", "3.3 mEq/L · low · range 3.5-5.0"),
        ("Glucose", "112 mg/dL · high · range 70-99"),
    ]
    assert not any(i.blocked for i in results)


def test_corrected_calcium_gets_its_loinc_code(settings: Settings, source: Source) -> None:
    """A CMP's corrected calcium, printed as athenaPractice prints it: coded 46099-8,
    so Health Assistant files it under that code, not a new uncoded biomarker."""
    lab = samples.text(
        "Lab Report: CMP ( 01/15/2025 )",
        [
            "",
            "Date Collected: 01/14/2025 8:25 AM",
            "Tests: (1) CMP",
            "  Calcium                 8.9 mg/dL          8.6-10.3",
            "  Corrected Calcium           [L] 8.3 mg/dl                  8.4-10.2",
        ],
    )
    ex = _read(samples.doc(lab, name="cmp.pdf"), settings, source)
    results = {i.label: i for i in ex.items if i.section.startswith("Lab results")}
    corrected = results["Calcium, corrected for albumin"]
    assert corrected.value == "8.3 mg/dL · low · range 8.4-10.2"
    code = corrected.resource["code"]
    assert code["coding"][0] == {
        "system": "http://loinc.org",
        "code": "46099-8",
        "display": "Calcium, corrected for albumin",
    }
    assert corrected.resource["referenceRange"][0]["low"]["value"] == 8.4
    assert results["Calcium"].resource["code"]["coding"][0]["code"] == "17861-6"
