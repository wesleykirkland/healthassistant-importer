"""The importer image against the pinned Health Assistant (compose.yml), used as a
person uses it: sign in, pick the chart and the provider, upload, check, import.

The documents are synthetic (tests/samples.py), made into PDFs here: a visit note
with a text layer and a lab report that is only a picture, so the image's own
poppler and tesseract read it.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import MANAGER, Stack
from phr_sync.clients import HealthAssistant

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pdfgen
import samples

SOURCE = "example-endo"
VISIT_KIND = "Office Visit: Hypothyroidism ( 01/15/2025 )"
LAB_KIND = "Lab Report: Basic Metabolic Panel, PTH ( 01/15/2025 )"
INCLUDE = re.compile(r'<input type="checkbox" name="include" value="([^"]+)"[^>]*?(checked)?>')


def _files() -> list[tuple[str, tuple[str, bytes, str]]]:
    visit = pdfgen.text_pdf([samples.lines(VISIT_KIND, samples.VISIT_BODY)])
    lab = pdfgen.image_pdf([samples.lines(LAB_KIND, samples.LAB_BODY)])
    return [
        ("files", ("visit.pdf", visit, "application/pdf")),
        ("files", ("labs.pdf", lab, "application/pdf")),
    ]


def _sign_in(browser: httpx.Client) -> None:
    r = browser.post("/login", data={"email": MANAGER[0], "password": MANAGER[1]})
    assert r.status_code == 303, r.text[:2000]


def _read(browser: httpx.Client, patient: str) -> str:
    """Uploads both documents; returns the review page's path."""
    home = browser.get("/")
    assert f'value="{patient}"' in home.text, "the chart is offered"
    r = browser.post("/read", data={"chart_id": patient, "source_id": SOURCE}, files=_files())
    assert r.status_code == 303, r.text[:2000]
    return r.headers["location"]


def _import(browser: httpx.Client, review: str) -> str:
    page = browser.get(review)
    assert page.status_code == 200
    ticked = [m[1] for m in INCLUDE.finditer(page.text) if m[2]]
    assert ticked
    r = browser.post(review, data={"include": ticked, "action": "import"})
    assert r.status_code == 303
    done = browser.get(review).text
    assert "Import failed" not in done, done[-6000:]
    assert done.count("<strong>Imported</strong>") == 2, done[-6000:]
    return done


def _get(ha: HealthAssistant, path: str, **params: Any) -> Any:
    r = ha.http.get(f"/api/v1{path}", params=params)
    assert r.status_code == 200, f"{path}: HTTP {r.status_code}"
    data = r.json()
    return data.get("items", data) if isinstance(data, dict) else data


def _snapshot(ha: HealthAssistant, patient: str) -> dict[str, int]:
    return {
        "visits": len(ha.examinations(patient)),
        "events": len(ha.events(patient)),
        "medications": len(ha.medications(patient)),
        "observations": len(_get(ha, "/observations", patient_id=patient, limit=500)),
        "documents": len(
            [d for d in _get(ha, "/documents", limit=200) if d["patient_id"] == patient]
        ),
    }


@pytest.fixture(scope="module")
def imported(stack: Stack) -> str:
    with httpx.Client(base_url=_base(), timeout=300) as browser:
        _sign_in(browser)
        return _import(browser, _read(browser, stack.patient_id))


def _base() -> str:
    from conftest import IMPORTER_URL

    return IMPORTER_URL


def test_the_review_page_says_what_goes_where(stack: Stack, browser: httpx.Client) -> None:
    _sign_in(browser)
    page = browser.get(_read(browser, stack.patient_id)).text
    for where in ("Visit", "Vital sign (biomarker reading)", "Lab result (biomarker reading)"):
        assert where in page
    # The lab report is a picture: read by the image's tesseract.
    assert "OCR, 6 passes compared" in page
    # Not imported, with the reason.
    assert "no known allergies" not in page or "not imported" in page
    assert "kept in the full text of the note" in page
    # Which biomarker each reading goes to, from Health Assistant's own catalog: the
    # default catalog has glucose (by LOINC), not sodium (the importer creates it, by
    # LOINC's table, before the import), and a coded smoking status fits no biomarker
    # it has or would make: it starts unticked.
    assert "biomarker \u201cFasting Glucose\u201d (in Blood Laboratory)" in page
    assert "new biomarker \u201cSodium\u201d (in Blood Laboratory), created by the importer" in page
    assert "no biomarker in Health Assistant: a new one would hold numbers" in page
    assert "would keep with no biomarker" in page
    # Nothing is on the chart yet.
    assert "already imported" not in page
    assert "possible duplicate" not in page


def test_the_visit(imported: str, ha: HealthAssistant, stack: Stack) -> None:
    (visit,) = [
        v for v in ha.examinations(stack.patient_id) if v["examination_date"] == "2025-01-15"
    ]
    # "MD" is kept as the Practitioner's credential (suffix), not in the name.
    assert [d["name"] for d in visit["doctors"]] == ["Alex Rivera"]
    assert visit["organization"]["name"] == "Example Endocrinology"
    assert "Here to follow up on thyroid levels." in visit["notes"]


def test_results_and_vitals(imported: str, ha: HealthAssistant, stack: Stack) -> None:
    observations = _get(ha, "/observations", patient_id=stack.patient_id, limit=500)
    readings = {
        o["code"]["coding"][0]["code"]: o["value_quantity"]["value"]
        for o in observations
        if o.get("value_quantity") and (o["code"].get("coding") or [])
    }
    assert readings["2951-2"] == 138  # sodium, read by OCR
    assert readings["2823-3"] == pytest.approx(3.3)  # potassium
    assert readings["2731-8"] == 45  # PTH
    assert readings["8302-2"] == 64  # height, from the visit note


def test_new_biomarkers_under_health_assistant_0_17_1(
    imported: str, ha: HealthAssistant, stack: Stack
) -> None:
    """Health Assistant 0.17.1 fails a Manager's POST /biomarkers/ with a 500 (its
    catalog-write hook adds a seed-provenance row with no seed version, which its own
    row-level security refuses). The importer says so once and imports all the same;
    Health Assistant links the reading to one it makes itself, named as printed."""
    assert (
        "Health Assistant failed to make or name biomarkers (Health Assistant biomarker "
        "create: HTTP 500)" in imported
    )
    r = ha.http.get("/api/v1/biomarkers/")
    assert r.status_code == 200
    (sodium,) = [b for b in r.json() if b["code"] == "2951-2"]
    assert (sodium["name"], sodium["scope"]) == ("Sodium", "tenant")
    assert sodium["class_concept_id"] is None
    observations = _get(ha, "/observations", patient_id=stack.patient_id, limit=500)
    linked = {
        o["biomarker_id"]
        for o in observations
        if (o["code"].get("coding") or [{}])[0].get("code") == "2951-2"
    }
    assert linked == {sodium["id"]}


def test_a_new_biomarker_has_the_printed_range(
    imported: str, ha: HealthAssistant, stack: Stack
) -> None:
    """POST /biomarkers/{id}/reference-ranges, which 0.17.1 does take from a Manager:
    the biomarker Health Assistant made gets the range the lab printed, in the
    reading's unit (by Health Assistant's unit id). A unit its table lacks (mEq/L in
    0.17.1's) the importer adds first, with POST /biomarkers/units, which 0.17.1
    refuses (HTTP 400: the same seed-provenance write as a biomarker's): that range
    gets no row, and the result page says so."""
    units = {u["symbol"]: u["id"] for u in ha.http.get("/api/v1/biomarkers/units").json()}
    biomarkers = ha.http.get("/api/v1/biomarkers/").json()
    (calcium,) = [b for b in biomarkers if b["code"] == "17861-6"]
    (row,) = calcium["reference_ranges"]
    assert (row["low"], row["high"], row["unit_id"]) == (8.6, 10.3, units["mg/dL"])
    assert (row["sex"], row["age_min"], row["age_max"]) == (None, None, None)
    assert calcium["reference_range_min"] is None
    assert "Biomarkers: range 8.6-10.3 mg/dL for \u201cCalcium\u201d, from this report" in imported
    assert "mEq/L" not in units
    (sodium,) = [b for b in biomarkers if b["code"] == "2951-2"]
    assert sodium["reference_ranges"] == []
    assert "Health Assistant unit \u201cmEq/L\u201d: HTTP 400" in imported


def test_medications_events_and_documents(imported: str, ha: HealthAssistant, stack: Stack) -> None:
    medications = [m["code"]["text"] for m in ha.medications(stack.patient_id)]
    assert any(m.startswith("Vitamin D3 (cholecalciferol)") for m in medications)
    titles = " | ".join(e["title"] for e in ha.events(stack.patient_id))
    assert "Appendectomy" in titles
    documents = [
        d["filename"]
        for d in _get(ha, "/documents", limit=200)
        if d["patient_id"] == stack.patient_id
    ]
    assert len(documents) == 2
    assert all("[phr-" in name for name in documents)


def test_importing_again_changes_nothing(imported: str, ha: HealthAssistant, stack: Stack) -> None:
    before = _snapshot(ha, stack.patient_id)
    with httpx.Client(base_url=_base(), timeout=300) as browser:
        _sign_in(browser)
        review = _read(browser, stack.patient_id)
        page = browser.get(review).text
        # What the first import wrote is recognised as ours: updated, not duplicated.
        assert "already imported: will be updated" in page
        assert "possible duplicate" not in page
        _import(browser, review)
    assert _snapshot(ha, stack.patient_id) == before
