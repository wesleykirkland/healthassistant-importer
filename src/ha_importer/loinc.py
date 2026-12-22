"""LOINC's own table, when you have it: every LOINC code, its name and its status.

LOINC is free, but it can be downloaded only with a loinc.org account, so it is not
shipped. To use it, point ``loinc_table`` (config) or HA_IMPORTER_LOINC at the
download's ``LoincTable/Loinc.csv``, or at the downloaded zip itself. With it:

- ``ha-importer check`` checks every code in ha_importer.codes against it;
- a FHIR file's LOINC-coded resource that has no words of its own is shown by
  LOINC's name, and a code LOINC does not have, or has deprecated, is pointed out.

Without it, a mistyped code is still caught by its check digit (``check_digit_ok``).
The table never sets which code a printed lab name gets: LOINC has dozens of
"Sodium" codes (serum, urine, 24-hour urine, ...), so that stays in codes.TESTS.
"""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TextIO

from ha_importer import codes

# Statuses a code can be used under; LOINC's others are DISCOURAGED and DEPRECATED.
USABLE = ("ACTIVE", "TRIAL")
_COLUMNS = ("LOINC_NUM", "LONG_COMMON_NAME", "STATUS")


class LoincError(ValueError):
    pass


@dataclass(frozen=True)
class Term:
    code: str
    name: str  # LONG_COMMON_NAME: "Sodium [Moles/volume] in Serum or Plasma"
    status: str  # ACTIVE, TRIAL, DISCOURAGED or DEPRECATED
    ucum: str  # EXAMPLE_UCUM_UNITS, often empty


@dataclass(frozen=True)
class Table:
    terms: dict[str, Term]

    def get(self, code: str) -> Term | None:
        return self.terms.get(code)

    def __len__(self) -> int:
        return len(self.terms)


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


def _terms(f: TextIO) -> dict[str, Term]:
    reader = csv.DictReader(f)
    missing = [c for c in _COLUMNS if c not in (reader.fieldnames or ())]
    if missing:
        raise LoincError(f"not LOINC's Loinc.csv: it has no {', '.join(missing)} column")
    return {
        row["LOINC_NUM"]: Term(
            row["LOINC_NUM"],
            row["LONG_COMMON_NAME"],
            row["STATUS"],
            row.get("EXAMPLE_UCUM_UNITS") or "",
        )
        for row in reader
    }


@cache
def load(path: str) -> Table:
    """LOINC's table from its Loinc.csv, or from the zip LOINC is downloaded as."""
    p = Path(path).expanduser()
    try:
        if p.suffix.lower() != ".zip":
            with p.open(encoding="utf-8-sig", newline="") as f:
                return Table(_terms(f))
        with zipfile.ZipFile(p) as z:
            name = next((n for n in z.namelist() if n.endswith("LoincTable/Loinc.csv")), None)
            if name is None:
                raise LoincError("no LoincTable/Loinc.csv in the zip")
            with z.open(name) as raw:
                return Table(_terms(io.TextIOWrapper(raw, encoding="utf-8-sig", newline="")))
    except LoincError as exc:
        raise LoincError(f"{p}: {exc}") from exc
    except (OSError, zipfile.BadZipFile) as exc:
        raise LoincError(f"{p}: cannot read it ({exc})") from exc


def table(path: str) -> Table | None:
    """The table at ``path`` (none configured: None). One that cannot be read is
    None too: ``ha-importer check`` says why."""
    if not path:
        return None
    try:
        return load(path)
    except LoincError:
        return None


def _our_codes() -> Iterator[tuple[str, str]]:
    for test in codes.TESTS:
        if test.loinc:
            yield test.loinc, test.display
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
