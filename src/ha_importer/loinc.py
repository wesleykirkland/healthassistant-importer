"""LOINC's table, built once on your own machine and read by the app.

LOINC is free but downloaded only through loinc.org's login
(https://loinc.org/downloads/), as a ~90 MB zip that unpacks to over 1 GB. So the app
never downloads, unpacks or converts anything itself. You run
``ha-importer loinc build Loinc_<version>.zip`` (:func:`build`) once per release; it
reads ``LoincTable/Loinc.csv`` straight out of the zip (or from the extracted folder,
or the CSV itself) and writes a SQLite file with only the columns used here: about
112,000 rows, ~22 MB, one per code under its primary key. The app opens that file
read-only (``loinc_table`` in the config or HA_IMPORTER_LOINC, else
:func:`default_path`), loads nothing up front, and looks each code up with one
indexed query. ``ha-importer serve`` refuses to start without it.

With it:

- ``ha-importer check`` checks every code in ha_importer.codes against it;
- a FHIR file's LOINC-coded resource that has no words of its own is shown by
  LOINC's name, and a code LOINC does not have, or has deprecated, is pointed out;
- a reading's new biomarker is created with a proper name and category, and the
  catalog cleanup names, files and merges household biomarkers by LOINC's parts of
  each code (ha_importer.biomarkers, ha_importer.catalog).

The table never sets which code a printed lab name gets: LOINC has dozens of
"Sodium" codes (serum, urine, 24-hour urine, ...), so that stays in codes.TESTS.
"""

from __future__ import annotations

import csv
import io
import os
import re
import sqlite3
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from typing import TextIO
from urllib.parse import quote

from ha_importer import codes

# Statuses a code can be used under; LOINC's others are DISCOURAGED and DEPRECATED.
USABLE = ("ACTIVE", "TRIAL")
# The schema the app reads. A file built by another version of the app (another
# schema) is refused with "run `ha-importer loinc build`", never half-read.
SCHEMA = "1"
FILE_NAME = "loinc.sqlite"
DOWNLOAD = "https://loinc.org/downloads/"
REBUILD = "build it with `ha-importer loinc build Loinc_<version>.zip`"
# Columns of Loinc.csv the build needs; the rest are optional.
_REQUIRED = ("LOINC_NUM", "LONG_COMMON_NAME", "STATUS")
_MEMBER = "LoincTable/Loinc.csv"


class LoincError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Term:
    """One LOINC code with the parts of its name ha_importer uses.

    LOINC names a test by six parts: what is measured (``component``), which kind of
    quantity (``property``: MCnc mass concentration, SCnc substance, ...), over what
    time (``time``: Pt a point in time, 24H), in what (``system``: Ser/Plas, Urine,
    Bld, ^Patient), on what scale (``scale``: Qn quantitative, Ord, Nom) and by
    which method (often none)."""

    code: str
    name: str  # LONG_COMMON_NAME: "Sodium [Moles/volume] in Serum or Plasma"
    status: str  # ACTIVE, TRIAL, DISCOURAGED or DEPRECATED
    ucum: str = ""  # EXAMPLE_UCUM_UNITS, often empty
    short: str = ""  # SHORTNAME: "Sodium SerPl-sCnc"
    display: str = ""  # DisplayName: "Sodium [Moles/Vol]"
    consumer: str = ""  # CONSUMER_NAME, mostly empty
    component: str = ""
    property: str = ""
    time: str = ""
    system: str = ""
    scale: str = ""
    method: str = ""
    klass: str = ""  # CLASS: CHEM, HEM/BC, UA, BDYWGT.ATOM, ...
    classtype: int = 0  # 1 laboratory, 2 clinical, 3 claims attachments, 4 surveys
    rank: int = 0  # COMMON_TEST_RANK: 1 the most often ordered, 0 unranked


# CSV column -> Term field, in the order the table stores them.
_COLUMNS = {
    "LOINC_NUM": "code",
    "LONG_COMMON_NAME": "name",
    "STATUS": "status",
    "EXAMPLE_UCUM_UNITS": "ucum",
    "SHORTNAME": "short",
    "DisplayName": "display",
    "CONSUMER_NAME": "consumer",
    "COMPONENT": "component",
    "PROPERTY": "property",
    "TIME_ASPCT": "time",
    "SYSTEM": "system",
    "SCALE_TYP": "scale",
    "METHOD_TYP": "method",
    "CLASS": "klass",
    "CLASSTYPE": "classtype",
    "COMMON_TEST_RANK": "rank",
}
_NUMBERS = frozenset({"classtype", "rank"})
assert tuple(_COLUMNS.values()) == tuple(f.name for f in fields(Term))


def check_digit_ok(code: str) -> bool:
    """Whether a LOINC code ends in the right check digit (LOINC's mod-10 rule), so
    a mistyped code is caught without LOINC's table."""
    body, dash, check = code.partition("-")
    if not (dash and body.isdigit() and check.isdigit() and len(check) == 1):
        return False
    total = 0
    for i, ch in enumerate(reversed(body)):
        d = int(ch) * (1 if i % 2 else 2)
        total += d // 10 + d % 10
    return (10 - total % 10) % 10 == int(check)


def default_path(env: dict[str, str] | None = None) -> Path:
    """Where ``ha-importer loinc build`` writes and the app looks when ``loinc_table``
    names nothing: $XDG_DATA_HOME/healthassistant-importer/loinc.sqlite."""
    e = os.environ if env is None else env
    base = Path(e.get("XDG_DATA_HOME") or "~/.local/share").expanduser()
    return base / "healthassistant-importer" / FILE_NAME


# ---- building the table (the command line, on your own machine) -----------------------


@dataclass(frozen=True)
class Meta:
    """What a built table says about itself."""

    version: str  # LOINC's release ("2.83"), or "" when it could not be told
    source: str  # the file name it was built from
    built_at: str  # ISO 8601, UTC
    rows: int


def _number(text: str) -> int:
    return int(text) if text.strip().isdigit() else 0


def _version_key(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text)[:2])


class _Rows:
    """The rows of a Loinc.csv as Term field tuples, noting the newest
    VersionLastChanged (the release, when the file name does not say)."""

    def __init__(self, f: TextIO) -> None:
        self.reader = csv.reader(f)
        header = next(self.reader, None) or []
        missing = [c for c in _REQUIRED if c not in header]
        if missing:
            raise LoincError(f"not LOINC's Loinc.csv: it has no {', '.join(missing)} column")
        self.index = [header.index(c) if c in header else -1 for c in _COLUMNS]
        self.numbers = [f in _NUMBERS for f in _COLUMNS.values()]
        self.changed = header.index("VersionLastChanged") if "VersionLastChanged" in header else -1
        self.newest = ""

    def __iter__(self) -> Iterator[tuple[str | int, ...]]:
        width = max(self.index) + 1
        for row in self.reader:
            if len(row) < width:
                continue  # a blank or broken line: LOINC's file has none
            if self.changed >= 0 and _version_key(row[self.changed]) > _version_key(self.newest):
                self.newest = row[self.changed]
            yield tuple(
                (_number(row[i]) if number else row[i]) if i >= 0 else (0 if number else "")
                for i, number in zip(self.index, self.numbers, strict=True)
            )


@contextmanager
def _csv_in(source: Path) -> Iterator[TextIO]:
    """Loinc.csv, from the zip (read from the member, nothing extracted: the zip's
    AccessoryFiles are never touched), the extracted folder, or the file itself."""
    if source.is_dir():
        found = source / _MEMBER
        if not found.is_file():
            raise LoincError(f"no {_MEMBER} in the folder")
        source = found
    if source.suffix.lower() != ".zip":
        with source.open(encoding="utf-8-sig", newline="") as f:
            yield f
        return
    with zipfile.ZipFile(source) as z:
        name = next((n for n in z.namelist() if n.endswith(_MEMBER)), None)
        if name is None:
            raise LoincError(f"no {_MEMBER} in the zip")
        with z.open(name) as raw:
            yield io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")


def _version_from_name(source: Path) -> str:
    """The release in the download's name: Loinc_2.83.zip, Loinc_2.83/."""
    for part in (source.name, *(p.name for p in source.parents)):
        found = re.search(r"loinc[_ -]?(\d+\.\d+)", part, re.IGNORECASE)
        if found:
            return found[1]
    return ""


_CREATE = f"""
CREATE TABLE terms ({
    ", ".join(f"{f} {'INTEGER' if f in _NUMBERS else 'TEXT'} NOT NULL" for f in _COLUMNS.values())
}, PRIMARY KEY (code)) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def build(source: str | Path, output: str | Path) -> Meta:
    """Write LOINC's table, from ``source`` (the zip, its folder or Loinc.csv), to
    the SQLite file ``output``: built beside it under a temporary name and moved
    into place, so a reader never sees half a file."""
    src = Path(source).expanduser()
    out = Path(output).expanduser()
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".loinc-", suffix=".sqlite", dir=out.parent)
    os.close(fd)
    try:
        meta = _write(src, Path(tmp))
        # Read by the app, maybe as another user (a container's). LOINC's public
        # reference data, nothing private: readable by all on purpose.
        os.chmod(tmp, 0o644)  # NOSONAR
        os.replace(tmp, out)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return meta


def _write(src: Path, tmp: Path) -> Meta:
    try:
        # A connection's own `with` commits but does not close it: closing() does.
        with _csv_in(src) as f, closing(sqlite3.connect(tmp)) as db, db:
            rows = _Rows(f)
            db.executescript(_CREATE)
            marks = ", ".join("?" * len(_COLUMNS))
            db.executemany(f"INSERT OR REPLACE INTO terms VALUES ({marks})", rows)
            count = db.execute("SELECT count(*) FROM terms").fetchone()[0]
            if not count:
                raise LoincError("not LOINC's Loinc.csv: it has no rows")
            meta = Meta(
                _version_from_name(src) or rows.newest,
                src.name,
                datetime.now(UTC).replace(microsecond=0).isoformat(),
                count,
            )
            db.executemany(
                "INSERT INTO meta VALUES (?, ?)",
                [("schema", SCHEMA), *((k, str(v)) for k, v in vars(meta).items())],
            )
        with closing(sqlite3.connect(tmp)) as db:
            db.execute("VACUUM")
        return meta
    except LoincError as exc:
        raise LoincError(f"{src}: {exc}") from exc
    except (OSError, zipfile.BadZipFile, csv.Error, UnicodeDecodeError) as exc:
        raise LoincError(f"{src}: cannot read it ({type(exc).__name__}: {exc})") from exc


# ---- reading it (the app) ---------------------------------------------------------------


class Table:
    """A built table, opened read-only. Lookups are indexed queries, one at a time
    (the web app's worker threads share the one connection)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        uri = f"file:{quote(str(path))}?mode=ro&immutable=1"
        db = None
        try:
            db = sqlite3.connect(uri, uri=True, check_same_thread=False)
            found = dict(db.execute("SELECT key, value FROM meta").fetchall())
        except sqlite3.Error as exc:
            if db is not None:
                db.close()
            raise LoincError(f"{path}: not a LOINC table ({exc}); {REBUILD}") from exc
        self._db = db
        if found.get("schema") != SCHEMA:
            self._db.close()
            raise LoincError(f"{path}: built by another version of the app; {REBUILD}")
        self.meta = Meta(found["version"], found["source"], found["built_at"], int(found["rows"]))
        self._lock = threading.Lock()
        # The codes asked for so far (a few hundred at most: the catalog, a batch's
        # readings), not the table.
        self._seen: dict[str, Term | None] = {}

    def get(self, code: str) -> Term | None:
        with self._lock:
            if code not in self._seen:
                row = self._db.execute("SELECT * FROM terms WHERE code = ?", (code,)).fetchone()
                self._seen[code] = None if row is None else Term(*row)
            return self._seen[code]

    def __len__(self) -> int:
        return self.meta.rows

    @property
    def label(self) -> str:
        version = f"LOINC {self.meta.version}" if self.meta.version else "LOINC"
        return f"{version} table ({self.meta.rows:,} codes, built {self.meta.built_at[:10]})"


@cache
def _open(path: str, mtime_ns: int, size: int) -> Table:
    """One open table per file as it is now (a rebuilt file is opened anew)."""
    return Table(Path(path))


def load(path: str | Path) -> Table:
    """The built table at ``path``. Raises LoincError, saying what to do."""
    p = Path(path).expanduser()
    try:
        st = p.stat()
    except OSError as exc:
        raise LoincError(f"{p}: no such file; {REBUILD}") from exc
    if p.is_dir() or p.suffix.lower() in (".zip", ".csv"):
        raise LoincError(f"{p}: that is LOINC's download, not the built table; {REBUILD}")
    return _open(str(p), st.st_mtime_ns, st.st_size)


def table_path(configured: str) -> Path:
    """The table the app reads: the configured one, else the default path."""
    return Path(configured).expanduser() if configured else default_path()


def require(configured: str) -> Table:
    """The table the app needs to run. Raises LoincError, naming the path it looked
    at and how to build the file."""
    return load(table_path(configured))


def table(configured: str) -> Table | None:
    """The table, or None when there is none to read (``ha-importer read``, a dry run,
    works without it; ``serve`` and ``check`` do not)."""
    try:
        return require(configured)
    except LoincError:
        return None


# ---- checking our own codes -------------------------------------------------------------


def _our_codes() -> Iterator[tuple[str, str]]:
    yield from ((t.loinc, t.display) for t in codes.TESTS if t.loinc)
    for vital in codes.VITALS.values():
        yield vital.loinc, vital.display
    yield from (codes.BLOOD_PRESSURE, codes.SYSTOLIC, codes.DIASTOLIC, codes.SMOKING_STATUS)


def problems(table: Table, ours: Iterable[tuple[str, str]] | None = None) -> list[str]:
    """What is wrong with the codes ha_importer's own tables use, as LOINC has them."""
    out = []
    for code, name in _our_codes() if ours is None else ours:
        term = table.get(code)
        if term is None:
            out.append(f"{code} ({name}) is not in LOINC's table")
        elif term.status not in USABLE:
            out.append(f"{code} ({name}) is {term.status.lower()} in LOINC: {term.name}")
    return out


def timed_build(source: str | Path, output: str | Path) -> tuple[Meta, float, int]:
    """:func:`build`, with how long it took (seconds) and the file's size (bytes)."""
    start = time.monotonic()
    meta = build(source, output)
    return meta, time.monotonic() - start, Path(output).expanduser().stat().st_size
