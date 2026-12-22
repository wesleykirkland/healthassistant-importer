"""Settings: where Health Assistant is, and which providers documents come from.

Read from a TOML file (``--config``, else ``HA_IMPORTER_CONFIG``, else
``~/.config/healthassistant-importer/config.toml``); a few values can come from the
environment instead (HA_URL, HA_HOST, HA_IMPORTER_TIMEZONE, HA_IMPORTER_ALLOWED_HOSTS,
HA_IMPORTER_MAX_UPLOAD_MB, HA_IMPORTER_LOINC), so the image needs no file for a first
run.

    ha_url = "https://health.example.org"
    timezone = "America/New_York"

    loinc_table = "~/.local/share/healthassistant-importer/loinc.sqlite"   # the default

    [[source]]
    id = "endo"          # never change it: every record id is derived from it
    name = "Example Endocrinology"

A *source* is the provider a document comes from. Its ``id`` namespaces the record
ids (ha_importer.ids), so importing the same document twice updates the same rows,
and its ``name`` is the facility the visits are put at.
"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_PATH = Path("~/.config/healthassistant-importer/config.toml")
_SOURCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
# The source a document is put under when the config names none.
UPLOADS = ("uploads", "Uploaded documents")


class ConfigError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Source:
    id: str
    name: str


@dataclass(frozen=True)
class Settings:
    ha_url: str = ""
    # Only when ha_url is Health Assistant's backend container itself: the Host its
    # APP_URL names (phr_sync.clients.HealthAssistant). Empty: ha_url's own.
    ha_host: str = ""
    timezone: str = ""
    sources: tuple[Source, ...] = (Source(*UPLOADS),)
    # Host headers the app answers to (a guard against DNS rebinding: a web page
    # elsewhere must not reach a signed-in session through a name it controls).
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    max_upload_mb: int = 50
    # LOINC's table as `ha-importer loinc build` writes it (ha_importer.loinc); empty:
    # the default path. Required by `serve`.
    loinc_table: str = ""

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone or "UTC")

    @property
    def ha_web(self) -> str:
        """Health Assistant's address in a browser: ha_url, unless that is the backend
        container itself (ha_host set), whose public name is then ha_host."""
        return f"https://{self.ha_host}" if self.ha_host else self.ha_url

    def source(self, source_id: str) -> Source | None:
        return next((s for s in self.sources if s.id == source_id), None)


def _sources(raw: Any, problems: list[str]) -> tuple[Source, ...]:
    if raw is None:
        out = [Source(*UPLOADS)]
    elif not isinstance(raw, list) or not raw:
        problems.append("source: expected one or more [[source]] tables")
        out = []
    else:
        out = _source_tables(raw, problems)
    return tuple(out)


def _source_tables(raw: list[Any], problems: list[str]) -> list[Source]:
    out: list[Source] = []
    for n, table in enumerate(raw, 1):
        if not isinstance(table, dict):
            problems.append(f"source #{n}: expected a table")
            continue
        sid, name = table.get("id"), table.get("name")
        if not isinstance(sid, str) or not _SOURCE_ID.match(sid):
            problems.append(
                f"source #{n}: id must be 1-40 lower-case letters, digits or '-' (got {sid!r})"
            )
            continue
        if not isinstance(name, str) or not name.strip():
            problems.append(f"source #{n} ({sid}): name is required")
            continue
        if any(s.id == sid for s in out):
            problems.append(f"source #{n}: id {sid!r} is used twice")
            continue
        out.append(Source(sid, name.strip()))
    return out


def _zone(name: str, problems: list[str]) -> str:
    if not name:
        return ""
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f"timezone: unknown zone {name!r} (e.g. America/New_York)")
    return name


def _hosts(raw: Any, problems: list[str]) -> tuple[str, ...]:
    if isinstance(raw, str):
        raw = [h.strip() for h in raw.split(",")]
    if not isinstance(raw, list) or not all(isinstance(h, str) and h for h in raw):
        problems.append("allowed_hosts: expected a list of host names")
        return Settings.allowed_hosts
    return tuple(raw)


def _max_upload_mb(env_value: str | None, data: dict[str, Any], problems: list[str]) -> int:
    """HA_IMPORTER_MAX_UPLOAD_MB (digits), else the file's max_upload_mb (an integer)."""
    raw: Any = data.get("max_upload_mb", Settings.max_upload_mb)
    if env_value and env_value.strip():
        text = env_value.strip()
        raw = int(text) if text.isascii() and text.isdigit() else text
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        problems.append("max_upload_mb: expected a whole number of megabytes, at least 1")
        return Settings.max_upload_mb
    return raw


def parse(data: dict[str, Any], env: dict[str, str] | None = None) -> Settings:
    """Settings from a parsed config file, with the environment's overrides."""
    e = os.environ if env is None else env
    problems: list[str] = []
    known = {
        "ha_url",
        "ha_host",
        "timezone",
        "source",
        "allowed_hosts",
        "max_upload_mb",
        "loinc_table",
    }
    extra = sorted(set(data) - known)
    if extra:
        problems.append(f"unknown keys {extra}")
    ha_url = str(e.get("HA_URL") or data.get("ha_url") or "").strip().rstrip("/")
    ha_host = str(e.get("HA_HOST") or data.get("ha_host") or "").strip()
    timezone = _zone(str(e.get("HA_IMPORTER_TIMEZONE") or data.get("timezone") or ""), problems)
    hosts_raw = e.get("HA_IMPORTER_ALLOWED_HOSTS") or data.get("allowed_hosts")
    hosts = _hosts(hosts_raw, problems) if hosts_raw is not None else Settings.allowed_hosts
    max_mb = _max_upload_mb(e.get("HA_IMPORTER_MAX_UPLOAD_MB"), data, problems)
    sources = _sources(data.get("source"), problems)
    loinc_table = e.get("HA_IMPORTER_LOINC") or data.get("loinc_table") or ""
    if not isinstance(loinc_table, str):
        problems.append("loinc_table: expected the path `ha-importer loinc build` wrote")
        loinc_table = ""
    if problems:
        raise ConfigError(problems)
    return Settings(
        ha_url=ha_url,
        ha_host=ha_host,
        timezone=timezone,
        sources=sources,
        allowed_hosts=hosts,
        max_upload_mb=max_mb,
        loinc_table=loinc_table.strip(),
    )


def config_path(explicit: str | None = None, env: dict[str, str] | None = None) -> Path:
    e = os.environ if env is None else env
    return Path(explicit or e.get("HA_IMPORTER_CONFIG") or DEFAULT_PATH).expanduser()


def load(explicit: str | None = None, env: dict[str, str] | None = None) -> Settings:
    """The settings in the config file (none is fine: defaults and environment)."""
    path = config_path(explicit, env)
    if not path.exists():
        if explicit:
            raise ConfigError([f"{path}: no such file"])
        return parse({}, env)
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError([f"{path}: not valid TOML ({exc})"]) from exc
    except OSError as exc:
        # A directory, say: what a container bind-mount of a missing file leaves.
        raise ConfigError([f"{path}: cannot read it ({exc.strerror or exc})"]) from exc
    return parse(data, env)
