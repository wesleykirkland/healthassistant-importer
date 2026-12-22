"""Telemetry for tests: the real providers, set up once, exporting to memory.

``telemetry.setup`` is given in-memory exporters in place of OTLP, so what the
tests see is exactly what would be sent: every span and metric point has been
through the redacting exporters. OpenTelemetry allows one global provider per
process, so the first test that asks for it installs it for the rest of the run.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult, MetricsData
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from ha_importer import telemetry


class MemoryMetrics(MetricExporter):
    """Keeps every batch handed to it."""

    def __init__(self) -> None:
        super().__init__()
        self.batches: list[MetricsData] = []

    def export(
        self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs: Any
    ) -> MetricExportResult:
        self.batches.append(metrics_data)
        return MetricExportResult.SUCCESS

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return True

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        return None


class Otel:
    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.metrics = MemoryMetrics()
        telemetry.setup(span_exporter=self.spans, metric_exporter=self.metrics)
        self.providers = list(telemetry._providers)

    def clear(self) -> None:
        self.flush()
        self.spans.clear()
        self.metrics.batches.clear()

    def flush(self) -> None:
        for provider in self.providers:
            provider.force_flush()

    def finished(self) -> Sequence[ReadableSpan]:
        self.flush()
        return self.spans.get_finished_spans()

    def points(self) -> list[tuple[str, Any, dict[str, Any]]]:
        """(metric name, resource, attributes) of every point exported so far."""
        self.flush()
        return [
            (metric.name, rm.resource, dict(point.attributes or {}))
            for batch in self.metrics.batches
            for rm in batch.resource_metrics
            for sm in rm.scope_metrics
            for metric in sm.metrics
            for point in metric.data.data_points
        ]


_installed: list[Otel] = []


def installed() -> Otel:
    if not _installed:
        _installed.append(Otel())
    otel = _installed[0]
    otel.clear()
    return otel
