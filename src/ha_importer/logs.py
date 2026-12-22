"""PHI-safe logging: stdout, ids, counts and statuses only.

One handler on the root logger writes every line; its filter decides what a line
may say, whatever logged it:

- ``ha_importer``, ``uvicorn`` and ``opentelemetry`` keep their message format;
  each argument must be a number, a boolean or a :class:`Safe` string (a route
  template, an exception type), else it is printed as ``<redacted>``.
- ``uvicorn.access`` lines name the method, the path (no query string; the batch id
  as ``{batch_id}``, other ids as ``{id}``) and the status, not the client address.
- Every other logger's message is withheld: only its name and level are printed.
- No traceback and no exception message is ever printed: only the exception type.

phr_sync's lines (they name doctors and records) are not passed on at all: the
import keeps them for its result page (ha_importer.importer) and logs a count.
While a span is active, each line ends with ``trace_id=<hex>``.
"""

from __future__ import annotations

import copy
import logging
import sys
from collections.abc import Mapping
from typing import Any

from opentelemetry import trace

from ha_importer.redact import template_path

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s%(trace)s"
_TRUSTED = ("ha_importer", "uvicorn", "opentelemetry")
_QUIET = ("httpx", "httpcore", "phr_sync")
REDACTED = "<redacted>"


class Safe(str):
    """A string that may be logged as is (a route template, a type name, an enum)."""

    __slots__ = ()


def _under(name: str, roots: tuple[str, ...]) -> bool:
    return any(name == root or name.startswith(f"{root}.") for root in roots)


def _arg(value: Any) -> Any:
    if isinstance(value, Safe | bool | int | float):
        return value
    return REDACTED


def _access(args: Any) -> tuple[Any, ...]:
    """uvicorn's access line arguments: (client, method, path, http version, status)."""
    if not (isinstance(args, tuple) and len(args) == 5):
        return (REDACTED,) * 5
    _client, method, path, version, status = args
    return ("-", str(method)[:10], template_path(str(path)), str(version)[:5], _arg(status))


class PhiSafe(logging.Filter):
    """Rewrites each record into what may be printed (see the module docstring)."""

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:
        # A copy: other handlers (the import's capture, a test's) keep the original.
        record = copy.copy(record)
        exc = record.exc_info[0] if record.exc_info and record.exc_info[0] else None
        record.exc_info = record.exc_text = record.stack_info = None
        if record.name == "uvicorn.access":
            record.args = _access(record.args)
        elif _under(record.name, _TRUSTED) and isinstance(record.msg, str):
            args = record.args
            record.args = (
                {k: _arg(v) for k, v in args.items()}  # logging's %(name)s form
                if isinstance(args, Mapping)
                else tuple(_arg(a) for a in args or ())
            )
        else:
            record.msg, record.args = "(message withheld)", None
        if exc is not None:
            record.msg, record.args = f"{record.getMessage()} [{exc.__name__}]", None
        return record


class TraceStamp(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        ctx = trace.get_current_span().get_span_context()
        record.trace = f" trace_id={ctx.trace_id:032x}" if ctx.is_valid else ""
        return True


def handler(stream: Any = None) -> logging.Handler:
    """The one handler: ``stream`` (stdout), PHI-safe, trace-stamped."""
    out = logging.StreamHandler(stream or sys.stdout)
    out.addFilter(PhiSafe())
    out.addFilter(TraceStamp())
    out.setFormatter(logging.Formatter(FORMAT))
    out.set_name("ha_importer")
    return out


def setup(stream: Any = None) -> logging.Handler:
    """Route every log line through :func:`handler`; idempotent."""
    root = logging.getLogger()
    for existing in root.handlers:
        if existing.get_name() == "ha_importer":
            return existing
    for name in _QUIET:
        logging.getLogger(name).setLevel(logging.WARNING)
    # phr_sync's lines stay with the import (its result page), never on stdout.
    logging.getLogger("phr_sync").propagate = False
    out = handler(stream)
    root.addHandler(out)
    root.setLevel(logging.INFO)
    logging.getLogger("ha_importer").setLevel(logging.INFO)
    return out
