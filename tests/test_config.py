from __future__ import annotations

from pathlib import Path

import pytest

from ha_importer import config
from ha_importer.config import ConfigError, Settings, Source


def test_defaults_without_a_file_or_environment(tmp_path: Path) -> None:
    settings = config.load(env={"HA_IMPORTER_CONFIG": str(tmp_path / "absent.toml")})
    assert settings == Settings()
    assert settings.sources == (Source("uploads", "Uploaded documents"),)
    assert settings.zone.key == "UTC"
    assert settings.source("uploads") == Source("uploads", "Uploaded documents")
    assert settings.source("nope") is None


def test_a_full_file(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        'ha_url = "https://health.example.test/"\n'
        'ha_host = "health.internal.test"\n'
        'timezone = "America/New_York"\n'
        'allowed_hosts = ["127.0.0.1", "importer.example.test"]\n'
        "max_upload_mb = 5\n"
        'loinc_table = " ~/loinc/loinc.sqlite "\n'
        "[[source]]\n"
        'id = "endo"\n'
        'name = "  Example Endocrinology  "\n'
    )
    settings = config.load(str(path), env={})
    assert settings.ha_url == "https://health.example.test"
    assert settings.ha_host == "health.internal.test"
    assert settings.ha_web == "https://health.internal.test"  # the backend's public name
    assert settings.zone.key == "America/New_York"
    assert settings.allowed_hosts == ("127.0.0.1", "importer.example.test")
    assert settings.max_upload_mb == 5
    assert settings.loinc_table == "~/loinc/loinc.sqlite"
    assert settings.sources == (Source("endo", "Example Endocrinology"),)


def test_the_environment_overrides_the_file() -> None:
    env = {
        "HA_URL": "http://ha.example.test",
        "HA_HOST": "ha.internal.test",
        "HA_IMPORTER_TIMEZONE": "Europe/Paris",
        "HA_IMPORTER_ALLOWED_HOSTS": "localhost, importer.example.test",
        "HA_IMPORTER_MAX_UPLOAD_MB": " 120 ",
        "HA_IMPORTER_LOINC": "/config/loinc.sqlite",
    }
    settings = config.parse(
        {
            "ha_url": "http://other.example.test",
            "max_upload_mb": 5,
            "loinc_table": "/elsewhere.sqlite",
        },
        env,
    )
    assert settings.ha_url == "http://ha.example.test"
    assert settings.ha_host == "ha.internal.test"
    assert settings.ha_web == "https://ha.internal.test"
    assert config.parse({"ha_url": "http://ha.example.test"}, {}).ha_web == "http://ha.example.test"
    assert settings.timezone == "Europe/Paris"
    assert settings.allowed_hosts == ("localhost", "importer.example.test")
    assert settings.max_upload_mb == 120
    assert settings.loinc_table == "/config/loinc.sqlite"


def test_an_empty_variable_leaves_the_file_alone() -> None:
    env = {"HA_HOST": "", "HA_IMPORTER_TIMEZONE": "", "HA_IMPORTER_MAX_UPLOAD_MB": " "}
    data = {"ha_host": "ha.internal.test", "timezone": "Europe/Paris", "max_upload_mb": 5}
    settings = config.parse(data, env)
    assert (settings.ha_host, settings.timezone, settings.max_upload_mb) == (
        "ha.internal.test",
        "Europe/Paris",
        5,
    )


@pytest.mark.parametrize("value", ["0", "-5", "5.5", "five", "\uff15"])
def test_a_bad_max_upload_mb_in_the_environment(value: str) -> None:
    with pytest.raises(ConfigError, match="max_upload_mb: expected a whole number"):
        config.parse({}, {"HA_IMPORTER_MAX_UPLOAD_MB": value})


def test_parse_reads_os_environ_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HA_URL", "http://env.example.test")
    assert config.parse({}).ha_url == "http://env.example.test"


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        ({"colour": "blue"}, "unknown keys ['colour']"),
        ({"timezone": "Mars/Olympus_Mons"}, "unknown zone 'Mars/Olympus_Mons'"),
        ({"allowed_hosts": [1]}, "allowed_hosts: expected a list"),
        ({"allowed_hosts": ""}, "allowed_hosts: expected a list"),
        ({"max_upload_mb": 0}, "max_upload_mb"),
        ({"max_upload_mb": True}, "max_upload_mb"),
        ({"max_upload_mb": "5"}, "max_upload_mb"),
        ({"loinc_table": ["Loinc.csv"]}, "loinc_table: expected the path"),
        ({"source": []}, "expected one or more [[source]] tables"),
        ({"source": {"id": "x"}}, "expected one or more [[source]] tables"),
        ({"source": ["endo"]}, "source #1: expected a table"),
        ({"source": [{"id": "Endo!", "name": "x"}]}, "source #1: id must be"),
        ({"source": [{"id": 3, "name": "x"}]}, "source #1: id must be"),
        ({"source": [{"id": "endo", "name": " "}]}, "source #1 (endo): name is required"),
        ({"source": [{"id": "endo"}]}, "source #1 (endo): name is required"),
        (
            {"source": [{"id": "endo", "name": "a"}, {"id": "endo", "name": "b"}]},
            "source #2: id 'endo' is used twice",
        ),
    ],
)
def test_problems(data: dict, problem: str) -> None:
    with pytest.raises(ConfigError) as caught:
        config.parse(data, {})
    assert any(problem in p for p in caught.value.problems), caught.value.problems
    assert problem in str(caught.value)


def test_a_zone_name_that_is_not_a_key() -> None:
    with pytest.raises(ConfigError, match="unknown zone"):
        config.parse({"timezone": "../etc"}, {})


def test_an_explicit_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="no such file"):
        config.load(str(tmp_path / "nope.toml"), env={})


def test_a_directory_is_a_config_error(tmp_path: Path) -> None:
    # What `docker run -v missing.toml:/config/config.toml` leaves behind.
    (tmp_path / "config.toml").mkdir()
    with pytest.raises(ConfigError, match="cannot read it"):
        config.load(str(tmp_path / "config.toml"), env={})


def test_invalid_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text("ha_url = \n")
    with pytest.raises(ConfigError, match="not valid TOML"):
        config.load(env={"HA_IMPORTER_CONFIG": str(path)})


def test_config_path(monkeypatch: pytest.MonkeyPatch) -> None:
    assert config.config_path("x.toml", {}) == Path("x.toml")
    assert config.config_path(None, {"HA_IMPORTER_CONFIG": "/etc/i.toml"}) == Path("/etc/i.toml")
    assert config.config_path(None, {}) == config.DEFAULT_PATH.expanduser()
    monkeypatch.setenv("HA_IMPORTER_CONFIG", "/srv/importer.toml")
    assert config.config_path() == Path("/srv/importer.toml")
