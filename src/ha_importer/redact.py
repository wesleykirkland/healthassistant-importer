"""What may leave the process in telemetry: an allowlist, applied at export.

Every span and every metric point passes through :class:`SpanExporter` /
:class:`MetricExporter` on its way to the OTLP exporter, whatever made it (our own
spans, phr_sync's, the FastAPI and httpx instrumentations). Nothing relies on a call
site behaving:

- **Attributes**: only the keys below are kept, every other one is dropped (a span
  says how many with ``ha_importer.redacted``). Our own ``ha_importer.*`` and
  phr_sync's ``phr_sync.*`` keys carry numbers and booleans; a string is kept only
  for an ``ha_importer.<enum>`` key whose value its owner registered with
  :func:`allow` (reader names, destinations, ...), else it becomes ``other``.
- **URLs**: scheme, host and path, with each path segment that is not a plain word
  replaced by ``{id}`` (the one after ``review`` by ``{batch_id}``); no query, no
  fragment, no user info. A server span's path is its route template.
- **Span names**: a name we or phr_sync use, or an HTTP method with a path template;
  any other name becomes ``<instrumentation scope> span``.
- **Events**: only ``exception``, with ``exception.type``; its message and stack
  trace are dropped (either can carry a value or a name). Status descriptions are
  dropped (the status code stays).
- **Resource**: ``service.*``, ``telemetry.sdk.*`` and the deployment environment.
- **Metrics**: a view keeps only the allowlisted attribute keys (so points aggregate
  on them alone); the exporter checks the values again and drops exemplars (which
  carry the attributes the view dropped).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from opentelemetry.sdk.metrics import export as metrics_export
from opentelemetry.sdk.metrics.view import View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace import export as trace_export
from opentelemetry.trace import Link, SpanKind, Status

HTTP_METHODS = frozenset(
    {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "CONNECT", "TRACE"}
)
OTHER = "other"
REDACTED = "ha_importer.redacted"

# The span names in use: ours (ha_importer.telemetry) and phr_sync's.
SPAN_NAMES = frozenset(
    {
        # ha_importer
        "read document",
        "run tool",
        "ocr",
        "ocr pass",
        "ocr consensus",
        "load existing records",
        "existing list",
        "plan records",
        "import document",
        "import bundle",
        "prepare biomarkers",
        "range new biomarkers",
        "catalog plan",
        "catalog apply",
        "catalog change",
        # phr_sync (v2.0.0)
        "phr-sync pass",
        "phr-sync source",
        "yourphr export",
        "yourphr sign-in",
        "yourphr sources",
        "transform",
        "health-assistant sign-in",
        "health-assistant medications",
        "health-assistant import",
        "health-assistant visits",
        "clinical events",
        "vaccinations",
        "documents",
    }
)

# Enumerations: attribute values an owner declared (allow). A span key is
# "ha_importer.<name>", a metric key the bare "<name>".
ENUMS: dict[str, frozenset[str]] = {}


def allow(name: str, values: Iterable[str]) -> None:
    """Declare the values the ``name`` enumeration takes (more can be added later)."""
    ENUMS[name] = ENUMS.get(name, frozenset()) | frozenset(values)


# Metric attribute keys: the enumerations our instruments use, and the HTTP ones.
METRIC_ENUMS = frozenset({"reader", "how", "destination", "outcome", "tool", "failure", "stage"})

_METHOD_KEYS = frozenset({"http.method", "http.request.method"})
_NUMBER_KEYS = frozenset(
    {"http.status_code", "http.response.status_code", "server.port", "net.host.port"}
)
_HOST_KEYS = frozenset({"server.address", "http.host", "net.host.name", "net.peer.name"})
_TOKEN_KEYS = frozenset(
    {"http.scheme", "url.scheme", "http.flavor", "network.protocol.version", "error.type"}
)
_URL_KEYS = frozenset({"http.url", "url.full"})
_ROUTE_KEY = "http.route"
# A request's own path, which a server span replaces with its route template.
_REQUEST_PATH_KEYS = frozenset({"http.target", "url.path"})
_PATH_KEYS = _REQUEST_PATH_KEYS | {_ROUTE_KEY}
_HTTP_KEYS = _METHOD_KEYS | _NUMBER_KEYS | _HOST_KEYS | _TOKEN_KEYS | _URL_KEYS | _PATH_KEYS
METRIC_KEYS = METRIC_ENUMS | (_HTTP_KEYS - _URL_KEYS - _REQUEST_PATH_KEYS)

_RESOURCE_KEYS = frozenset(
    {
        "service.name",
        "service.version",
        "service.namespace",
        "service.instance.id",
        "deployment.environment",
        "deployment.environment.name",
        "telemetry.sdk.language",
        "telemetry.sdk.name",
        "telemetry.sdk.version",
    }
)

_OWN_KEY = re.compile(r"(?:ha_importer|phr_sync)(?:\.[a-z0-9_]+)+")
_TOKEN = re.compile(r"[A-Za-z0-9_.\-]{1,64}")
_HOST = re.compile(r"[A-Za-z0-9.\-]{1,253}(?::\d{1,5})?")
# A path segment kept as is: a word (letters, joined by - _ .), a version, a template.
_WORD = re.compile(r"[a-z]+(?:[-_.][a-z]+)*|v\d{1,3}|\{[a-z_]{1,32}\}")
_HEX = re.compile(r"[a-f]{8,}")
_NAMED_AFTER = {"review": "{batch_id}"}
_SPAN_NAME = re.compile(r"(?P<method>[A-Z]+)(?: (?P<path>/\S*))?(?P<rest> http (?:send|receive))?")
_SCOPE = re.compile(r"[A-Za-z0-9_.]{1,100}")


def template_path(path: str) -> str:
    """``path`` without query or fragment, every segment that is not a word as ``{id}``."""
    path = path.split("?", 1)[0].split("#", 1)[0]
    out: list[str] = []
    for segment in path.split("/"):
        named = _NAMED_AFTER.get(out[-1]) if out else None
        if named and segment:
            out.append(named)
        elif not segment or (_WORD.fullmatch(segment) and not _HEX.fullmatch(segment)):
            out.append(segment)
        else:
            out.append("{id}")
    return "/".join(out)


def clean_url(url: str) -> str:
    """Scheme, host (and port) and templated path: no user info, query or fragment."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
    except ValueError:
        return template_path(url)
    if not (parts.scheme and host):
        return template_path(url)
    return f"{parts.scheme}://{host}{port}{template_path(parts.path)}"


def _enum(name: str, value: Any) -> str:
    return value if isinstance(value, str) and value in ENUMS.get(name, ()) else OTHER


def _http_value(key: str, value: Any) -> Any:
    """An HTTP attribute's value, made safe; None drops it."""
    if key in _METHOD_KEYS:
        return value if value in HTTP_METHODS else "_OTHER"
    if key in _NUMBER_KEYS:
        return value if isinstance(value, int) and not isinstance(value, bool) else None
    if not isinstance(value, str):
        return None
    if key in _URL_KEYS:
        return clean_url(value)
    if key in _PATH_KEYS:
        return template_path(value)
    pattern = _HOST if key in _HOST_KEYS else _TOKEN
    return value if pattern.fullmatch(value) else None


def _own_value(key: str, value: Any) -> Any:
    if isinstance(value, bool | int | float):
        return value
    name = key.removeprefix("ha_importer.")
    if name in ENUMS and key != name:
        return _enum(name, value)
    return None


def clean_attributes(attributes: Mapping[str, Any] | None) -> tuple[dict[str, Any], int]:
    """The span attributes that may leave, and how many were dropped."""
    out: dict[str, Any] = {}
    dropped = 0
    for key, value in (attributes or {}).items():
        if key in _HTTP_KEYS:
            safe = _http_value(key, value)
        elif _OWN_KEY.fullmatch(key):
            safe = _own_value(key, value)
        else:
            safe = None
        if safe is None:
            dropped += 1
        else:
            out[key] = safe
    return out, dropped


def metric_attributes(attributes: Mapping[str, Any] | None) -> dict[str, Any]:
    """A metric point's attributes that may leave."""
    out: dict[str, Any] = {}
    for key, value in (attributes or {}).items():
        if key in METRIC_ENUMS:
            out[key] = _enum(key, value)
        elif key in METRIC_KEYS and (safe := _http_value(key, value)) is not None:
            out[key] = safe
    return out


def clean_resource(resource: Resource) -> Resource:
    kept = {k: v for k, v in resource.attributes.items() if k in _RESOURCE_KEYS}
    return Resource(kept, resource.schema_url)


def span_name(name: str, scope: str) -> str:
    """``name`` when it is one in use or an HTTP template; else the scope's span."""
    if name in SPAN_NAMES:
        return name
    match = _SPAN_NAME.fullmatch(name)
    if match and (match["method"] in HTTP_METHODS or match["method"] == "HTTP"):
        path = f" {template_path(match['path'])}" if match["path"] else ""
        return f"{match['method']}{path}{match['rest'] or ''}"
    return f"{scope if _SCOPE.fullmatch(scope) else 'unknown'} span"


def _events(events: Sequence[Event]) -> list[Event]:
    out = []
    for event in events:
        if event.name != "exception":
            continue
        kind = str((event.attributes or {}).get("exception.type", ""))
        attrs = {"exception.type": kind} if _TOKEN.fullmatch(kind) else {}
        out.append(Event("exception", attrs, event.timestamp))
    return out


def _server_paths(attrs: dict[str, Any]) -> None:
    """A server span's target and URL as its route template (no request path)."""
    route = attrs.get(_ROUTE_KEY)
    for key in _REQUEST_PATH_KEYS & attrs.keys():
        attrs[key] = route
    for key in _URL_KEYS & attrs.keys():
        parts = urlsplit(attrs[key])
        attrs[key] = f"{parts.scheme}://{parts.netloc}{route}" if parts.netloc else route


def redact_span(span: ReadableSpan) -> ReadableSpan:
    """The span as it may leave the process."""
    attrs, dropped = clean_attributes(span.attributes)
    if span.kind is SpanKind.SERVER and _ROUTE_KEY in attrs:
        _server_paths(attrs)
    if dropped:
        attrs[REDACTED] = dropped
    scope = span.instrumentation_scope.name if span.instrumentation_scope else ""
    return ReadableSpan(
        name=span_name(span.name, scope),
        context=span.context,
        parent=span.parent,
        resource=clean_resource(span.resource),
        attributes=attrs,
        events=_events(span.events),
        links=[Link(link.context) for link in span.links],
        kind=span.kind,
        status=Status(span.status.status_code),
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class SpanExporter(trace_export.SpanExporter):
    """Redacts every span, then hands it to ``inner``."""

    def __init__(self, inner: trace_export.SpanExporter) -> None:
        self.inner = inner

    def export(self, spans: Sequence[ReadableSpan]) -> trace_export.SpanExportResult:
        return self.inner.export([redact_span(s) for s in spans])

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


def _points(data: Any) -> Any:
    points = [
        replace(p, attributes=metric_attributes(p.attributes), exemplars=[])
        for p in data.data_points
    ]
    return replace(data, data_points=points)


def redact_metrics(data: metrics_export.MetricsData) -> metrics_export.MetricsData:
    """The metrics as they may leave the process."""
    return metrics_export.MetricsData(
        resource_metrics=[
            replace(
                rm,
                resource=clean_resource(rm.resource),
                scope_metrics=[
                    replace(sm, metrics=[replace(m, data=_points(m.data)) for m in sm.metrics])
                    for sm in rm.scope_metrics
                ],
            )
            for rm in data.resource_metrics
        ]
    )


class MetricExporter(metrics_export.MetricExporter):
    """Redacts every point, then hands the batch to ``inner``."""

    def __init__(self, inner: metrics_export.MetricExporter) -> None:
        super().__init__(
            preferred_temporality=inner._preferred_temporality,
            preferred_aggregation=inner._preferred_aggregation,
        )
        self.inner = inner

    def export(
        self,
        metrics_data: metrics_export.MetricsData,
        timeout_millis: float = 10_000,
        **kwargs: Any,
    ) -> metrics_export.MetricExportResult:
        return self.inner.export(
            redact_metrics(metrics_data), timeout_millis=timeout_millis, **kwargs
        )

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self.inner.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs: Any) -> None:
        self.inner.shutdown(timeout_millis=timeout_millis, **kwargs)


def views() -> list[View]:
    """Every instrument aggregates on the allowlisted metric keys alone."""
    return [View(instrument_name="*", attribute_keys=set(METRIC_KEYS))]
