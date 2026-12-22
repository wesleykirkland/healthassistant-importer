from __future__ import annotations

from pathlib import Path

import loincdata
import pytest

from ha_importer import loinc
from ha_importer.config import Settings, Source

SOURCE = Source("endo", "Example Endocrinology")


@pytest.fixture(scope="session")
def synthetic_csv(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Made-up rows in the shape of LOINC's Loinc.csv (tests/loincdata.py): LOINC's
    own file is never in this repository."""
    return loincdata.write(tmp_path_factory.mktemp("loinc") / "Loinc.csv")


@pytest.fixture(scope="session")
def loinc_home(tmp_path_factory: pytest.TempPathFactory, synthetic_csv: Path) -> Path:
    """An XDG data home holding the table built from the synthetic CSV, where the
    app looks by default."""
    home = tmp_path_factory.mktemp("xdg-data")
    loinc.build(synthetic_csv, home / "healthassistant-importer" / loinc.FILE_NAME)
    return home


@pytest.fixture(autouse=True)
def loinc_table(loinc_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Every test sees the synthetic table at the default path (never the machine's
    own); a test that wants none points XDG_DATA_HOME elsewhere."""
    monkeypatch.setenv("XDG_DATA_HOME", str(loinc_home))
    monkeypatch.delenv("HA_IMPORTER_LOINC", raising=False)
    return loinc_home / "healthassistant-importer" / loinc.FILE_NAME


@pytest.fixture
def settings() -> Settings:
    return Settings(
        ha_url="http://health.example.test",
        timezone="America/New_York",
        sources=(SOURCE, Source("uploads", "Uploaded documents")),
        allowed_hosts=("localhost",),
    )


@pytest.fixture
def source() -> Source:
    return SOURCE
