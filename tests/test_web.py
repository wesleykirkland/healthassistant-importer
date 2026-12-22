"""The web app, end to end against a fake Health Assistant."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import replace

import pdfgen
import pytest
import samples
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA
from fastapi.testclient import TestClient

from ha_importer.config import Settings
from ha_importer.web import COOKIE, create_app

OBSERVATION = {
    "resourceType": "Observation",
    "id": "o1",
    "status": "final",
    "category": [{"coding": [{"code": "laboratory"}]}],
    "code": {"text": "Potassium"},
    "valueQuantity": {"value": 3.3, "unit": "mEq/L"},
}
# A lab report with a value no lab reports: held back until it is corrected.
BAD_LAB = samples.lines(
    "Lab Report: Chemistry ( 01/15/2025 )",
    ["Potassium           34 mEq/L           3.5-5.0", "Sodium   138 mEq/L   136-145"],
)


@pytest.fixture
def fake() -> FakeHA:
    return FakeHA()


@pytest.fixture
def client(settings: Settings, fake: FakeHA) -> TestClient:
    app = create_app(settings, transport=fake.transport())
    return TestClient(app, base_url="http://localhost")


def _sign_in(client: TestClient) -> None:
    r = client.post(
        "/login", data={"email": f" {EMAIL} ", "password": PASSWORD}, follow_redirects=False
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "SameSite=strict" in cookie
    assert "Secure" not in cookie  # plain http: a Secure cookie would never come back


def _upload(client: TestClient, *files: tuple[str, bytes], chart: str = PATIENT_ID):
    return client.post(
        "/read",
        data={"chart_id": chart, "source_id": "endo"},
        files=[("files", (name, data)) for name, data in files],
        follow_redirects=False,
    )


def _batch(client: TestClient, *files: tuple[str, bytes]) -> str:
    r = _upload(client, *files)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def test_healthz_and_hosts(client: TestClient, settings: Settings, fake: FakeHA) -> None:
    assert client.get("/healthz").text == "ok"
    other = TestClient(create_app(settings, fake.transport()), base_url="http://evil.example")
    assert other.get("/healthz").status_code == 400


def test_the_theme_follows_the_system_and_can_be_switched(client: TestClient) -> None:
    page = client.get("/").text
    assert 'id="theme-toggle"' in page
    assert '<script src="/static/theme.js"></script>' in page
    script = client.get("/static/theme.js")
    assert script.status_code == 200
    assert "prefers-color-scheme" in script.text
    style = client.get("/static/style.css").text
    assert "@media (prefers-color-scheme: dark)" in style
    assert ':root[data-theme="dark"]' in style


def test_signing_in_and_out(client: TestClient, fake: FakeHA) -> None:
    page = client.get("/")
    assert "Sign in to Health Assistant" in page.text
    assert "http://health.example.test" in page.text

    bad = client.post("/login", data={"email": EMAIL, "password": "wrong"})
    assert bad.status_code == 401
    assert "HTTP 401" in bad.text
    assert f'value="{EMAIL}"' in bad.text

    _sign_in(client)
    page = client.get("/")
    assert "Read documents" in page.text
    assert "Jane Q Sample · born 1990-01-02" in page.text
    assert "Example Endocrinology" in page.text
    assert EMAIL in page.text

    r = client.post("/logout", follow_redirects=False)
    assert r.status_code == 303
    assert COOKIE not in client.cookies
    assert "Sign in" in client.get("/").text
    assert client.post("/logout", follow_redirects=False).status_code == 303


def test_the_cookie_is_secure_over_https(settings: Settings, fake: FakeHA) -> None:
    client = TestClient(create_app(settings, fake.transport()), base_url="https://localhost")
    r = client.post("/login", data={"email": EMAIL, "password": PASSWORD}, follow_redirects=False)
    assert r.status_code == 303
    cookie = r.headers["set-cookie"]
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "Read documents" in client.get("/").text  # it comes back: still signed in


def test_login_page_without_an_address(fake: FakeHA) -> None:
    client = TestClient(create_app(Settings(), fake.transport()), base_url="http://localhost")
    assert "address is not set" in client.get("/").text


def test_a_session_health_assistant_drops(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    fake.patients_status = 401
    page = client.get("/")
    assert page.status_code == 401
    assert "Signed out: Health Assistant patients: HTTP 401" in page.text
    assert "Sign in to Health Assistant" in client.get("/").text  # the session is gone


def test_an_upload_after_health_assistant_drops_the_session(
    client: TestClient, fake: FakeHA
) -> None:
    _sign_in(client)
    fake.patients_status = 401
    r = _upload(client, ("a.json", json.dumps(OBSERVATION).encode()))
    assert r.status_code == 401
    assert "Signed out: Health Assistant patients: HTTP 401" in r.text
    assert "Sign in to Health Assistant" in r.text
    fake.patients_status = 200
    assert "Sign in to Health Assistant" in client.get("/").text  # the session is gone


def test_pages_need_a_session(client: TestClient) -> None:
    for r in (
        _upload(client, ("a.json", b"{}")),
        client.get("/review/nope", follow_redirects=False),
        client.post("/review/nope", follow_redirects=False),
    ):
        assert r.status_code == 303
        assert r.headers["location"] == "/"


def test_read_needs_a_chart_and_a_provider(client: TestClient) -> None:
    _sign_in(client)
    r = _upload(client, ("a.json", b"{}"), chart="nobody")
    assert r.status_code == 400
    assert "Pick a chart and a provider." in r.text


def test_files_that_cannot_be_read(client: TestClient, settings: Settings, fake: FakeHA) -> None:
    small = TestClient(
        create_app(replace(settings, max_upload_mb=1), fake.transport()),
        base_url="http://localhost",
    )
    _sign_in(small)
    url = _batch(
        small,
        ("empty.pdf", b""),
        ("huge.pdf", b"%PDF-" + b"0" * (1024 * 1024)),
        ("notes.txt", b"plain text"),
    )
    page = small.get(url).text
    assert "Could not read it: the file is empty" in page
    assert "Could not read it: larger than 1 MB (max_upload_mb)" in page
    assert "notes.txt: not a PDF, an image or FHIR JSON" in page
    # Nothing to import: the batch is simply marked done.
    r = small.post(url, data={"action": "import"}, follow_redirects=False)
    assert r.status_code == 303
    assert "Imported" in small.get(url).text
    assert fake.imports == []


def test_review_correct_and_import(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    bundle = {"resourceType": "Bundle", "entry": [{"resource": OBSERVATION}]}
    url = _batch(
        client,
        ("export.json", json.dumps(bundle).encode()),
        ("labs.pdf", pdfgen.text_pdf([BAD_LAB])),
        ("xray.pdf", pdfgen.text_pdf([["Example Imaging Center", "Chest X-ray"]])),
    )
    page = client.get(url).text
    assert "Check before importing" in page
    assert "34 is outside anything a lab reports for Potassium" in page
    assert "The document gives no birth date to check the chart against." in page
    assert "Let Health Assistant read this file" in page

    names = re.findall(r'name="value:(\d+):([^"]+)"', page)
    assert len(names) == 1
    i, key = names[0]
    ticked = re.findall(r'name="include" value="([^"]+)"', page)

    # A correction that is not a number is refused; the rest of the form still applies.
    form = {
        "include": ticked,
        f"value:{i}:{key}": "thirty",
        "action": "update",
        "read_documents:2": "on",
    }
    r = client.post(url, data=form, follow_redirects=False)
    assert r.status_code == 303
    assert r.headers["location"] == url
    page = client.get(url).text
    assert "Potassium: &#39;thirty&#39; is not a number" in page

    # Corrected, and the FHIR export left out.
    form = {
        "include": [t for t in ticked if not t.startswith("0:")],
        f"value:{i}:{key}": "3.3",
        "read_documents:2": "on",
        "action": "import",
    }
    client.post(url, data=form)
    page = client.get(url).text
    assert "entered by you (the document was read as 34)" in page
    assert page.count("<strong>Imported</strong>") == 2
    assert "Read more documents" in page
    sent = [e["resource"]["resourceType"] for b in fake.imports for e in b["entry"]]
    assert sent.count("Observation") == 2  # potassium (corrected) and sodium, not the export
    assert len(fake.uploads) == 2  # the lab report and the scan, as documents
    extract = [b'name="include_in_extraction"\r\n\r\ntrue' in u for u in fake.uploads]
    assert sorted(extract) == [False, True]  # only the file nothing was read from

    # Done: posting again changes nothing.
    assert len(fake.imports) == 1  # the scan is only a file: no bundle
    r = client.post(url, data={"action": "import"}, follow_redirects=False)
    assert r.status_code == 303
    assert len(fake.imports) == 1


def test_every_refused_correction_is_shown(client: TestClient) -> None:
    _sign_in(client)
    two_bad = samples.lines(
        "Lab Report: Chemistry ( 01/15/2025 )",
        ["Potassium           34 mEq/L           3.5-5.0", "Sodium   1380 mEq/L   136-145"],
    )
    url = _batch(client, ("labs.pdf", pdfgen.text_pdf([two_bad])))
    page = client.get(url).text
    fields = re.findall(r'name="(value:0:[^"]+)"', page)
    assert len(fields) == 2
    client.post(url, data={**dict.fromkeys(fields, "lots"), "action": "update"})
    page = client.get(url).text
    assert page.count("&#39;lots&#39; is not a number") == 2
    assert "Potassium: &#39;lots&#39; is not a number" in page
    assert "Sodium: &#39;lots&#39; is not a number" in page
    # Fixed: the problems go away.
    client.post(url, data={fields[0]: "3.3", fields[1]: "138", "action": "update"})
    assert "is not a number" not in client.get(url).text


def test_a_record_health_assistant_would_refuse(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    bad = {**OBSERVATION, "id": "bad", "valueQuantity": {"value": "abc", "unit": "mEq/L"}}
    bundle = {"resourceType": "Bundle", "entry": [{"resource": OBSERVATION}, {"resource": bad}]}
    url = _batch(client, ("export.json", json.dumps(bundle).encode()))
    for _ in range(2):  # the same on every load: reading the page changes nothing
        page = client.get(url).text
        assert page.count("Health Assistant would refuse it (FHIR validation)") == 1
        assert "has a problem to fix first" not in page
        assert 'class="issue error"' in page
        assert "valueQuantity.value" in page
        ticked = re.findall(r'name="include" value="([^"]+)"', page)
        assert ticked == ["0:Observation/o1"]  # no box to tick the refused one in
    client.post(
        url, data={"include": ["0:Observation/o1", "0:Observation/bad"], "action": "import"}
    )
    sent = [e["resource"]["id"] for b in fake.imports for e in b["entry"]]
    assert len(sent) == 1


def test_a_file_kept_as_a_binary_is_uploaded(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    pdf = base64.b64encode(b"%PDF-1.4 fake").decode()
    bundle = {
        "resourceType": "Bundle",
        "entry": [
            {
                "resource": {
                    "resourceType": "DocumentReference",
                    "id": "scan",
                    "status": "current",
                    "content": [{"attachment": {"url": "Binary/b1", "title": "Scan"}}],
                }
            },
            {
                "resource": {
                    "resourceType": "Binary",
                    "id": "b1",
                    "contentType": "application/pdf",
                    "data": pdf,
                }
            },
        ],
    }
    url = _batch(client, ("export.json", json.dumps(bundle).encode()))
    page = client.get(url).text
    assert "Document (file on the chart)" in page
    assert "they go with the record that links to them" in page
    ticked = re.findall(r'name="include" value="([^"]+)"', page)
    assert ticked == ["0:DocumentReference/scan"]
    client.post(url, data={"include": ticked, "action": "import"})
    assert len(fake.uploads) == 1
    assert b"%PDF-1.4 fake" in fake.uploads[0]


def test_a_document_for_another_chart(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    r = _upload(
        client,
        (
            "visit.pdf",
            pdfgen.text_pdf(
                [samples.lines("Office Visit: Hypothyroidism ( 01/15/2025 )", samples.VISIT_BODY)]
            ),
        ),
        chart="other",
    )
    url = r.headers["location"]
    page = client.get(url).text
    assert "Different person?" in page
    assert "0 of" in page
    ticked = re.findall(r'name="include" value="([^"]+)"', page)
    client.post(url, data={"include": ticked, "confirm_chart:0": "on", "action": "update"})
    page = client.get(url).text
    assert "0 of" not in page
    assert "checked> It is the right chart" in page


POTASSIUM = {
    **OBSERVATION,
    "id": "k-2025",
    "code": {"text": "Potassium", "coding": [{"system": "http://loinc.org", "code": "2823-3"}]},
    "effectiveDateTime": "2025-01-15",
}


def _bundle(*resources: dict) -> bytes:
    return json.dumps(
        {"resourceType": "Bundle", "entry": [{"resource": r} for r in resources]}
    ).encode()


def test_reading_again_what_was_imported(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    visit = pdfgen.text_pdf(
        [samples.lines("Office Visit: Hypothyroidism ( 01/15/2025 )", samples.VISIT_BODY)]
    )
    url = _batch(client, ("visit.pdf", visit))
    page = client.get(url).text
    assert "already imported" not in page
    assert "possible duplicate" not in page
    ticked = re.findall(r'name="include" value="([^"]+)" [^>]*checked', page)
    client.post(url, data={"include": ticked, "action": "import"})
    # The same document again: what the first import wrote is updated in place.
    again = client.get(_batch(client, ("visit.pdf", visit))).text
    assert "already imported: will be updated" in again
    assert "possible duplicate" not in again
    assert "imported before (will be updated)" in again
    # Done: the notes describe what was there before, so they go.
    client.post(url, data={"action": "import"})
    assert "already imported" not in client.get(url).text


def test_a_possible_duplicate_starts_unticked(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    fake.observations = [
        {
            "id": "typed-by-hand",
            "code": {
                "text": "Potassium",
                "coding": [{"system": "http://loinc.org", "code": "2823-3"}],
            },
            "effective_datetime": "2025-01-15T14:00:00+00:00",
            "value_quantity": {"value": 3.3, "unit": "mEq/L"},
            "raw_value": 3.3,
        }
    ]
    url = _batch(client, ("export.json", _bundle(POTASSIUM)), ("empty.json", b""))
    page = client.get(url).text
    assert (
        "possible duplicate: already in Health Assistant (Potassium 3.3 mEq/L, 2025-01-15)" in page
    )
    assert "1 possible duplicate from elsewhere, unticked unless you tick it" in page
    assert re.findall(r'name="include" value="([^"]+)" [^>]*checked', page) == []
    # The person ticks it back: their choice holds from then on.
    client.post(url, data={"include": ["0:Observation/k-2025"], "action": "update"})
    page = client.get(url).text
    assert re.findall(r'name="include" value="([^"]+)" [^>]*checked', page) == [
        "0:Observation/k-2025"
    ]
    client.post(url, data={"include": ["0:Observation/k-2025"], "action": "import"})
    assert [e["resource"]["resourceType"] for e in fake.imports[0]["entry"]] == ["Observation"]


def test_a_reading_with_no_biomarker_starts_unticked(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    glucose = {**POTASSIUM, "id": "g", "code": {"text": "GLU"}}
    coded = {
        **POTASSIUM,
        "id": "mood",
        "code": {"text": "Mood"},
        "valueCodeableConcept": {"text": "ok"},
    }
    del coded["valueQuantity"]
    url = _batch(client, ("export.json", _bundle(POTASSIUM, glucose, coded)))
    page = client.get(url).text
    # LOINC's table knows its code: the importer creates it, named and filed
    assert (
        "new biomarker \u201cPotassium\u201d (in Blood Laboratory), created by the importer" in page
    )
    # GLU: no alias, no code: Health Assistant adds one, in no category
    assert "new biomarker \u201cGLU\u201d (Health Assistant adds it, with no category)" in page
    assert "no biomarker in Health Assistant: a new one would hold numbers" in page
    assert "1 reading Health Assistant would keep with no biomarker" in page
    ticked = re.findall(r'name="include" value="([^"]+)" [^>]*checked', page)
    assert ticked == ["0:Observation/k-2025", "0:Observation/g"]


def test_the_importer_prepares_new_biomarkers(client: TestClient, fake: FakeHA) -> None:
    """A reading Health Assistant would file under a new biomarker named as printed,
    in no category, gets a proper one first (or its name added to the household's own
    of the same test), and links to it on import."""
    _sign_in(client)
    fake.biomarkers.append(
        {
            "id": "bio-albumin",
            "name": "Albumin",
            "code": "1751-7",
            "coding_system": "loinc",
            "aliases": [],
            "value_type": "quantity",
            "tenant_id": "tenant-1",
        }
    )
    alb = {
        **POTASSIUM,
        "id": "alb",
        "code": {"text": "ALB BCG", "coding": [{"system": "http://loinc.org", "code": "61151-7"}]},
        "valueQuantity": {"value": 4.1, "unit": "g/dL"},
    }
    url = _batch(client, ("export.json", _bundle(POTASSIUM, alb)))
    page = client.get(url).text
    assert (
        "biomarker \u201cAlbumin\u201d (with no category); the importer adds "
        "\u201cALB BCG\u201d to its names" in page
    )
    client.post(
        url, data={"include": ["0:Observation/k-2025", "0:Observation/alb"], "action": "import"}
    )
    created = next(b for b in fake.biomarkers if b["name"] == "Potassium")
    assert created["code"] == "2823-3"
    assert created["aliases"] == []  # the reading's name is the biomarker's
    assert created["class_concept_slug"] == "blood-laboratory"
    assert created["is_telemetry"] is False
    assert next(b for b in fake.biomarkers if b["id"] == "bio-albumin")["aliases"] == ["ALB BCG"]
    linked = {o["code"]["text"]: o["biomarker_id"] for o in fake.observations}
    assert linked == {"Potassium": created["id"], "ALB BCG": "bio-albumin"}
    page = client.get(url).text
    assert "Biomarkers: created biomarker \u201cPotassium\u201d for \u201cPotassium\u201d" in page
    assert "Biomarkers: added \u201cALB BCG\u201d to biomarker \u201cAlbumin\u201d" in page


def test_a_new_biomarker_takes_the_printed_range(client: TestClient, fake: FakeHA) -> None:
    """The review says which range the new biomarker gets; the import adds it, in the
    reading's unit."""
    _sign_in(client)
    k = {
        **POTASSIUM,
        "referenceRange": [{"low": {"value": 3.5, "unit": "mEq/L"}, "high": {"value": 5.0}}],
    }
    url = _batch(client, ("export.json", _bundle(k)))
    page = client.get(url).text
    assert "created by the importer, range 3.5-5 mEq/L from this report" in page
    client.post(url, data={"include": ["0:Observation/k-2025"], "action": "import"})
    created = next(b for b in fake.biomarkers if b["name"] == "Potassium")
    (row,) = created["reference_ranges"]
    assert (row["low"], row["high"], row["text"]) == (3.5, 5.0, None)
    assert row["unit_id"] == next(u["id"] for u in fake.units if u["symbol"] == "mEq/L")
    page = client.get(url).text
    assert "Biomarkers: range 3.5-5 mEq/L for \u201cPotassium\u201d, from this report" in page


def test_preparing_biomarkers_fails_softly(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    url = _batch(client, ("export.json", _bundle(POTASSIUM)))
    fake.fail_writes = {"create": 403}
    client.post(url, data={"include": ["0:Observation/k-2025"], "action": "import"})
    page = client.get(url).text
    assert "could not prepare the biomarker for \u201cPotassium\u201d" in page
    assert fake.imports  # imported all the same: Health Assistant adds its own
    assert next(b for b in fake.biomarkers if b["name"] == "Potassium")["code"] == "2823-3"


def test_a_known_biomarker_links_to_its_page(client: TestClient, fake: FakeHA) -> None:
    """A reading's biomarker opens on its own page in Health Assistant (whose
    overview lists only some of a long chart's readings); one the import would
    create has no page yet, so no link."""
    _sign_in(client)
    glucose = {**POTASSIUM, "id": "g", "code": {"text": "Glucose"}}
    page = client.get(_batch(client, ("export.json", _bundle(POTASSIUM, glucose)))).text
    link = re.findall(r'<a href="([^"]+)" target="_blank" rel="noopener noreferrer">', page)
    assert link == ["http://health.example.test/biomarkers/details/bio-glucose"]
    assert "biomarker \u201cFasting Glucose\u201d (in Blood Laboratory)" in page


def test_what_cannot_be_checked_is_said_once(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    fake.fail_lists = {"observations": 500, "biomarkers": 503}
    page = client.get(_batch(client, ("export.json", _bundle(POTASSIUM)))).text
    assert page.count("Could not check Health Assistant&#39;s") == 2
    assert "readings are shown without the biomarker each would go to" in page
    assert "biomarker \u201c" not in page


def test_health_assistants_warnings_are_shown(client: TestClient, fake: FakeHA) -> None:
    _sign_in(client)
    fake.import_mode = "partial"
    url = _batch(client, ("export.json", _bundle(POTASSIUM)))
    client.post(url, data={"include": ["0:Observation/k-2025"], "action": "import"})
    page = client.get(url).text
    assert "Health Assistant: Skipped unsupported FHIR resource type: Device" in page
