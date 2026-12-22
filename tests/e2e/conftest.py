"""The end-to-end stack, set up the way a person would set up their own.

scripts/e2e.sh starts tests/e2e/compose.yml and points E2E_ENV_FILE at its
generated secrets. These fixtures then, over Health Assistant's own API, run its
first-run setup (a system admin and a tenant), install the default catalog, and add a
Manager account for the importer (admins must enrol MFA, which the importer cannot
sign in with) and the patient the documents belong to.

test_e2e.py then uses the importer as a person would, through its web pages, and
reads back what arrived with phr_sync's Health Assistant client.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from phr_sync.clients import HealthAssistant

HERE = Path(__file__).resolve().parent
HA_URL = f"http://127.0.0.1:{os.environ.get('E2E_HA_PORT', '18000')}"
HA_HOST = "health.e2e.test"
IMPORTER_URL = f"http://127.0.0.1:{os.environ.get('E2E_IMPORTER_PORT', '18765')}"

ADMIN = ("admin@example.com", "e2e-admin-password")
MANAGER = ("importer@example.com", "e2e-importer-password")
PATIENT = {"name": {"given": ["Jane", "Q"], "family": "Sample"}, "birth_date": "1990-01-02"}


def _env_file() -> Path:
    path = os.environ.get("E2E_ENV_FILE")
    if not path:
        pytest.skip("the end-to-end stack is not up: run `mise run e2e`")
    return Path(path)


def _secrets(env_file: Path) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)
    return {k: v for k, v in pairs}


def _ok(r: httpx.Response, what: str) -> httpx.Response:
    assert r.status_code < 400, f"{what}: HTTP {r.status_code} {r.text[:500]}"
    return r


def _ha_http(token: str = "") -> httpx.Client:
    headers = {"Host": HA_HOST, "X-Forwarded-Proto": "https"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=f"{HA_URL}/api/v1", headers=headers, timeout=120)


def _set_up_health_assistant(setup_token: str) -> tuple[str, str]:
    """The first-run setup, the catalog, the importer's Manager and the patient.
    Returns the patient id, and the system admin's access token (from the setup:
    an admin's password sign-in waits on MFA enrolment)."""
    with _ha_http() as anon:
        r = _ok(
            anon.post(
                "/auth/setup",
                json={
                    "email": ADMIN[0],
                    "password": ADMIN[1],
                    "full_name": "E2E Admin",
                    "tenant_name": "E2E",
                    "setup_token": setup_token,
                },
            ),
            "Health Assistant setup",
        )
    with _ha_http(r.json()["access_token"]) as admin:
        # Clinical writes are refused until a catalog is installed.
        _ok(admin.post("/admin/seed-sources/install-default"), "install the default catalog")
        user = _ok(
            admin.post(
                "/users",
                json={"email": MANAGER[0], "password": MANAGER[1], "full_name": "Importer"},
            ),
            "create the importer's account",
        ).json()
        # The bundle import is gated on Manager; a role change needs the password again.
        _ok(
            admin.post("/auth/step-up", json={"action": "role_change", "password": ADMIN[1]}),
            "step up for the role change",
        )
        _ok(admin.put(f"/users/{user['id']}", params={"role": "MANAGER"}), "make it a Manager")
        patient = _ok(admin.post("/patients", json=PATIENT), "create the patient").json()
    return str(patient["id"]), str(r.json()["access_token"])


@dataclass
class Stack:
    patient_id: str
    admin_token: str = ""

    def health_assistant(self) -> HealthAssistant:
        """phr_sync's client, signed in as the importer's account, to read back."""
        ha = HealthAssistant(HA_URL, host=HA_HOST)
        ha.sign_in(*MANAGER)
        return ha


@pytest.fixture(scope="session")
def stack() -> Stack:
    # Nothing to tear down here: scripts/e2e.sh removes the whole stack afterwards.
    env_file = _env_file()
    return Stack(*_set_up_health_assistant(_secrets(env_file)["HA_SETUP_TOKEN"]))


@pytest.fixture(scope="session")
def ha(stack: Stack) -> Iterator[HealthAssistant]:
    client = stack.health_assistant()
    yield client
    client.close()


@pytest.fixture
def browser() -> Iterator[httpx.Client]:
    """The importer's web app, as a browser reaches it (cookies kept, no redirects
    followed, so each step's answer can be checked)."""
    with httpx.Client(base_url=IMPORTER_URL, timeout=300) as client:
        yield client
