"""The canary: a whole session (sign in, read a visit and a scanned lab report, check
what Health Assistant has, import) with telemetry on, and not one fictional PHI
string in anything that would leave the process: span names, attributes, events,
statuses, resources, metric points or log lines. And every stage has its spans."""

from __future__ import annotations

import io
import logging
import re
from collections.abc import Iterator
from typing import Any

import otel as otel_support
import pdfgen
import pytest
import samples
from fakeha import EMAIL, PASSWORD, PATIENT_ID, FakeHA
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanKind

from ha_importer import logs
from ha_importer.config import Settings
from ha_importer.web import create_app

VISIT_KIND = "Office Visit: Hypothyroidism ( 01/15/2025 )"
LAB_KIND = "Lab Report: Basic Metabolic Panel, PTH ( 01/15/2025 )"
VISIT_FILE = "jane-sample-visit-2025-01-15.pdf"
LAB_FILE = "jane-sample-labs-2025-01-14.pdf"

# Everything in the fictional documents, the chart and the account that names,
# dates or describes the person: none of it may leave.
PHI = [
    # who
    "Jane",
    "Sample",
    "123456",
    PATIENT_ID,
    PATIENT_ID.replace("-", ""),
    EMAIL,
    "manager@",
    PASSWORD,
    # born
    "01/02/1990",
    "1990-01-02",
    "19900102",
    "1990",
    # the documents
    VISIT_FILE,
    LAB_FILE,
    "jane-sample",
    "Hypothyroidism",
    "Office Visit",
    "Lab Report",
    "Basic Metabolic",
    "01/15/2025",
    "2025-01-15",
    "01/14/2025",
    "2025-01-14",
    "8:25",
    # doctors and places
    "Rivera",
    "Alex",
    "Main Office",
    "Endocrinology",
    "Reference Lab",
    # records: labels, values, units with values, drugs, diagnoses, notes
    "Potassium",
    "Sodium",
    "Glucose",
    "Calcium",
    "Parathyroid",
    "PTH",
    "mEq",
    "mg/dL",
    "pg/mL",
    "3.3",
    "9.6",
    "98.6",
    "22.1",
    "120/80",
    "118/76",
    "Vitamin",
    "cholecalciferol",
    "Penicillin",
    "Sulfa",
    "latex",
    "Appendectomy",
    "Osteoporosis",
    "Hypertension",
    "Gout",
    "Seasonal",
    "Godparent",
    "E03.9",
    "E55.9",
    "thyroid",
    "Feels well",
    "Alert and oriented",
    "Fasting",
    "smoked",
    "coffee",
    "furlongs",
]
# Values that are plain numbers: only as whole words, in text.
PHI_NUMBERS = ["138", "112", "45", "150", "136-145", "3.5-5.0", "70-99", "15-65"]
# A float or int attribute equal to one of these is a value, not a count.
PHI_VALUES = {3.3, 9.6, 98.6, 22.1, 138, 112, 123456, 1990}


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _texts(v)


def _attributes(attrs: Any, where: str) -> Iterator[tuple[str, str]]:
    for key, value in dict(attrs or {}).items():
        yield where, key
        for text in _texts(value):
            yield where, text
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            assert value not in PHI_VALUES, f"{where}: {key}={value} looks like a record's value"


def _span_texts(span: ReadableSpan) -> Iterator[tuple[str, str]]:
    where = f"span {span.name!r}"
    yield where, span.name
    yield where, span.instrumentation_scope.name if span.instrumentation_scope else ""
    yield where, span.status.description or ""
    yield from _attributes(span.attributes, where)
    yield from _attributes(span.resource.attributes, f"{where} resource")
    for event in span.events:
        yield where, event.name
        yield from _attributes(event.attributes, f"{where} event")
    for link in span.links:
        yield from _attributes(link.attributes, f"{where} link")


def _leaks(texts: Iterator[tuple[str, str]]) -> list[str]:
    found = []
    numbers = [re.compile(rf"(?<![\w.]){re.escape(n)}(?![\w.])") for n in PHI_NUMBERS]
    for where, text in texts:
        found += [f"{where}: {phi!r} in {text!r}" for phi in PHI if phi.lower() in text.lower()]
        found += [f"{where}: {n.pattern!r} in {text!r}" for n in numbers if n.search(text)]
    return found


@pytest.fixture
def captured(caplog: pytest.LogCaptureFixture) -> Iterator[io.StringIO]:
    """What the PHI-safe handler prints, with every logger at DEBUG (the most it
    could be asked to print)."""
    out = io.StringIO()
    handler = logs.handler(out)
    root = logging.getLogger()
    root.addHandler(handler)
    caplog.set_level(logging.DEBUG)
    try:
        yield out
    finally:
        root.removeHandler(handler)


def _session(settings: Settings, fake: FakeHA) -> str:
    client = TestClient(create_app(settings, fake.transport()), base_url="http://localhost")
    assert client.post("/login", data={"email": EMAIL, "password": "wrong"}).status_code == 401
    client.post("/login", data={"email": EMAIL, "password": PASSWORD})
    visit = pdfgen.text_pdf([samples.lines(VISIT_KIND, samples.VISIT_BODY)])
    lab = pdfgen.image_pdf([samples.lines(LAB_KIND, samples.LAB_BODY)])
    r = client.post(
        f"/read?chart={PATIENT_ID}&file={VISIT_FILE}",
        data={"chart_id": PATIENT_ID, "source_id": "endo"},
        files=[("files", (VISIT_FILE, visit)), ("files", (LAB_FILE, lab))],
        follow_redirects=False,
    )
    url = r.headers["location"]
    page = client.get(url).text
    assert "Hypothyroidism" in page  # the page shows it all; telemetry does not
    ticked = re.findall(r'name="include" value="([^"]+)" [^>]*checked', page)
    client.post(url, data={"include": ticked, "action": "import"})
    done = client.get(url).text
    assert done.count("<strong>Imported</strong>") == 2
    return url


def test_nothing_of_the_person_leaves_and_every_stage_is_traced(
    settings: Settings, captured: io.StringIO
) -> None:
    otel = otel_support.installed()
    fake = FakeHA()
    _session(settings, fake)
    spans = otel.finished()
    points = otel.points()
    lines = [re.sub(r"^\S+ \S+ ", "", line) for line in captured.getvalue().splitlines()]

    texts = [t for s in spans for t in _span_texts(s)]
    for name, resource, attrs in points:
        texts.append(("metric", name))
        texts.extend(_attributes(attrs, f"metric {name}"))
        texts.extend(_attributes(resource.attributes, f"metric {name} resource"))
    texts.extend(("log", line) for line in lines)
    assert _leaks(iter(texts)) == []

    _assert_every_stage(spans)
    _assert_metrics(points)
    assert any(line.startswith("INFO ha_importer.web: read 2 files: 2 read") for line in lines)
    assert any("import ok: " in line and "trace_id=" in line for line in lines)
    assert any("sign-in refused" in line for line in lines)
    # phr_sync's lines (they name doctors) stayed with the import's result page.
    assert not any(" phr_sync" in line for line in lines)


def _by_name(spans: Any, name: str) -> list[ReadableSpan]:
    return [s for s in spans if s.name == name]


def _ancestors(span: ReadableSpan, spans: Any) -> list[str]:
    by_id = {s.context.span_id: s for s in spans}
    names = []
    while span.parent is not None and span.parent.span_id in by_id:
        span = by_id[span.parent.span_id]
        names.append(span.name)
    return names


def _assert_every_stage(spans: Any) -> None:
    servers = {s.name for s in spans if s.kind is SpanKind.SERVER}
    assert {"POST /login", "POST /read", "GET /review/{batch_id}", "POST /review/{batch_id}"} <= (
        servers
    )
    for server in (s for s in spans if s.kind is SpanKind.SERVER):
        assert server.attributes["http.target"] == server.attributes["http.route"]
        assert "?" not in server.attributes["http.url"]

    reads = _by_name(spans, "read document")
    assert {
        (s.attributes["ha_importer.reader"], s.attributes["ha_importer.how"]) for s in reads
    } == {
        ("AthenaPractice", "text_layer"),
        ("AthenaPractice", "ocr"),
    }
    assert all(_ancestors(s, spans)[-1] == "POST /read" for s in reads)
    scan = next(s for s in reads if s.attributes["ha_importer.how"] == "ocr")
    assert scan.attributes["ha_importer.ocr.passes"] == 6
    assert scan.attributes["ha_importer.pages"] == 1

    tools = _by_name(spans, "run tool")
    assert {s.attributes["ha_importer.tool"] for s in tools} == {
        "pdftotext",
        "pdftoppm",
        "tesseract",
    }
    assert all(s.attributes["ha_importer.tool.exit_code"] == 0 for s in tools)
    ocr_tools = [s for s in tools if s.attributes["ha_importer.tool"] != "pdftotext"]
    # In the OCR's worker threads, still in the trace: under their pass, at its resolution.
    assert all(_ancestors(s, spans)[:2] == ["ocr pass", "ocr"] for s in ocr_tools)
    assert {s.attributes["ha_importer.tool.dpi"] for s in ocr_tools} == {
        200,
        250,
        300,
        360,
        440,
        500,
    }
    assert len(_by_name(spans, "ocr pass")) == 6
    consensus = _by_name(spans, "ocr consensus")
    assert any(s.attributes["ha_importer.ocr"] for s in consensus)

    (existing,) = _by_name(spans, "load existing records")
    assert existing.attributes["ha_importer.lists_failed"] == 0
    assert len(_by_name(spans, "existing list")) == 8

    plans = _by_name(spans, "plan records")
    assert any(s.attributes.get("ha_importer.destination.visit") for s in plans)
    assert any(s.attributes.get("ha_importer.outcome.imported") for s in plans)

    imports = _by_name(spans, "import document")
    assert len(imports) == 2
    # The lab's readings get proper biomarkers first: counts only
    prepared = _by_name(spans, "prepare biomarkers")
    assert all(_ancestors(s, spans)[0] == "import document" for s in prepared)
    assert sum(s.attributes["ha_importer.biomarkers.created"] for s in prepared) >= 1
    # ... and the printed range as their own (its values are PHI_NUMBERS: not sent)
    assert sum(s.attributes["ha_importer.biomarkers.ranged"] for s in prepared) >= 1
    assert all(_ancestors(s, spans)[-1] == "POST /review/{batch_id}" for s in imports)
    assert all(s.attributes["ha_importer.ok"] for s in imports)
    assert _by_name(spans, "import bundle")
    # phr_sync's own spans, nested under ours.
    for name in ("clinical events", "health-assistant visits", "documents"):
        assert all("import document" in _ancestors(s, spans) for s in _by_name(spans, name))
        assert _by_name(spans, name), name

    clients = [s for s in spans if s.kind is SpanKind.CLIENT]
    urls = {s.attributes["http.url"] for s in clients}
    assert "http://health.example.test/api/v1/import/fhir" in urls
    assert "http://health.example.test/api/v1/allergies/patient/{id}" in urls
    assert all(s.name in {"GET", "POST", "PUT", "DELETE"} for s in clients)
    assert all(_ancestors(s, spans) for s in clients)  # each in its request's trace


def _assert_metrics(points: list[tuple[str, Any, dict[str, Any]]]) -> None:
    names = {name for name, _, _ in points}
    assert {"ha_importer_documents_read", "ha_importer_records", "ha_importer_ocr_duration"} <= (
        names
    )
    read = {(a["reader"], a["how"]) for n, _, a in points if n == "ha_importer_documents_read"}
    assert ("AthenaPractice", "ocr") in read
    records = {(a["destination"], a["outcome"]) for n, _, a in points if n == "ha_importer_records"}
    assert ("lab_result_biomarker_reading", "imported") in records
    for _name, _, attrs in points:
        assert "http.target" not in attrs
        assert "http.url" not in attrs


def test_the_canary_has_teeth(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the redaction taken out, the same session does leak: the checks above
    would see it."""
    from ha_importer import redact

    otel = otel_support.installed()
    monkeypatch.setattr(redact, "redact_span", lambda span: span)
    out = io.StringIO()
    plain = logging.StreamHandler(out)
    logging.getLogger().addHandler(plain)
    caplog.set_level(logging.DEBUG)
    try:
        _session(settings, FakeHA())
        spans = otel.finished()
    finally:
        logging.getLogger().removeHandler(plain)
    leaks = _leaks(t for s in spans for t in _span_texts(s))
    assert any(PATIENT_ID in leak for leak in leaks)  # the existing-records queries
    assert any(VISIT_FILE in leak for leak in leaks)  # the request's query string
    assert _leaks(iter([("log", out.getvalue())]))  # httpx's request lines


def test_the_catalog_commands_send_nothing_of_the_catalog(
    settings: Settings,
    captured: io.StringIO,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``catalog plan`` / ``apply``: the biomarkers' names, codes and the readings'
    names stay on the terminal and in the plan file; telemetry gets counts and
    outcomes."""
    from ha_importer import __main__ as cli
    from ha_importer import telemetry

    otel = otel_support.installed()
    otel.clear()
    monkeypatch.setattr(telemetry, "setup", lambda: None)
    monkeypatch.setattr(telemetry, "shutdown", lambda: None)
    fake = FakeHA()
    fake.biomarkers = [
        {
            "id": "potassium-1",
            "name": "Potassium",
            "code": "2823-3",
            "coding_system": "loinc",
            "tenant_id": "t",
            "aliases": ["K"],
        },
        {
            "id": "sodium-1",
            "name": "Sodium x",
            "code": "2951-2",
            "coding_system": "loinc",
            "tenant_id": "t",
            "aliases": [],
        },
        {
            "id": "sodium-2",
            "name": "Sodium (Main Office)",
            "code": "2951-2",
            "coding_system": "loinc",
            "tenant_id": "t",
            "aliases": [],
        },
        {
            "id": "calcium-1",
            "name": "Calcium, corrected for albumin",
            "code": None,
            "coding_system": "custom",
            "tenant_id": "t",
            "aliases": [],
        },
    ]
    fake.observations = [
        {
            "biomarker_id": "sodium-1",
            "code": {"text": "Sodium 138"},
            "value_quantity": {"value": 138, "unit": "mEq/L"},
        },
        {
            "biomarker_id": "calcium-1",
            "code": {"text": "Corrected Ca"},
            "effective_datetime": "2025-01-14T08:00:00",
            "value_quantity": {"value": 8.3, "unit": "mg/dL"},
            "reference_range": [{"low": {"value": 8.4}, "high": {"value": 10.2}}],
        },
        {
            "biomarker_id": None,
            "code": {
                "text": "Potassium 3.3",
                "coding": [{"system": "http://loinc.org", "code": "2823-3"}],
            },
            "value_quantity": {"value": 3.3, "unit": "mEq/L"},
        },
    ]
    monkeypatch.setattr(cli, "TRANSPORT", fake.transport())
    monkeypatch.setenv("HA_PASSWORD", PASSWORD)
    monkeypatch.setenv("HA_URL", settings.ha_url)
    monkeypatch.setenv("HA_IMPORTER_CONFIG", str(tmp_path / "none.toml"))
    plan = str(tmp_path / "plan.toml")
    assert cli.main(["catalog", "plan", "--email", EMAIL, "-o", plan]) == 0
    assert cli.main(["catalog", "apply", plan, "--yes", "--email", EMAIL]) == 0
    spans = otel.finished()
    lines = [re.sub(r"^\S+ \S+ ", "", line) for line in captured.getvalue().splitlines()]
    texts = [t for s in spans for t in _span_texts(s)]
    texts.extend(("log", line) for line in lines)
    codes = ["2823-3", "2951-2", "46099-8", "potassium-1", "sodium-1", "calcium-1", "Main Office"]
    codes += ["8.4", "10.2", "2025-01-14", "Corrected Ca"]
    assert _leaks(iter(texts)) == []
    assert [t for t in texts if any(c in t[1] for c in codes)] == []

    (planned,) = _by_name(spans, "catalog plan")
    assert planned.attributes["ha_importer.biomarkers"] == 4
    assert planned.attributes["ha_importer.change.merge"] == 1
    (applied,) = _by_name(spans, "catalog apply")
    assert applied.attributes["ha_importer.outcome.done"] >= 4
    changes = _by_name(spans, "catalog change")
    assert {s.attributes["ha_importer.change_kind"] for s in changes} >= {
        "code",
        "merge",
        "relink",
        "rename",
        "categorize",
        "range",
    }
    assert {s.attributes["ha_importer.change_outcome"] for s in changes} == {"done"}
    assert all(_ancestors(s, spans)[0] == "catalog apply" for s in changes)
