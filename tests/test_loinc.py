"""loinc: check digits, and LOINC's own table when one is configured."""

from __future__ import annotations

import csv
import io
import zipfile
from pathlib import Path

import pytest

from ha_importer import codes, loinc

HEADER = ["LOINC_NUM", "COMPONENT", "LONG_COMMON_NAME", "STATUS", "EXAMPLE_UCUM_UNITS"]
ROWS = [
    ["2951-2", "Sodium", "Sodium [Moles/volume] in Serum or Plasma", "ACTIVE", "mmol/L"],
    ["2947-0", "Sodium", "Sodium [Moles/volume] in Blood", "TRIAL", ""],
    ["1-8", "Old", "Old test", "DEPRECATED", ""],
]


def _csv(rows: list[list[str]] = ROWS, header: list[str] = HEADER) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    writer.writerows(rows)
    return out.getvalue()


@pytest.fixture(autouse=True)
def fresh_cache() -> None:
    loinc.load.cache_clear()


@pytest.mark.parametrize(
    ("code", "ok"),
    [
        ("2951-2", True),
        ("98979-8", True),
        ("718-7", True),
        ("2951-3", False),
        ("2951", False),
        ("2951-", False),
        ("29x1-2", False),
        ("2951-22", False),
        ("", False),
    ],
)
def test_check_digit(code: str, ok: bool) -> None:
    assert loinc.check_digit_ok(code) is ok


def test_every_code_in_our_tables_has_its_check_digit() -> None:
    ours = [code for code, _ in loinc._our_codes()]
    assert len(ours) == len(set(ours)) > 150
    assert [c for c in ours if not loinc.check_digit_ok(c)] == []


def test_a_csv(tmp_path: Path) -> None:
    path = tmp_path / "Loinc.csv"
    path.write_text("\ufeff" + _csv(), encoding="utf-8")  # LOINC's file starts with a BOM
    table = loinc.load(str(path))
    assert len(table) == 3
    assert table.get("2951-2") == loinc.Term(
        "2951-2", "Sodium [Moles/volume] in Serum or Plasma", "ACTIVE", "mmol/L"
    )
    assert table.get("0000-0") is None


def test_the_zip_as_downloaded(tmp_path: Path) -> None:
    path = tmp_path / "Loinc_2.81.zip"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(
            "Loinc_2.81/LoincTable/Loinc.csv", _csv(header=HEADER[:4], rows=[r[:4] for r in ROWS])
        )
    table = loinc.load(str(path))
    assert table.get("2947-0") == loinc.Term(
        "2947-0", "Sodium [Moles/volume] in Blood", "TRIAL", ""
    )


@pytest.mark.parametrize(
    ("make", "problem"),
    [
        (lambda p: None, "cannot read it"),
        (lambda p: p.write_bytes(b"not a zip"), "cannot read it"),
        (lambda p: zipfile.ZipFile(p, "w").close(), "no LoincTable/Loinc.csv in the zip"),
    ],
)
def test_zips_that_are_not_loinc(tmp_path: Path, make, problem: str) -> None:
    path = tmp_path / "loinc.zip"
    make(path)
    with pytest.raises(loinc.LoincError, match=problem):
        loinc.load(str(path))
    assert loinc.table(str(path)) is None


def test_a_csv_that_is_not_loinc(tmp_path: Path) -> None:
    path = tmp_path / "other.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(loinc.LoincError, match="has no LOINC_NUM, LONG_COMMON_NAME, STATUS column"):
        loinc.load(str(path))
    path.write_text("", encoding="utf-8")
    with pytest.raises(loinc.LoincError, match="has no LOINC_NUM"):
        loinc.load(str(path))


def test_table(tmp_path: Path) -> None:
    assert loinc.table("") is None
    path = tmp_path / "Loinc.csv"
    path.write_text(_csv(), encoding="utf-8")
    assert loinc.table(str(path)) is loinc.load(str(path))  # read once


def test_problems(tmp_path: Path) -> None:
    path = tmp_path / "Loinc.csv"
    path.write_text(_csv(), encoding="utf-8")
    table = loinc.load(str(path))
    ours = [("2951-2", "Sodium"), ("2947-0", "Sodium, blood"), ("1-8", "Old"), ("9-9", "Gone")]
    assert loinc.problems(table, ours) == [
        "1-8 (Old) is deprecated in LOINC: Old test",
        "9-9 (Gone) is not in LOINC's table",
    ]
    everything = loinc.problems(table)
    assert "2951-2 (Sodium) is not in LOINC's table" not in everything
    assert f"{codes.SYSTOLIC[0]} ({codes.SYSTOLIC[1]}) is not in LOINC's table" in everything
