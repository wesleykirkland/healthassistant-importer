"""ha-importer: the web app, plus a dry run and a self-check from the command line.

ha-importer serve [--host 127.0.0.1] [--port 8765]   the web app
ha-importer read FILE... [--source ID] [--json]      what would be imported (sends nothing)
ha-importer check                                    config, tools, LOINC; exit 2 when unusable
ha-importer --version
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path

from ha_importer import __version__, loinc, preview, readers
from ha_importer.config import ConfigError, Settings, config_path, load
from ha_importer.document import Document, ReadError, missing_tools
from ha_importer.model import Extraction
from ha_importer.preview import DocumentPlan


def _settings(args: argparse.Namespace) -> Settings:
    return load(args.config)


def _check_loinc(path: str) -> list[str]:
    """LOINC's table, read, and the codes of ours it does not have or has retired."""
    try:
        table = loinc.load(path)
    except loinc.LoincError as exc:
        return [f"loinc_table: {exc}"]
    print(f"loinc: {path} ({len(table)} codes)")
    for p in loinc.problems(table):
        print(f"warning: loinc: {p}")
    return []


def cmd_check(args: argparse.Namespace) -> int:
    problems = []
    try:
        settings = _settings(args)
    except ConfigError as exc:
        problems.extend(f"config: {p}" for p in exc.problems)
        settings = None
    if settings is not None and not settings.ha_url:
        problems.append("ha_url is not set (config file or HA_URL)")
    problems.extend(f"missing tool {t}" for t in missing_tools())
    print(f"config: {config_path(args.config)}")
    if settings is not None and settings.loinc_table:
        problems.extend(_check_loinc(settings.loinc_table))
    for p in problems:
        print(f"problem: {p}")
    if not problems:
        print("ok")
    return 2 if problems else 0


def _as_json(path: Path, extraction: Extraction, plan: DocumentPlan, resources: bool) -> dict:
    return {
        "file": str(path),
        "reader": extraction.reader,
        "kind": extraction.kind,
        "title": extraction.title,
        "date": extraction.date,
        "how_read": extraction.how_read,
        "patient": asdict(extraction.patient),
        "records": [
            {
                "section": r.item.section,
                "label": r.item.label,
                "value": r.item.value,
                "destination": r.destination,
                "imported": r.imported,
                "reason": r.reason,
                "issues": [asdict(i) for i in r.item.issues],
                "resource": r.item.resource if resources else None,
            }
            for r in plan.rows
        ],
        "skipped": [asdict(s) for s in extraction.skipped],
    }


def _print_text(path: Path, extraction: Extraction, plan: DocumentPlan) -> None:
    print(f"== {path.name}: {extraction.kind} {extraction.title} {extraction.date}".rstrip())
    print(f"   read by {extraction.reader} ({extraction.how_read})")
    for r in plan.rows:
        mark = "+" if r.imported else "-"
        where = r.destination if r.imported else f"not imported: {r.reason}"
        print(f" {mark} {r.item.section} | {r.item.label} | {r.item.value} -> {where}")
        for issue in r.item.issues:
            print(f"     {issue.level}: {issue.message}")
    for s in extraction.skipped:
        print(f"   not a record: {s.section}: {s.reason}")


def cmd_read(args: argparse.Namespace) -> int:
    settings = _settings(args)
    source = settings.source(args.source) if args.source else settings.sources[0]
    if source is None:
        print(f"no source {args.source!r} in the config", file=sys.stderr)
        return 2
    status = 0
    out = []
    for name in args.files:
        path = Path(name)
        try:
            extraction = readers.read(Document(path.name, path.read_bytes()), source, settings)
        except (OSError, ReadError, ValueError) as exc:
            print(f"{path}: {exc}", file=sys.stderr)
            status = 1
            continue
        plan = preview.plan(extraction)
        if args.json:
            out.append(_as_json(path, extraction, plan, args.resources))
        else:
            _print_text(path, extraction, plan)
    if args.json:
        print(json.dumps(out, indent=2))
    return status


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from ha_importer import telemetry
    from ha_importer.web import create_app

    settings = _settings(args)
    print(f"healthassistant-importer {__version__} on http://{args.host}:{args.port}")
    # PHI-safe logs on stdout (uvicorn's included: log_config=None) and OTLP when set.
    with telemetry.running():
        app = create_app(settings)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", log_config=None)
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ha-importer", description=__doc__.split("\n")[0])
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    p.add_argument("--config", help="config file (default: HA_IMPORTER_CONFIG or ~/.config/...)")
    sub = p.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="run the web app")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.set_defaults(run=cmd_serve)
    read = sub.add_parser("read", help="show what would be imported from files (sends nothing)")
    read.add_argument("files", nargs="+")
    read.add_argument("--source", help="source id from the config (default: the first)")
    read.add_argument("--json", action="store_true", help="JSON instead of text")
    read.add_argument("--resources", action="store_true", help="with --json: include the FHIR")
    read.set_defaults(run=cmd_read)
    check = sub.add_parser("check", help="check the config and tools; exit 2 when unusable")
    check.set_defaults(run=cmd_check)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.run(args)
    except ConfigError as exc:
        for problem in exc.problems:
            print(f"config: {problem}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
