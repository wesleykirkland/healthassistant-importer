"""The command line: check, read (a dry run) and serve."""

from __future__ import annotations

import json
from pathlib import Path

import pdfgen
import pytest
import samples

from ha_importer import __main__ as cli
from ha_importer import __version__, document, loinc

CONFIG = """
ha_url = "http://health.example.test"
timezone = "America/New_York"

[[source]]
id = "endo"
name = "Example Endocrinology"

[[source]]
id = "imaging"
name = "Example Imaging"
"""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in (
        "HA_URL",
        "HA_HOST",
        "HA_IMPORTER_TIMEZONE",
        "HA_IMPORTER_ALLOWED_HOSTS",
        "HA_IMPORTER_LOINC",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HA_IMPORTER_CONFIG", str(tmp_path / "absent.toml"))


@pytest.fixture
def config(tmp_path: Path) -> str:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture
def visit(tmp_path: Path) -> Path:
    path = tmp_path / "visit.pdf"
    lines = samples.lines("Office Visit: Hypothyroidism ( 01/15/2025 )", samples.VISIT_BODY)
    path.write_bytes(pdfgen.text_pdf([lines]))
    return path


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        cli.main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == f"ha-importer {__version__}"


def test_check(config: str, loinc_table: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--config", config, "check"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == f"config: {config}"
    assert out[1].startswith(f"loinc: {loinc_table}: LOINC 9.2 table (")
    assert out[2:] == ["ok"]


def test_check_with_loinc(
    config: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    csv = tmp_path / "Loinc.csv"
    csv.write_text(
        "LOINC_NUM,LONG_COMMON_NAME,STATUS\n"
        "2951-2,Sodium [Moles/volume] in Serum or Plasma,DEPRECATED\n"
    )
    table = tmp_path / "loinc.sqlite"
    loinc.build(csv, table)
    monkeypatch.setenv("HA_IMPORTER_LOINC", str(table))
    assert cli.main(["--config", config, "check"]) == 0  # its warnings leave it usable
    out = capsys.readouterr().out.splitlines()
    assert out[1].startswith(f"loinc: {table}: LOINC table (1 codes, built ")
    assert "warning: loinc: 2951-2 (Sodium) is deprecated in LOINC: Sodium" in out[2]
    assert "warning: loinc: 2823-3 (Potassium) is not in LOINC's table" in out
    assert out[-1] == "ok"
    # LOINC's download is not the table, and no table is a problem: serve would not start
    for wrong in (csv, tmp_path / "absent.sqlite"):
        monkeypatch.setenv("HA_IMPORTER_LOINC", str(wrong))
        assert cli.main(["--config", config, "check"]) == 2
        out = capsys.readouterr().out
        assert f"problem: loinc_table: {wrong}: " in out
        assert "build it with `ha-importer loinc build Loinc_<version>.zip`" in out


def test_check_problems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(document.shutil, "which", lambda tool: None)
    assert cli.main(["check"]) == 2
    out = capsys.readouterr().out
    assert "problem: ha_url is not set (config file or HA_URL)" in out
    assert "problem: missing tool tesseract: tesseract (brew install" in out
    bad = tmp_path / "bad.toml"
    bad.write_text('colour = "blue"\n')
    assert cli.main(["--config", str(bad), "check"]) == 2
    out = capsys.readouterr().out
    assert "problem: config: unknown keys ['colour']" in out
    assert "ha_url is not set" not in out


def test_read_prints_what_would_be_imported(
    config: str, visit: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--config", config, "read", str(visit)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("== visit.pdf: Office Visit Hypothyroidism 2025-01-15\n")
    assert "   read by athenaPractice chart document (text layer)" in out
    assert " + Vital signs | Body height | 64 in -> Vital sign (biomarker reading)" in out
    assert "     warning: unit 'furlongs' not recognised: kept as printed" in out
    assert "   not a record: Review of systems: kept in the full text of the note" in out

    scan = tmp_path / "x.json"
    scan.write_text(json.dumps({"resourceType": "Basic", "id": "b"}))
    assert cli.main(["--config", config, "read", "--source", "imaging", str(scan)]) == 0
    out = capsys.readouterr().out
    assert "== x.json: FHIR export x.json\n" in out
    assert " - Basic | Basic |  -> not imported: Health Assistant has no place for Basic" in out


def test_read_as_json(config: str, visit: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--config", config, "read", "--json", str(visit)]) == 0
    (doc,) = json.loads(capsys.readouterr().out)
    assert (doc["file"], doc["reader"], doc["kind"], doc["date"]) == (
        str(visit),
        "athenaPractice chart document",
        "Office Visit",
        "2025-01-15",
    )
    assert doc["patient"] == {
        "name": "Jane Q Sample",
        "birth_date": "1990-01-02",
        "chart_number": "123456",
    }
    assert all(r["resource"] is None for r in doc["records"])
    assert doc["skipped"][0]["section"] == "Social history"

    assert cli.main(["--config", config, "read", "--json", "--resources", str(visit)]) == 0
    (doc,) = json.loads(capsys.readouterr().out)
    assert doc["records"][0]["resource"]["resourceType"] == "Organization"


def test_read_failures(
    config: str, visit: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.pdf"
    text = tmp_path / "notes.txt"
    text.write_text("plain text")
    assert cli.main(["--config", config, "read", "--json", str(missing), str(text)]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == []
    assert f"{missing}: " in captured.err
    assert "nothing to read" in captured.err

    assert cli.main(["--config", config, "read", "--source", "nope", str(visit)]) == 2
    assert "no source 'nope' in the config" in capsys.readouterr().err


def test_a_broken_config_is_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("max_upload_mb = 0\n[[source]]\nid = 'X'\nname = 'x'\n")
    assert cli.main(["--config", str(bad), "read", "x.pdf"]) == 2
    err = capsys.readouterr().err.splitlines()
    assert err[0].startswith("config: max_upload_mb")
    assert err[1].startswith("config: source #1: id must be")


def test_serve(
    config: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = []
    steps = []
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setattr("uvicorn.run", lambda app, **kw: calls.append((app, kw)))
    monkeypatch.setattr("ha_importer.logs.setup", lambda: steps.append("logs"))
    monkeypatch.setattr("ha_importer.telemetry.shutdown", lambda: steps.append("shutdown"))
    assert cli.main(["--config", config, "serve", "--port", "9999"]) == 0
    ((app, kw),) = calls
    # uvicorn's own logging config is skipped: its lines go through the PHI-safe handler.
    assert kw == {"host": "127.0.0.1", "port": 9999, "log_level": "info", "log_config": None}
    assert app.title == "healthassistant-importer"
    assert steps == ["logs", "shutdown"]
    assert "on http://127.0.0.1:9999" in capsys.readouterr().out
