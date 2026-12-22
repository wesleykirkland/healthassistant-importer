"""loinc: check digits, building LOINC's table from its download, and reading it.

Every table here is built from made-up rows (tests/loincdata.py), never LOINC's file."""

from __future__ import annotations

import os
import sqlite3
import zipfile
from pathlib import Path

import pytest

from ha_importer import codes, loinc

HEADER = "LOINC_NUM,COMPONENT,LONG_COMMON_NAME,STATUS,EXAMPLE_UCUM_UNITS,CLASSTYPE\n"
ROWS = (
    "2951-2,Sodium,Sodium in serum (made up),ACTIVE,mmol/L,1\n"
    "2947-0,Sodium,Sodium in blood (made up),TRIAL,,x\n"
    "1-8,Old,Old test (made up),DEPRECATED,,1\n"
    "\n"
    "short,line\n"
)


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


def test_default_path(tmp_path: Path) -> None:
    assert loinc.default_path({"XDG_DATA_HOME": str(tmp_path)}) == (
        tmp_path / "healthassistant-importer" / "loinc.sqlite"
    )
    home = Path("~").expanduser()
    assert loinc.default_path({}) == home / ".local/share/healthassistant-importer/loinc.sqlite"


def test_a_csv(tmp_path: Path) -> None:
    src = tmp_path / "Loinc.csv"
    src.write_text("\ufeff" + HEADER + ROWS, encoding="utf-8")  # LOINC's file has a BOM
    out = tmp_path / "out" / "t.sqlite"
    meta = loinc.build(src, out)
    assert (meta.version, meta.source, meta.rows) == ("", "Loinc.csv", 3)  # no version column
    table = loinc.load(out)
    assert len(table) == 3
    assert table.get("2951-2") == loinc.Term(
        "2951-2", "Sodium in serum (made up)", "ACTIVE", "mmol/L", component="Sodium", classtype=1
    )
    assert table.get("2947-0").classtype == 0  # not a number: none
    assert table.get("0000-0") is None
    assert table.get("0000-0") is None  # remembered
    assert table.label == f"LOINC table (3 codes, built {meta.built_at[:10]})"
    assert out.stat().st_mode & 0o777 == 0o644
    assert [p.name for p in out.parent.iterdir()] == ["t.sqlite"]  # no temporary file left


def test_the_zip_as_downloaded(synthetic_csv: Path, tmp_path: Path) -> None:
    """LOINC's zip, read from its member: nothing else in it is touched."""
    src = tmp_path / "Loinc_9.99.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.write(synthetic_csv, "LoincTable/Loinc.csv")
        z.writestr("AccessoryFiles/huge.csv", "not read")
    out = tmp_path / "loinc.sqlite"
    meta, seconds, size = loinc.timed_build(src, out)
    assert (meta.version, meta.source) == ("9.99", "Loinc_9.99.zip")  # from its name
    assert seconds >= 0
    assert size == out.stat().st_size
    table = loinc.load(out)
    assert table.label.startswith(f"LOINC 9.99 table ({meta.rows:,} codes")
    term = table.get("1751-7")
    parts = (term.component, term.property, term.system, term.scale, term.klass)
    assert parts == ("Albumin", "MCnc", "Ser/Plas", "Qn", "CHEM")
    assert (term.classtype, term.rank) == (1, 39)


def test_the_folder_and_its_version(synthetic_csv: Path, tmp_path: Path) -> None:
    folder = tmp_path / "Loinc_2.99"
    (folder / "LoincTable").mkdir(parents=True)
    (folder / "LoincTable" / "Loinc.csv").write_bytes(synthetic_csv.read_bytes())
    assert loinc.build(folder, tmp_path / "a.sqlite").version == "2.99"
    # Loinc.csv inside it: the version from the folder it is in
    inner = folder / "LoincTable" / "Loinc.csv"
    assert loinc.build(inner, tmp_path / "b.sqlite").version == "2.99"
    # a copy with no version in its name: the newest VersionLastChanged
    plain = tmp_path / "plain.csv"
    plain.write_bytes(synthetic_csv.read_bytes())
    assert loinc.build(plain, tmp_path / "c.sqlite").version == "9.2"


def test_a_rebuild_replaces_the_file(synthetic_csv: Path, tmp_path: Path) -> None:
    out = tmp_path / "t.sqlite"
    small = tmp_path / "Loinc.csv"
    small.write_text(HEADER + ROWS, encoding="utf-8")
    loinc.build(small, out)
    assert len(loinc.load(out)) == 3
    loinc.build(synthetic_csv, out)
    assert len(loinc.load(out)) > 3  # opened anew: the file changed


@pytest.mark.parametrize(
    ("make", "problem"),
    [
        (lambda p: None, "cannot read it"),
        (lambda p: p.write_bytes(b"not a zip"), "cannot read it"),
        (lambda p: zipfile.ZipFile(p, "w").close(), "no LoincTable/Loinc.csv in the zip"),
    ],
)
def test_zips_that_are_not_loinc(tmp_path: Path, make, problem: str) -> None:
    src = tmp_path / "loinc.zip"
    make(src)
    with pytest.raises(loinc.LoincError, match=problem):
        loinc.build(src, tmp_path / "t.sqlite")
    assert list(tmp_path.glob("*.sqlite")) == []  # nothing left behind


def test_inputs_that_are_not_loinc(tmp_path: Path) -> None:
    src = tmp_path / "other.csv"
    out = tmp_path / "t.sqlite"
    src.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(loinc.LoincError, match="has no LOINC_NUM, LONG_COMMON_NAME, STATUS"):
        loinc.build(src, out)
    src.write_text("", encoding="utf-8")
    with pytest.raises(loinc.LoincError, match="has no LOINC_NUM"):
        loinc.build(src, out)
    src.write_text(HEADER, encoding="utf-8")
    with pytest.raises(loinc.LoincError, match="it has no rows"):
        loinc.build(src, out)
    src.write_bytes(b"LOINC_NUM,LONG_COMMON_NAME,STATUS\n\xff\xfe\n")
    with pytest.raises(loinc.LoincError, match=r"cannot read it .UnicodeDecodeError"):
        loinc.build(src, out)
    with pytest.raises(loinc.LoincError, match=r"no LoincTable/Loinc\.csv in the folder"):
        loinc.build(tmp_path, out)
    assert not out.exists()


def test_load_refuses(synthetic_csv: Path, tmp_path: Path) -> None:
    absent = tmp_path / "absent.sqlite"
    with pytest.raises(loinc.LoincError, match=r"absent\.sqlite: no such file; build it with"):
        loinc.load(absent)
    zipped = tmp_path / "Loinc_2.83.zip"
    zipped.touch()
    for download in (tmp_path, synthetic_csv, zipped):
        with pytest.raises(loinc.LoincError, match="that is LOINC's download, not the built"):
            loinc.load(download)
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"not sqlite at all, not even close to it" * 10)
    with pytest.raises(loinc.LoincError, match=r"not a LOINC table .*; build it with"):
        loinc.load(junk)
    old = tmp_path / "old.sqlite"
    db = sqlite3.connect(old)
    with db:
        db.execute("CREATE TABLE meta (key TEXT, value TEXT)")
        db.execute("INSERT INTO meta VALUES ('schema', '0')")
    db.close()
    with pytest.raises(loinc.LoincError, match="built by another version of the app"):
        loinc.load(old)


def test_unreadable(loinc_table: Path, tmp_path: Path) -> None:
    copy = tmp_path / "t.sqlite"
    copy.write_bytes(loinc_table.read_bytes())
    copy.chmod(0)
    try:
        if os.access(copy, os.R_OK):  # pragma: no cover - running as root
            pytest.skip("root reads anything")
        with pytest.raises(loinc.LoincError, match="not a LOINC table"):
            loinc.load(copy)
    finally:
        copy.chmod(0o644)


def test_require_and_table(
    loinc_table: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert loinc.require("").path == loinc_table  # the default path
    assert loinc.require(str(loinc_table)) is loinc.require("")  # opened once
    assert loinc.table("") is loinc.require("")
    assert loinc.table(str(tmp_path / "absent.sqlite")) is None
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with pytest.raises(loinc.LoincError, match=str(tmp_path)):
        loinc.require("")


def test_problems(tmp_path: Path) -> None:
    src = tmp_path / "Loinc.csv"
    src.write_text(HEADER + ROWS, encoding="utf-8")
    loinc.build(src, tmp_path / "t.sqlite")
    table = loinc.load(tmp_path / "t.sqlite")
    ours = [("2951-2", "Sodium"), ("2947-0", "Sodium, blood"), ("1-8", "Old"), ("9-9", "Gone")]
    assert loinc.problems(table, ours) == [
        "1-8 (Old) is deprecated in LOINC: Old test (made up)",
        "9-9 (Gone) is not in LOINC's table",
    ]
    everything = loinc.problems(table)
    assert "2951-2 (Sodium) is not in LOINC's table" not in everything
    assert f"{codes.SYSTOLIC[0]} ({codes.SYSTOLIC[1]}) is not in LOINC's table" in everything


def test_the_synthetic_table_has_every_code_of_ours() -> None:
    assert loinc.problems(loinc.require("")) == []
