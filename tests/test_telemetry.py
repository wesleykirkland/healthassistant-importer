"""Telemetry: setup from the environment, the redaction allowlist, PHI-safe logs."""

from __future__ import annotations

import io
import logging
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import otel as otel_support
import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.metrics.export import (
    Gauge,
    Metric,
    MetricsData,
    NumberDataPoint,
    ResourceMetrics,
    ScopeMetrics,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import Link, SpanContext, SpanKind, Status, StatusCode

from ha_importer import logs, preview, readers, redact, telemetry
from ha_importer.config import Settings
from ha_importer.model import Extraction, PatientOnDocument
from ha_importer.web import create_app

OTEL_VARS = (
    "OTEL_SDK_DISABLED",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_TRACES_EXPORTER",
    "OTEL_METRICS_EXPORTER",
)


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for key in OTEL_VARS:
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


# ---- setup ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("variables", "traces", "metrics"),
    [
        ({}, False, False),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, True, True),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True, False),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_METRICS_EXPORTER": "none"},
            True,
            False,
        ),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_SDK_DISABLED": "TRUE"},
            False,
            False,
        ),
    ],
)
def test_signals_are_on_only_when_configured(
    env: pytest.MonkeyPatch, variables: dict[str, str], traces: bool, metrics: bool
) -> None:
    for key, value in variables.items():
        env.setenv(key, value)
    assert telemetry._enabled("traces") is traces
    assert telemetry._enabled("metrics") is metrics


def test_setup_from_the_environment(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from opentelemetry import metrics

    env.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.invalid:4318")
    env.setenv("OTEL_EXPORTER_OTLP_PROTOCOL", "grpc")
    installed: dict[str, Any] = {}
    env.setattr(trace, "set_tracer_provider", lambda p: installed.setdefault("traces", p))
    env.setattr(metrics, "set_meter_provider", lambda p: installed.setdefault("metrics", p))
    env.setattr(telemetry, "_providers", [])
    caplog.set_level(logging.INFO, logger="ha_importer")
    telemetry.setup()
    assert set(installed) == {"traces", "metrics"}
    (processor,) = installed["traces"]._active_span_processor._span_processors
    assert isinstance(processor.span_exporter, redact.SpanExporter)
    assert type(processor.span_exporter.inner).__name__ == "OTLPSpanExporter"
    resource = installed["traces"].resource.attributes
    assert resource["service.name"] == "ha-importer"
    assert "only http/protobuf is bundled" in caplog.text
    assert "telemetry: traces on, metrics on" in caplog.text
    for provider in installed.values():
        provider.shutdown()


def test_the_default_protocol_is_used_without_a_warning(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT", "http://collector.invalid:4318/v1/metrics")
    exporter = telemetry._otlp("metrics")
    assert type(exporter).__name__ == "OTLPMetricExporter"
    assert telemetry._otlp("traces") is None
    assert "only http/protobuf" not in caplog.text
    exporter.shutdown()


def test_setup_without_an_endpoint_starts_nothing(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    env.setattr(telemetry, "_providers", [])
    caplog.set_level(logging.INFO, logger="ha_importer")
    telemetry.setup()
    assert telemetry._providers == []
    assert "telemetry: traces off, metrics off" in caplog.text


def test_shutdown_flushes_and_a_failure_is_logged(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Provider:
        def __init__(self, broken: bool) -> None:
            self.broken = broken
            self.calls: list[str] = []

        def force_flush(self) -> None:
            self.calls.append("flush")
            if self.broken:
                raise RuntimeError("collector down: Jane Q Sample")

        def shutdown(self) -> None:
            self.calls.append("shutdown")

    good, bad = Provider(False), Provider(True)
    env.setattr(telemetry, "_providers", [good, bad])
    telemetry.shutdown()
    assert good.calls == ["flush", "shutdown"]
    assert "telemetry: flush failed (RuntimeError)" in caplog.text
    assert telemetry._providers == []


def test_running_sets_up_logging_and_telemetry_and_shuts_down(env: pytest.MonkeyPatch) -> None:
    steps: list[str] = []
    env.setattr(logs, "setup", lambda: steps.append("logs"))
    env.setattr(telemetry, "setup", lambda: steps.append("setup"))
    env.setattr(telemetry, "shutdown", lambda: steps.append("shutdown"))
    with pytest.raises(KeyboardInterrupt), telemetry.running():
        steps.append("serve")
        raise KeyboardInterrupt
    assert steps == ["logs", "setup", "serve", "shutdown"]


def test_a_span_records_only_the_type_of_what_escapes() -> None:
    otel = otel_support.installed()
    with pytest.raises(ValueError), telemetry.span("read document"):
        raise ValueError("Jane Q Sample, born 01/02/1990")
    (span,) = otel.finished()
    assert span.status.status_code is StatusCode.ERROR
    assert span.status.description is None
    ((event),) = span.events
    assert dict(event.attributes) == {"exception.type": "ValueError"}


def test_in_context_carries_the_trace_into_another_thread() -> None:
    from concurrent.futures import ThreadPoolExecutor

    otel = otel_support.installed()
    with telemetry.span("ocr") as parent:

        def child() -> int:
            with telemetry.span("ocr pass") as current:
                return current.get_span_context().trace_id

        with ThreadPoolExecutor(1) as pool:
            assert pool.submit(telemetry.in_context(child)).result() == (
                parent.get_span_context().trace_id
            )
    assert {s.name for s in otel.finished()} == {"ocr", "ocr pass"}


def test_http_clients_are_not_instrumented_twice(env: pytest.MonkeyPatch) -> None:
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    env.setattr(HTTPXClientInstrumentor(), "_is_instrumented_by_opentelemetry", True)
    telemetry.instrument_http(client)  # every httpx call already has its span
    assert not getattr(client, "_is_instrumented_by_opentelemetry", False)
    env.setattr(HTTPXClientInstrumentor(), "_is_instrumented_by_opentelemetry", False)
    telemetry.instrument_http(client)
    assert client._is_instrumented_by_opentelemetry


def test_every_phr_sync_span_name_is_allowed() -> None:
    """phr_sync's span names are listed in the allowlist (an upgrade adding one fails here)."""
    import phr_sync

    source = "\n".join(p.read_text() for p in Path(phr_sync.__file__).parent.glob("*.py"))
    names = set(re.findall(r'(?:telemetry\.span|start_as_current_span)\(\s*"([^"]+)"', source))
    assert names
    assert names <= redact.SPAN_NAMES


def test_every_reader_and_destination_is_an_allowed_value() -> None:
    assert {type(r).__name__ for r in readers.READERS} <= redact.ENUMS["reader"]
    assert {preview.destination_slug(d) for d in preview.DESTINATIONS} <= redact.ENUMS[
        "destination"
    ]
    assert preview.destination_slug("Something new") == "other"
    assert set(preview.OUTCOMES) <= redact.ENUMS["outcome"]
    row = preview.Row(item=None, destination="Visit", imported=False, reason="who knows")  # type: ignore[arg-type]
    assert preview.outcome(row) == "other"


def test_how_a_document_was_read() -> None:
    def extraction(how_read: str) -> Extraction:
        return Extraction("r", "k", "t", "", "s", PatientOnDocument(), [], how_read=how_read)

    assert readers.how(extraction("OCR, 6 passes compared")) == "ocr"
    assert readers.how(extraction("text layer")) == "text_layer"
    assert readers.how(extraction("FHIR JSON")) == "fhir_json"
    assert readers.how(extraction("not read")) == "none"


def test_an_unhandled_error_is_logged_by_type_and_route(settings: Settings) -> None:
    otel = otel_support.installed()
    app = create_app(settings)

    @app.get("/boom/{who}")
    def boom(who: str) -> None:
        raise ValueError(f"cannot read {who}'s chart")

    out = io.StringIO()
    handler = logs.handler(out)
    logging.getLogger().addHandler(handler)
    try:
        client = TestClient(app, base_url="http://localhost", raise_server_exceptions=False)
        r = client.get("/boom/Jane-Sample?dob=1990-01-02")
    finally:
        logging.getLogger().removeHandler(handler)
    assert r.status_code == 500
    assert r.text == "Internal Server Error"
    text = out.getvalue()
    assert "unhandled ValueError on GET /boom/{who}" in text
    assert "Jane" not in text
    assert "1990" not in text
    (server,) = [s for s in otel.finished() if s.kind is SpanKind.SERVER]
    assert server.name == "GET /boom/{who}"
    assert server.attributes["http.target"] == "/boom/{who}"
    assert all(dict(e.attributes) == {"exception.type": "ValueError"} for e in server.events)


# ---- redaction -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "templated"),
    [
        ("/", "/"),
        ("/api/v1/biomarkers/", "/api/v1/biomarkers/"),
        (
            "/api/v1/allergies/patient/6f1c2a4e-8b3d-4c5e-9f7a-1b2c3d4e5f60",
            "/api/v1/allergies/patient/{id}",
        ),
        ("/api/v1/clinical-events/abcdefab-1234", "/api/v1/clinical-events/{id}"),
        ("/api/v1/x/deadbeefcafe", "/api/v1/x/{id}"),
        ("/review/AbC_dEf-123?x=1#frag", "/review/{batch_id}"),
        ("/review/abcdef", "/review/{batch_id}"),
        ("/review/", "/review/"),
        ("/static/style.css", "/static/style.css"),
        ("/review/{batch_id}", "/review/{batch_id}"),
        ("/patients/Jane Sample/12", "/patients/{id}/{id}"),
    ],
)
def test_template_path(path: str, templated: str) -> None:
    assert redact.template_path(path) == templated


@pytest.mark.parametrize(
    ("url", "clean"),
    [
        (
            "https://user:secret@health.example.test:8443/api/v1/observations?patient_id=1#x",
            "https://health.example.test:8443/api/v1/observations",
        ),
        ("http://h/api/v1/patients/123", "http://h/api/v1/patients/{id}"),
        ("/read?file=jane.pdf", "/read"),
        ("http://h:99999/x", "{id}//{id}/x"),
    ],
)
def test_clean_url(url: str, clean: str) -> None:
    assert redact.clean_url(url) == clean


def test_only_allowlisted_attributes_leave() -> None:
    redact.allow("tool", ("tesseract",))
    attrs, dropped = redact.clean_attributes(
        {
            "http.method": "BREW",
            "http.request.method": "GET",
            "http.status_code": 200,
            "http.response.status_code": True,
            "server.port": "8080",
            "http.url": "http://h/x?q=Jane",
            "url.full": 42,
            "http.target": "/review/abc?name=Jane",
            "server.address": "health.example.test",
            "http.host": "Jane Q Sample",
            "error.type": "ReadError",
            "url.scheme": "https://x",
            "ha_importer.tool": "tesseract",
            "ha_importer.reader": "Jane's reader",
            "ha_importer.items": 3,
            "ha_importer.ocr": True,
            "ha_importer.title": "Office Visit: Hypothyroidism",
            "ha_importer.list.names": ["Jane"],
            "phr_sync.created": 2.5,
            "phr_sync.source.id": "import",
            "patient.name": "Jane Q Sample",
            "ha_importer.Bad Key": 1,
        }
    )
    assert attrs == {
        "http.method": "_OTHER",
        "http.request.method": "GET",
        "http.status_code": 200,
        "http.url": "http://h/x",
        "http.target": "/review/{batch_id}",
        "server.address": "health.example.test",
        "error.type": "ReadError",
        "ha_importer.tool": "tesseract",
        "ha_importer.reader": "other",
        "ha_importer.items": 3,
        "ha_importer.ocr": True,
        "phr_sync.created": 2.5,
    }
    assert dropped == 10
    assert redact.clean_attributes(None) == ({}, 0)


def test_only_allowlisted_metric_attributes_leave() -> None:
    redact.allow("reader", ("AthenaPractice",))
    assert redact.metric_attributes(
        {
            "reader": "AthenaPractice",
            "how": "by Jane",
            "http.method": "GET",
            "http.route": "/review/{batch_id}",
            "http.host": "not a host",
            "http.target": "/review/abc",
            "patient": "Jane",
        }
    ) == {
        "reader": "AthenaPractice",
        "how": "other",
        "http.method": "GET",
        "http.route": "/review/{batch_id}",
    }
    assert redact.metric_attributes(None) == {}


@pytest.mark.parametrize(
    ("name", "scope", "shown"),
    [
        ("import document", "ha_importer", "import document"),
        ("clinical events", "phr_sync", "clinical events"),
        ("GET", "httpx", "GET"),
        ("POST /review/{batch_id}", "fastapi", "POST /review/{batch_id}"),
        ("GET /review/abc123XYZ http send", "asgi", "GET /review/{batch_id} http send"),
        ("HTTP /x", "asgi", "HTTP /x"),
        ("BREW /pot", "asgi", "asgi span"),
        ("Office Visit: Hypothyroidism", "ha_importer", "ha_importer span"),
        ("Jane", "Jane Q Sample", "unknown span"),
    ],
)
def test_span_names(name: str, scope: str, shown: str) -> None:
    assert redact.span_name(name, scope) == shown


def _span(**kw: Any) -> ReadableSpan:
    context = SpanContext(trace_id=1, span_id=2, is_remote=False)
    defaults: dict[str, Any] = {
        "name": "Jane Q Sample",
        "context": context,
        "resource": Resource(
            {"service.name": "ha-importer", "patient": "Jane", "host.name": "janes-laptop"}
        ),
        "attributes": {"note": "Feels well", "ha_importer.items": 2},
        "events": [
            Event(
                "exception",
                {
                    "exception.type": "ValueError",
                    "exception.message": "Jane Q Sample",
                    "exception.stacktrace": "Traceback: Jane",
                },
            ),
            Event("exception", {"exception.type": "not a type: Jane"}),
            Event("log", {"message": "Jane"}),
        ],
        "links": [Link(context, {"why": "Jane"})],
        "status": Status(StatusCode.ERROR, "Jane Q Sample"),
        "instrumentation_scope": None,
    }
    return ReadableSpan(**{**defaults, **kw})


def test_a_span_as_it_leaves() -> None:
    out = redact.redact_span(_span())
    assert out.name == "unknown span"
    assert dict(out.attributes) == {"ha_importer.items": 2, "ha_importer.redacted": 1}
    assert [(e.name, dict(e.attributes)) for e in out.events] == [
        ("exception", {"exception.type": "ValueError"}),
        ("exception", {}),
    ]
    assert [dict(link.attributes or {}) for link in out.links] == [{}]
    assert out.status.status_code is StatusCode.ERROR
    assert out.status.description is None
    assert dict(out.resource.attributes) == {"service.name": "ha-importer"}
    assert out.context.trace_id == 1


def test_a_server_span_shows_its_route_not_its_path() -> None:
    attributes = {
        "http.route": "/review/{batch_id}",
        "http.target": "/review/Xy12?dob=1990",
        "url.path": "/review/Xy12",
        "http.url": "http://localhost:8765/review/Xy12?dob=1990",
        "url.full": "/review/Xy12",
    }
    out = redact.redact_span(
        _span(
            name="GET /review/{batch_id}",
            kind=SpanKind.SERVER,
            attributes=attributes,
            instrumentation_scope=InstrumentationScope("fastapi"),
        )
    )
    assert dict(out.attributes) == {
        "http.route": "/review/{batch_id}",
        "http.target": "/review/{batch_id}",
        "url.path": "/review/{batch_id}",
        "http.url": "http://localhost:8765/review/{batch_id}",
        "url.full": "/review/{batch_id}",
    }
    client = redact.redact_span(_span(kind=SpanKind.CLIENT, attributes=attributes))
    assert client.attributes["http.target"] == "/review/{batch_id}"


def test_the_exporters_pass_redacted_data_on() -> None:
    otel = otel_support.MemoryMetrics()
    spans = otel_support.InMemorySpanExporter()
    exporter = redact.SpanExporter(spans)
    exporter.export([_span()])
    assert spans.get_finished_spans()[0].name == "unknown span"
    assert exporter.force_flush()
    exporter.shutdown()

    point = NumberDataPoint(
        attributes={"reader": "Jane", "patient": "Jane"},
        start_time_unix_nano=0,
        time_unix_nano=1,
        value=1,
    )
    data = MetricsData(
        resource_metrics=[
            ResourceMetrics(
                resource=Resource({"service.name": "ha-importer", "user": "Jane"}),
                scope_metrics=[
                    ScopeMetrics(
                        scope=InstrumentationScope("ha_importer"),
                        metrics=[Metric("m", None, None, Gauge(data_points=[point]))],
                        schema_url="",
                    )
                ],
                schema_url="",
            )
        ]
    )
    metrics = redact.MetricExporter(otel)
    metrics.export(data)
    (batch,) = otel.batches
    rm = batch.resource_metrics[0]
    assert dict(rm.resource.attributes) == {"service.name": "ha-importer"}
    (sent,) = rm.scope_metrics[0].metrics[0].data.data_points
    assert dict(sent.attributes) == {"reader": "other"}
    assert sent.exemplars == []
    assert metrics.force_flush()
    metrics.shutdown()
    assert redact.views()[0]._attribute_keys == set(redact.METRIC_KEYS)


# ---- logs ----------------------------------------------------------------------------


def _record(name: str, msg: Any, args: Any = (), exc: bool = False) -> logging.LogRecord:
    exc_info = None
    if exc:
        try:
            raise ValueError("Jane Q Sample")
        except ValueError:
            exc_info = sys.exc_info()
    return logging.LogRecord(name, logging.INFO, __file__, 1, msg, args, exc_info)


def _shown(record: logging.LogRecord) -> str:
    result = logs.PhiSafe().filter(record)
    assert isinstance(result, logging.LogRecord)
    assert result is not record  # the original is left alone for other handlers
    return logging.Formatter("%(name)s: %(message)s").format(result)


def test_our_lines_keep_their_format_and_lose_text_arguments() -> None:
    record = _record(
        "ha_importer.web", "read %s (%s) %d files %s", ("Jane.pdf", logs.Safe("ok"), 2, True)
    )
    assert _shown(record) == "ha_importer.web: read <redacted> (ok) 2 files True"
    assert record.args[0] == "Jane.pdf"
    mapping = _record("uvicorn.error", "%(who)s on %(port)d", ({"who": "Jane", "port": 8765},))
    assert _shown(mapping) == "uvicorn.error: <redacted> on 8765"
    assert _shown(_record("opentelemetry.sdk", "no args")) == "opentelemetry.sdk: no args"


def test_other_libraries_lines_are_withheld() -> None:
    assert _shown(_record("phr_sync", "doctor %s", ("Alex Rivera MD",))) == (
        "phr_sync: (message withheld)"
    )
    assert _shown(_record("httpx", "GET http://h/?patient_id=1")) == ("httpx: (message withheld)")
    assert _shown(_record("ha_importer", ValueError("Jane"))) == ("ha_importer: (message withheld)")


def test_no_traceback_or_exception_message_is_printed() -> None:
    record = _record("uvicorn.error", "Exception in ASGI application", exc=True)
    out = logging.Formatter("%(message)s")
    shown = logs.PhiSafe().filter(record)
    assert out.format(shown) == "Exception in ASGI application [ValueError]"
    assert "Jane" not in out.format(shown)


def test_access_lines_show_the_route_not_the_request() -> None:
    record = _record(
        "uvicorn.access",
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.7:5123", "GET", "/review/Xy12_ab?name=Jane", "1.1", 200),
    )
    assert _shown(record) == 'uvicorn.access: - - "GET /review/{batch_id} HTTP/1.1" 200'
    odd = _record("uvicorn.access", "%s %s %s %s %s", ("Jane",))
    assert _shown(odd) == "uvicorn.access: <redacted> <redacted> <redacted> <redacted> <redacted>"


def test_lines_carry_the_trace_id_while_a_span_is_active() -> None:
    otel_support.installed()
    stamp = logs.TraceStamp()
    record = _record("ha_importer", "x")
    stamp.filter(record)
    assert record.trace == ""
    with telemetry.span("ocr") as current:
        stamp.filter(record)
    assert record.trace == f" trace_id={current.get_span_context().trace_id:032x}"


def test_logging_setup_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    root = logging.getLogger()
    phr = logging.getLogger("phr_sync")
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(phr, "propagate", True)
    for name in ("httpx", "httpcore", "phr_sync", "ha_importer"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    out = io.StringIO()
    first = logs.setup(out)
    try:
        assert logs.setup() is first
        assert phr.propagate is False
        assert logging.getLogger("httpx").level == logging.WARNING
        logging.getLogger("ha_importer.test").info("%d records", 3)
        logging.getLogger("phr_sync").warning("Alex Rivera MD")
        assert out.getvalue().endswith("INFO ha_importer.test: 3 records\n")
    finally:
        root.removeHandler(first)
