"""ha-importer: the web app, plus a dry run, a self-check and local tools.

ha-importer serve [--host 127.0.0.1] [--port 8765]   the web app (needs LOINC's table)
ha-importer read FILE... [--source ID] [--json]      what would be imported (sends nothing)
ha-importer check                                    config, tools, LOINC; exit 2 when unusable
ha-importer loinc build SOURCE [-o OUTPUT]           LOINC's table, from loinc.org's download
ha-importer catalog plan [-o PLAN]                   how to tidy the biomarker catalog
ha-importer catalog apply [PLAN] [--yes]             do what the plan ticks
ha-importer --version
"""

from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import sys
import tomllib
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from phr_sync.clients import HealthAssistant, SyncError

from ha_importer import __version__, catalog, health, logs, loinc, preview, readers, telemetry
from ha_importer.config import ConfigError, Settings, config_path, load
from ha_importer.document import Document, ReadError, missing_tools
from ha_importer.model import Extraction
from ha_importer.preview import DocumentPlan


def _settings(args: argparse.Namespace) -> Settings:
    return load(args.config)


log = logging.getLogger("ha_importer.cli")
# How the catalog commands reach Health Assistant (tests put a fake here).
TRANSPORT: httpx.BaseTransport | None = None


def _check_loinc(configured: str) -> list[str]:
    """LOINC's table, read, and the codes of ours it does not have or has retired."""
    try:
        table = loinc.require(configured)
    except loinc.LoincError as exc:
        return [f"loinc_table: {exc}"]
    print(f"loinc: {table.path}: {table.label}")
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
    if settings is not None:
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


def _loinc_problem(table: str) -> str:
    """Why LOINC's table cannot be used ("" when it can)."""
    try:
        loinc.require(table)
    except loinc.LoincError as exc:
        return str(exc)
    return ""


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from ha_importer import telemetry
    from ha_importer.web import create_app

    settings = _settings(args)
    problem = _loinc_problem(settings.loinc_table)
    if problem:
        # Before the port is bound: the app does not run without LOINC's table.
        logs.setup()
        log.error("cannot start: %s", logs.Safe(problem))
        return 2
    print(f"healthassistant-importer {__version__} on http://{args.host}:{args.port}")
    # PHI-safe logs on stdout (uvicorn's included: log_config=None) and OTLP when set.
    with telemetry.running():
        app = create_app(settings)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info", log_config=None)
    return 0


def cmd_loinc_build(args: argparse.Namespace) -> int:
    output = Path(args.output).expanduser() if args.output else loinc.default_path()
    print(f"reading {args.source} ...")
    try:
        meta, seconds, size = loinc.timed_build(args.source, output)
    except loinc.LoincError as exc:
        print(f"loinc build: {exc}", file=sys.stderr)
        return 2
    print(
        f"wrote {output}: LOINC {meta.version or '(version unknown)'}, {meta.rows:,} codes, "
        f"{size / 1e6:.1f} MB, in {seconds:.1f} s"
    )
    if args.output:
        print(f"point the app at it: loinc_table = {str(output)!r} (or HA_IMPORTER_LOINC)")
    return 0


# ---- the biomarker catalog ---------------------------------------------------------------


def default_plan() -> Path:
    return loinc.default_path().with_name("catalog-plan.toml")


def _sign_in(settings: Settings, email: str | None) -> HealthAssistant:
    """A Manager's session: the email from --email or asked for, the password from
    HA_PASSWORD or asked for (never echoed, logged or kept)."""
    email = (email or input("Health Assistant email: ")).strip()
    password = os.environ.get("HA_PASSWORD") or getpass.getpass("Password: ")
    return health.sign_in(settings, email, password, TRANSPORT)


def _table(settings: Settings) -> loinc.Table | None:
    try:
        return loinc.require(settings.loinc_table)
    except loinc.LoincError as exc:
        print(f"catalog: {exc}", file=sys.stderr)
        return None


def _show_change(c: catalog.Change) -> None:
    tick = "x" if c.apply else " "
    readings = "" if c.readings < 0 else f", {c.readings} readings"
    print(f"[{tick}] {c.kind}: {c.before} -> {c.after}{readings}")
    print(f"      why: {c.why}" + (f"; category: {c.category}" if c.category else ""))
    for w in c.warnings:
        print(f"      warning: {w}")


def _optional(read, ha: HealthAssistant, empty: Any, warning: str) -> Any:
    try:
        return read(ha)
    except (SyncError, httpx.HTTPError, ValueError) as exc:
        print(f"warning: {warning} ({exc})", file=sys.stderr)
        return empty


def _read_for_plan(ha: HealthAssistant) -> dict[str, Any]:
    """What the plan is made from; all but the catalog itself may fail (with less in
    the plan, said on stderr)."""
    return {
        "catalog": catalog.read_catalog(ha),
        "observations": _optional(catalog.read_observations, ha, None, "readings not counted"),
        "concepts": _optional(catalog.read_concepts, ha, {}, "categories set by name"),
        "units": _optional(catalog.read_units, ha, {}, "no reference ranges proposed"),
        "system_admin": _optional(
            catalog.is_system_admin, ha, False, "role not read: no merges into system biomarkers"
        ),
    }


def cmd_catalog_plan(args: argparse.Namespace) -> int:
    settings = _settings(args)
    table = _table(settings)
    if table is None:
        return 2
    out = Path(args.output).expanduser() if args.output else default_plan()
    with _session(settings, args.email) as ha:
        read = _read_for_plan(ha)
    plan = catalog.plan(table=table, **read)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.touch(mode=0o600, exist_ok=True)
    out.chmod(0o600)  # names the household's tests: the person's eyes only
    out.write_text(catalog.dumps(plan, settings.ha_url), encoding="utf-8")
    for change in plan.changes:
        _show_change(change)
    for why, names in plan.left_alone.items():
        print(f"\n{why} ({len(names)}):")
        for name in names:
            print(f"  {name}")
    ticked = sum(1 for c in plan.changes if c.apply)
    print(f"\n{len(plan.changes)} changes ({ticked} ticked), using {plan.loinc}. Plan: {out}")
    print("Edit `apply` in it if you like, then run `ha-importer catalog apply`.")
    return 0


class _session:
    """Signed in for the length of a ``with``; telemetry and PHI-safe logs on stderr."""

    def __init__(self, settings: Settings, email: str | None) -> None:
        self.settings, self.email = settings, email

    def __enter__(self) -> HealthAssistant:
        logs.setup(sys.stderr)
        self.ha = _sign_in(self.settings, self.email)
        telemetry.setup()
        return self.ha

    def __exit__(self, *exc: object) -> None:
        self.ha.close()
        telemetry.shutdown()


def _load_plan(path: Path) -> tuple[list[catalog.Change], dict]:
    try:
        return catalog.loads(tomllib.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError) as exc:  # TOMLDecodeError is a ValueError
        raise ConfigError([f"{path}: not a plan this version wrote ({exc})"]) from exc


def cmd_catalog_apply(args: argparse.Namespace) -> int:
    settings = _settings(args)
    path = Path(args.plan).expanduser() if args.plan else default_plan()
    changes, meta = _load_plan(path)
    if meta.get("ha_url") != settings.ha_url:
        print(f"the plan is for {meta.get('ha_url')}, not {settings.ha_url}", file=sys.stderr)
        return 2
    ticked = [c for c in changes if c.apply]
    if not ticked:
        print("nothing ticked in the plan")
        return 0
    for change in ticked:
        _show_change(change)
    if not args.yes and input(f"Apply these {len(ticked)} changes? [y/N] ").lower() != "y":
        print("nothing changed")
        return 1
    with _session(settings, args.email) as ha:
        if catalog.fingerprint(map(catalog.Row.of, catalog.read_catalog(ha))) != meta.get(
            "fingerprint"
        ):
            print("note: the catalog changed since the plan; each change is checked on its own")
        results = catalog.apply(ha, ticked)
        left = catalog.check_unlinked(ha, results)
    for r in results:
        detail = f": {r.detail}" if r.detail else ""
        print(f"{r.outcome:>8}  {r.change.kind}: {r.change.before} -> {r.change.after}{detail}")
    bad = [r for r in results if r.outcome in ("failed", "mismatch", "stale")]
    if left:
        print(f"WARNING: {left} readings of the merged names have no biomarker: run apply again")
    print(f"{len(results) - len(bad)} of {len(results)} changes done or already done.")
    return 1 if bad or left else 0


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

    loinc_cmd = sub.add_parser("loinc", help="LOINC's table").add_subparsers(
        dest="loinc_command", required=True
    )
    build = loinc_cmd.add_parser(
        "build", help="build the table from LOINC's zip, its folder or Loinc.csv"
    )
    build.add_argument("source", help="Loinc_<version>.zip from loinc.org, or what it unpacks to")
    build.add_argument("-o", "--output", help=f"default: {loinc.default_path()}")
    build.set_defaults(run=cmd_loinc_build)

    cat = sub.add_parser("catalog", help="tidy Health Assistant's biomarker catalog")
    cat_cmd = cat.add_subparsers(dest="catalog_command", required=True)
    plan = cat_cmd.add_parser("plan", help="work out the changes and write them to a plan file")
    plan.add_argument("-o", "--output", help=f"default: {default_plan()}")
    plan.add_argument("--email", help="a Manager account's email (asked for when not given)")
    plan.set_defaults(run=cmd_catalog_plan)
    apply = cat_cmd.add_parser("apply", help="apply the changes the plan file ticks")
    apply.add_argument("plan", nargs="?", help=f"default: {default_plan()}")
    apply.add_argument("--yes", action="store_true", help="do not ask before changing anything")
    apply.add_argument("--email", help="a Manager account's email (asked for when not given)")
    apply.set_defaults(run=cmd_catalog_apply)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.run(args)
    except ConfigError as exc:
        for problem in exc.problems:
            print(f"config: {problem}", file=sys.stderr)
        return 2
    except SyncError as exc:  # signing in, or reading the catalog
        print(f"Health Assistant: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
