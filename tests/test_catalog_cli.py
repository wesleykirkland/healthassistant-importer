"""The local commands: ``loinc build``, ``serve`` without the table, and
``catalog plan`` / ``catalog apply`` against a fake Health Assistant."""

from __future__ import annotations

import logging
import tomllib
import zipfile
from pathlib import Path

import pytest
from fakeha import EMAIL, PASSWORD, FakeHA
from test_catalog import bio, obs

from ha_importer import __main__ as cli
from ha_importer import loinc, telemetry

CONFIG = 'ha_url = "http://health.example.test"\n[[source]]\nid = "endo"\nname = "Endo"\n'


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HA_URL", "HA_HOST", "HA_PASSWORD", "HA_IMPORTER_LOINC"):
        monkeypatch.delenv(name, raising=False)
    # The process's telemetry (tests/otel.py) stays as it is.
    calls = []
    monkeypatch.setattr(telemetry, "setup", lambda: calls.append("setup"))
    monkeypatch.setattr(telemetry, "shutdown", lambda: calls.append("shutdown"))


@pytest.fixture(autouse=True)
def own_logging(monkeypatch: pytest.MonkeyPatch):
    """The commands install the PHI-safe log handler; taken away again after each."""
    root = logging.getLogger()
    monkeypatch.setattr(logging.getLogger("phr_sync"), "propagate", True)
    monkeypatch.setattr(root, "level", root.level)
    before = list(root.handlers)
    yield
    for h in root.handlers:
        if h not in before:
            root.removeHandler(h)


@pytest.fixture
def config(tmp_path: Path) -> str:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG)
    return str(path)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeHA:
    fake = FakeHA()
    fake.biomarkers = [
        bio("t1", "alb", "61151-7"),
        bio("t2", "Albumin (lab)", "1751-7"),
        bio("t3", "Calcium, corrected for albumin", None),
        bio("t4", "Lot Number", None),
        bio("t5", "CO2", "2028-9"),
        bio("t6", "HCO3", "1963-8"),
    ]
    fake.observations = [
        obs("t1", "alb"),
        obs("t2", "Albumin"),
        obs("t2", "Albumin"),
        obs("t3", "Corrected Calcium", unit="mg/dL"),
    ]
    monkeypatch.setattr(cli, "TRANSPORT", fake.transport())
    monkeypatch.setenv("HA_PASSWORD", PASSWORD)
    return fake


# ---- loinc build ----------------------------------------------------------------------------


def test_loinc_build(
    synthetic_csv: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    src = tmp_path / "Loinc_9.99.zip"
    with zipfile.ZipFile(src, "w") as z:
        z.write(synthetic_csv, "LoincTable/Loinc.csv")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert cli.main(["loinc", "build", str(src)]) == 0
    out = capsys.readouterr().out.splitlines()
    default = tmp_path / "data" / "healthassistant-importer" / "loinc.sqlite"
    assert out[0] == f"reading {src} ..."
    assert out[1].startswith(f"wrote {default}: LOINC 9.99, ")
    assert " MB, in " in out[1]
    assert len(out) == 2
    assert len(loinc.load(default)) > 30
    elsewhere = tmp_path / "elsewhere.sqlite"
    assert cli.main(["loinc", "build", str(synthetic_csv), "-o", str(elsewhere)]) == 0
    out = capsys.readouterr().out
    assert "LOINC 9.2" in out  # Loinc.csv's own newest VersionLastChanged
    assert f"point the app at it: loinc_table = '{elsewhere}'" in out


def test_loinc_build_refuses_what_is_not_loinc(tmp_path: Path, capsys) -> None:
    (tmp_path / "x.csv").write_text("a,b\n")
    out = tmp_path / "t.sqlite"
    assert cli.main(["loinc", "build", str(tmp_path / "x.csv"), "-o", str(out)]) == 2
    assert "not LOINC's Loinc.csv: it has no LOINC_NUM" in capsys.readouterr().err
    assert not out.exists()


# ---- serve refuses to start without it --------------------------------------------------------


def test_serve_needs_the_table(
    config: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty"))
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: pytest.fail("bound the port"))
    with caplog.at_level(logging.ERROR):
        assert cli.main(["--config", config, "serve"]) == 2
    (line,) = [r.getMessage() for r in caplog.records if r.name == "ha_importer.cli"]
    path = tmp_path / "empty" / "healthassistant-importer" / "loinc.sqlite"
    assert line == (
        f"cannot start: {path}: no such file; build it with "
        "`ha-importer loinc build Loinc_<version>.zip`"
    )


# ---- catalog plan / apply -------------------------------------------------------------------


def _plan(config: str, tmp_path: Path, *extra: str) -> Path:
    plan = tmp_path / "plan.toml"
    assert cli.main(["--config", config, "catalog", "plan", "-o", str(plan), *extra]) == 0
    return plan


def test_plan(fake: FakeHA, config: str, tmp_path: Path, capsys, monkeypatch) -> None:
    asked = []
    monkeypatch.setattr("builtins.input", lambda prompt: asked.append(prompt) or f" {EMAIL} ")
    plan = _plan(config, tmp_path)
    assert asked == ["Health Assistant email: "]
    assert plan.stat().st_mode & 0o777 == 0o600
    data = tomllib.loads(plan.read_text())
    assert data["ha_url"] == "http://health.example.test"
    kinds = sorted(c["kind"] for c in data["change"])
    assert kinds == ["categorize"] * 3 + ["code", "merge", "merge", "rename", "rename"]
    out = capsys.readouterr().out
    assert "[x] merge: alb (LOINC 61151-7) -> merged into Albumin (lab) (LOINC 1751-7), 1 " in out
    assert "[ ] merge: HCO3 (LOINC 1963-8) -> merged into CO2 (LOINC 2028-9), 0 readings" in out
    assert "      warning: LOINC names these apart: Bicarbonate / Carbon dioxide" in out
    assert "      why: a laboratory test on blood, serum or plasma; category: Blood" in out
    assert (
        "\nno LOINC code and no curated match, with no readings: left alone (1):\n  Lot Number\n"
        in out
    )
    assert "8 changes (7 ticked), using LOINC 9.2 table" in out
    assert PASSWORD not in out
    # Again, over the same file: still the person's eyes only
    plan.chmod(0o644)
    _plan(config, tmp_path, "--email", EMAIL)
    assert plan.stat().st_mode & 0o777 == 0o600


def test_plan_asks_for_the_password(
    fake: FakeHA, config: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HA_PASSWORD")
    asked = []
    monkeypatch.setattr("getpass.getpass", lambda prompt: asked.append(prompt) or PASSWORD)
    _plan(config, tmp_path, "--email", EMAIL)
    assert asked == ["Password: "]


def test_plan_without_readings_or_concepts(
    fake: FakeHA, config: str, tmp_path: Path, capsys
) -> None:
    fake.fail_lists = {"observations": 500, "concepts": 500}
    plan = _plan(config, tmp_path, "--email", EMAIL)
    err = capsys.readouterr().err
    assert "warning: readings not counted (Health Assistant observations: HTTP 500)" in err
    assert "warning: categories set by name (Health Assistant concepts: HTTP 500)" in err
    data = tomllib.loads(plan.read_text())
    assert data["readings_counted"] is False
    assert {c["readings"] for c in data["change"]} == {-1}


def test_plan_refuses(
    fake: FakeHA, config: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setenv("HA_PASSWORD", "wrong")
    plan = ["--config", config, "catalog", "plan", "--email", EMAIL, "-o", str(tmp_path / "p")]
    assert cli.main(plan) == 2
    assert "Health Assistant: " in capsys.readouterr().err
    assert not (tmp_path / "p").exists()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty"))
    assert cli.main(plan) == 2
    err = capsys.readouterr().err
    assert "catalog: " in err
    assert "build it with" in err


def test_apply(fake: FakeHA, config: str, tmp_path: Path, capsys) -> None:
    plan = _plan(config, tmp_path, "--email", EMAIL)
    capsys.readouterr()
    apply = ["--config", config, "catalog", "apply", str(plan), "--email", EMAIL]
    assert cli.main([*apply, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "    done  merge: alb (LOINC 61151-7) -> merged into" in out
    assert ": 1 readings relinked" in out
    assert "7 of 7 changes done or already done." in out
    assert "note: the catalog changed" not in out
    rows = {b["id"]: b for b in fake.biomarkers}
    assert "t1" not in rows
    assert rows["t2"]["name"] == "Albumin"
    assert rows["t3"]["code"] == "46099-8"
    assert rows["t3"]["class_concept_slug"] == "blood-laboratory"
    # Again: everything is already done; the catalog is not as planned any more
    assert cli.main([*apply, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "note: the catalog changed since the plan" in out
    assert " already  rename" in out


def test_apply_asks_first(
    fake: FakeHA, config: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    plan = _plan(config, tmp_path, "--email", EMAIL)
    answers = iter(["n", "y", EMAIL])  # asked before signing in
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.main(["--config", config, "catalog", "apply", str(plan)]) == 1
    assert "nothing changed" in capsys.readouterr().out
    assert len(fake.biomarkers) == 6
    assert cli.main(["--config", config, "catalog", "apply", str(plan)]) == 0
    assert len(fake.biomarkers) == 5


def test_apply_reports_what_failed(
    fake: FakeHA,
    config: str,
    synthetic_csv: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """The default plan path, beside the table; a failed merge says to run again."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    loinc.build(synthetic_csv, tmp_path / "healthassistant-importer" / "loinc.sqlite")
    assert cli.main(["--config", config, "catalog", "plan", "--email", EMAIL]) == 0
    default = tmp_path / "healthassistant-importer" / "catalog-plan.toml"
    assert default.exists()
    fake.fail_writes = {"remap": 500}
    assert cli.main(["--config", config, "catalog", "apply", "--yes", "--email", EMAIL]) == 1
    out = capsys.readouterr().out
    assert "  failed  merge" in out
    assert "WARNING: 1 readings of the merged names have no biomarker: run apply again" in out


def test_apply_refuses(fake: FakeHA, config: str, tmp_path: Path, capsys) -> None:
    plan = _plan(config, tmp_path, "--email", EMAIL)
    text = plan.read_text()
    plan.write_text(text.replace("http://health.example.test", "http://other.example.test", 1))
    apply = ["--config", config, "catalog", "apply", str(plan), "--yes", "--email", EMAIL]
    assert cli.main(apply) == 2
    assert "the plan is for http://other.example.test" in capsys.readouterr().err
    plan.write_text(text.replace("apply = true", "apply = false"))
    assert cli.main(apply) == 0
    assert "nothing ticked in the plan" in capsys.readouterr().out
    for broken in ("not toml [", '[[change]]\nkind = "explode"\n'):
        plan.write_text(broken)
        assert cli.main(apply) == 2
        assert "not a plan this version wrote" in capsys.readouterr().err
    assert cli.main(["--config", config, "catalog", "apply", str(tmp_path / "absent")]) == 2
