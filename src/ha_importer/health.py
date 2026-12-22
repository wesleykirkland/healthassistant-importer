"""Health Assistant: signing in and listing patients.

The import itself goes through ``phr_sync.clients.HealthAssistant``. Its bundle
import is gated on the Manager or Admin role and refuses API tokens (a ``RoleChecker``
on the endpoint), so this app signs in as a person, with a Manager account that has
no MFA, the same way yourphr-sync does.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from phr_sync.clients import HealthAssistant, SyncError

from ha_importer import telemetry
from ha_importer.config import Settings

PAGE = 50


@dataclass(frozen=True)
class Patient:
    id: str
    name: str
    birth_date: str


def _name(raw: Any) -> str:
    if isinstance(raw, list):
        raw = next((n for n in raw if isinstance(n, dict)), raw[0] if raw else "")
    if isinstance(raw, dict):
        text = raw.get("text")
        if not text:
            given = raw.get("given") or []
            given = " ".join(given) if isinstance(given, list) else str(given)
            text = f"{given} {raw.get('family') or ''}"
        raw = text
    return " ".join(str(raw or "").split()) or "(unnamed)"


def sign_in(
    settings: Settings,
    email: str,
    password: str,
    transport: httpx.BaseTransport | None = None,
) -> HealthAssistant:
    """A client signed in as ``email``. Raises SyncError (wrong password, MFA, ...)."""
    if not settings.ha_url:
        raise SyncError("Health Assistant's address is not set (ha_url in the config, or HA_URL)")
    ha = HealthAssistant(settings.ha_url, host=settings.ha_host, transport=transport)
    telemetry.instrument_http(ha.http)  # a client span for every call, phr_sync's too
    try:
        ha.sign_in(email, password)
    except SyncError:
        ha.close()
        raise
    except httpx.HTTPError as exc:
        ha.close()
        raise SyncError(f"cannot reach Health Assistant at {settings.ha_url}: {exc}") from exc
    return ha


def patients(ha: HealthAssistant) -> list[Patient]:
    """Every patient the account can see, by name."""
    out: list[Patient] = []
    while True:
        r = ha.http.get("/api/v1/patients", params={"limit": PAGE, "offset": len(out)})
        if r.status_code >= 400:
            raise SyncError(f"Health Assistant patients: HTTP {r.status_code}")
        data = r.json()
        page = data if isinstance(data, list) else (data.get("items") or [])
        rows = [p for p in page if isinstance(p, dict) and p.get("id")]
        out.extend(
            Patient(str(p["id"]), _name(p.get("name")), str(p.get("birth_date") or "")[:10])
            for p in rows
        )
        if len(page) < PAGE:
            return sorted(out, key=lambda p: p.name.lower())
