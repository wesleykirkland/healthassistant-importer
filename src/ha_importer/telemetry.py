"""OpenTelemetry for ha-importer: traces and metrics pushed over OTLP, PHI redacted.

Configured by the standard OpenTelemetry variables, as yourphr-sync is; with no
endpoint set it stays off:

  OTEL_SERVICE_NAME=ha-importer                          (the default)
  OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318
  OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf              (the only one bundled)
  OTEL_TRACES_EXPORTER=otlp / OTEL_METRICS_EXPORTER=otlp ("none" turns one off)
  OTEL_SDK_DISABLED=true                                 (everything off)

- **Traces**: a server span per request (by route template), a client span per
  call to Health Assistant, and spans for reading each document, each tool run,
  the OCR, the existing-records check, the plan and the import, with phr_sync's
  own spans (clinical events, visits, documents) nested under the import.
- **Metrics**: documents read, records by destination and outcome, OCR duration,
  tool and import failures; plus the HTTP instrumentations' own.
- **Redaction**: every span and metric point passes through
  :mod:`ha_importer.redact` on its way out, an allowlist of attributes, names and
  events. Logs stay on stdout (:mod:`ha_importer.logs`), never exported.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import httpx
from opentelemetry import context as otel_context
from opentelemetry import metrics, trace
from opentelemetry.trace import Span, Status, StatusCode

from ha_importer import __version__, logs, redact

tracer = trace.get_tracer("ha_importer", __version__)
meter = metrics.get_meter("ha_importer", __version__)
log = logging.getLogger("ha_importer")

documents_read = meter.create_counter(
    "ha_importer_documents_read", description="Documents read, by reader and how (text/OCR)"
)
records = meter.create_counter(
    "ha_importer_records", description="Records at import, by destination and outcome"
)
ocr_duration = meter.create_histogram(
    "ha_importer_ocr_duration", unit="s", description="Time to OCR one document (every pass)"
)
tool_failures = meter.create_counter(
    "ha_importer_tool_failures", description="pdftotext/pdftoppm/tesseract runs that failed"
)
import_failures = meter.create_counter(
    "ha_importer_import_failures", description="Imports that failed, by stage"
)

redact.allow("how", ("text_layer", "ocr", "fhir_json", "none"))
redact.allow("failure", ("missing", "timeout", "exit"))
redact.allow("stage", ("bundle", "follow_up", "http"))

_providers: list[Any] = []


def _enabled(signal: str) -> bool:
    if os.environ.get("OTEL_SDK_DISABLED", "").lower() == "true":
        return False
    if not (
        os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        or os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
    ):
        return False
    return os.environ.get(f"OTEL_{signal.upper()}_EXPORTER", "otlp").lower() != "none"


def _otlp(signal: str) -> Any:
    """The OTLP/HTTP exporter for ``signal`` when the environment asks for it."""
    if not _enabled(signal):
        return None
    protocol = os.environ.get("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    if protocol != "http/protobuf":
        log.warning("telemetry: only http/protobuf is bundled; ignoring the other protocol")
    if signal == "traces":
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        return OTLPSpanExporter()
    from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter

    return OTLPMetricExporter()


def setup(*, span_exporter: Any = None, metric_exporter: Any = None) -> None:
    """Start the providers the environment asks for (or the exporters given, for
    tests), each behind the redacting exporter. Safe to call without any."""
    from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource

    resource = Resource.create(
        {
            SERVICE_NAME: os.environ.get("OTEL_SERVICE_NAME", "ha-importer"),
            SERVICE_VERSION: __version__,
        }
    )
    span_exporter = span_exporter or _otlp("traces")
    metric_exporter = metric_exporter or _otlp("metrics")
    if span_exporter is not None:
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(redact.SpanExporter(span_exporter)))
        trace.set_tracer_provider(provider)
        _providers.append(provider)
    if metric_exporter is not None:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        interval = int(os.environ.get("OTEL_METRIC_EXPORT_INTERVAL", "30000"))
        reader = PeriodicExportingMetricReader(
            redact.MetricExporter(metric_exporter), export_interval_millis=interval
        )
        provider = MeterProvider(resource=resource, metric_readers=[reader], views=redact.views())
        metrics.set_meter_provider(provider)
        _providers.append(provider)
    log.info(
        "telemetry: traces %s, metrics %s",
        logs.Safe("on" if span_exporter else "off"),
        logs.Safe("on" if metric_exporter else "off"),
    )


def shutdown() -> None:
    """Flush and stop."""
    for provider in _providers:
        try:
            provider.force_flush()
            provider.shutdown()
        except Exception as exc:
            log.warning("telemetry: flush failed (%s)", logs.Safe(type(exc).__name__))
    _providers.clear()


@contextmanager
def running() -> Iterator[None]:
    """PHI-safe logging and telemetry for the life of the web app."""
    logs.setup()
    setup()
    try:
        yield
    finally:
        shutdown()


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """A span that records an exception and marks itself failed when one escapes.

    ``name`` is one of :data:`ha_importer.redact.SPAN_NAMES`; attributes are
    ``ha_importer.*`` counts, flags and registered enumerations (others are dropped
    on export)."""
    with tracer.start_as_current_span(
        name,
        attributes={k: v for k, v in attributes.items() if v is not None},
        record_exception=False,
        set_status_on_exception=False,
    ) as current:
        try:
            yield current
        except Exception as exc:
            fail(current, exc)
            raise


def fail(current: Span, exc: BaseException | None = None) -> None:
    """Mark ``current`` failed; with ``exc``, record it (only its type leaves)."""
    if exc is not None:
        current.record_exception(exc)
    current.set_status(Status(StatusCode.ERROR))


def in_context[T](fn: Callable[..., T]) -> Callable[..., T]:
    """``fn``, run in the current trace context wherever it is called (a worker thread)."""
    ctx = otel_context.get_current()

    def run(*args: Any, **kwargs: Any) -> T:
        token = otel_context.attach(ctx)
        try:
            return fn(*args, **kwargs)
        finally:
            otel_context.detach(token)

    return run


def instrument_http(client: httpx.Client) -> None:
    """Client spans for ``client``'s requests, unless every httpx call already has one
    (the global instrumentation, as phr_sync's own setup turns on)."""
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    if HTTPXClientInstrumentor().is_instrumented_by_opentelemetry:
        return
    HTTPXClientInstrumentor.instrument_client(client)


def counts(prefix: str, values: dict[str, int]) -> dict[str, int]:
    """``{"ha_importer.<prefix>.<key>": n}`` for span attributes."""
    return {f"ha_importer.{prefix}.{key}": n for key, n in values.items()}
