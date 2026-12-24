"""``ha-importer catalog plan`` / ``apply`` against the pinned Health Assistant.

As a Manager, readings are imported the way a lab's arrive (short names, one test
under two codes, names with no code at all), and Health Assistant makes its own
household biomarkers for them: named as printed, in no category. The commands then
run as a person runs them, from this machine, with the made-up LOINC table
scripts/e2e.sh builds; what Health Assistant holds afterwards is read back over its
API.

Health Assistant 0.17.1 failed every biomarker create and update a Manager sent
(HTTP 500, a seed-provenance row its own row-level security refused); 0.18.2 takes
them, so a plan's codes, names, categories, merges and ranges are all done. What a
Manager still cannot do is add a unit (HTTP 403: units are global, so only a system
admin may), so a range in a unit Health Assistant lacks fails, on its own.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

import pytest
from conftest import HA_HOST, HA_URL, HERE, MANAGER, Stack
from phr_sync.clients import HealthAssistant

from ha_importer import __main__ as cli
from ha_importer import catalog, importer, loinc

# Readings: (name, LOINC code or "", value, unit, printed range or None). Health
# Assistant makes a biomarker for each name it has not seen (by code, else name).
READINGS = [
    ("alb", "61151-7", 4.1, "g/dL", None),
    ("Albumin (lab)", "1751-7", 4.0, "g/dL", None),
    ("Albumin (lab)", "1751-7", 4.2, "g/dL", None),
    ("Creat urine", "2161-8", 90, "mg/dL", None),
    ("Calcium, corrected for albumin", "", 8.3, "mg/dL", (8.4, 10.2)),
    ("Calcium, corrected for albumin", "", 9.1, "mg/dL", (8.4, 10.2)),
    # Not "HGB": Health Assistant would link that to its own Hemoglobin by an alias.
    # The importer reads "Hgb." as hemoglobin (a trailing dot aside).
    ("Hgb.", "", 14.1, "g/dL", (13.2, 16.6)),
]


def _ok(r: Any, what: str) -> Any:
    assert r.status_code < 400, f"{what}: HTTP {r.status_code} {r.text[:500]}"
    return r.json() if r.content else None


def _reading(i: int, text: str, code: str, value: float, unit: str, printed: Any) -> dict:
    r: dict[str, Any] = {
        "resourceType": "Observation",
        "id": f"catalog-e2e-{i}",
        "status": "final",
        "category": [{"coding": [{"code": "laboratory"}]}],
        "code": {"text": text},
        "effectiveDateTime": f"2024-0{i % 9 + 1}-01",
        "valueQuantity": {"value": value, "unit": unit},
    }
    if code:
        r["code"]["coding"] = [{"system": "http://loinc.org", "code": code}]
    if printed:
        r["referenceRange"] = [
            {"low": {"value": printed[0], "unit": unit}, "high": {"value": printed[1]}}
        ]
    return r


@pytest.fixture(scope="module")
def seeded(stack: Stack, ha: HealthAssistant) -> dict[str, str]:
    """name -> id of each household biomarker Health Assistant made for them."""
    readings = [_reading(i, *row) for i, row in enumerate(READINGS)]
    out = importer.run(ha, readings, source_key="catalog-e2e", patient_id=stack.patient_id)
    assert out.ok, out.errors
    linked = {o["code"]["text"]: o["biomarker_id"] for o in _observations(ha, stack.patient_id)}
    rows = _catalog(ha)
    ids = {name: str(linked[name]) for name, *_ in READINGS}
    for name, bid in ids.items():
        row = rows[bid]
        assert (row["name"], row["scope"], row["class_concept_id"]) == (name, "tenant", None)
    return ids


def _observations(ha: HealthAssistant, patient: str) -> list[dict[str, Any]]:
    data = _ok(
        ha.http.get("/api/v1/observations", params={"patient_id": patient, "limit": 500}),
        "observations",
    )
    return data["items"] if isinstance(data, dict) else data


def _catalog(ha: HealthAssistant) -> dict[str, dict[str, Any]]:
    return {str(b["id"]): b for b in catalog.read_catalog(ha)}


def _units(ha: HealthAssistant) -> dict[str, str]:
    units = _ok(ha.http.get("/api/v1/biomarkers/units"), "units")
    return {u["symbol"]: str(u["id"]) for u in units}


def _table_path() -> str:
    return os.environ.get("HA_IMPORTER_LOINC") or str(HERE / "loinc.sqlite")


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("HA_URL", HA_URL)
    monkeypatch.setenv("HA_HOST", HA_HOST)
    monkeypatch.setenv("HA_PASSWORD", MANAGER[1])
    monkeypatch.setenv("HA_IMPORTER_CONFIG", str(tmp_path / "none.toml"))
    monkeypatch.setenv("HA_IMPORTER_LOINC", _table_path())

    def run(*args: str) -> int:
        return cli.main(["catalog", *args, "--email", MANAGER[0]])

    return run


def _only(plan: Path, ids: set[str]) -> None:
    """Untick every change but those of ``ids`` (other tests' biomarkers are theirs)."""
    data = tomllib.loads(plan.read_text())
    changes, meta = catalog.loads(data)
    for c in changes:
        c.apply = c.apply and (c.biomarker in ids or c.target in ids)
    p = catalog.Plan(changes, data.get("left_alone", {}), meta["fingerprint"], meta["loinc"])
    plan.write_text(catalog.dumps(p, meta["ha_url"]))


def test_plan_and_apply(
    seeded: dict[str, str], ha: HealthAssistant, stack: Stack, run, tmp_path: Path, capsys
) -> None:
    alb, albumin, creat = seeded["alb"], seeded["Albumin (lab)"], seeded["Creat urine"]
    calcium, hgb = seeded["Calcium, corrected for albumin"], seeded["Hgb."]

    plan = tmp_path / "plan.toml"
    assert run("plan", "-o", str(plan)) == 0
    data = tomllib.loads(plan.read_text())
    changes, _ = catalog.loads(data)
    mine = {(c.kind, c.biomarker): c for c in changes if c.biomarker in seeded.values()}
    assert mine["merge", alb].apply
    assert mine["merge", alb].target == albumin
    assert mine["rename", creat].name == "Creatinine, urine"
    assert mine["categorize", creat].category_slug == "urine-laboratory"
    assert mine["categorize", creat].category_id  # by id: not a biomarker class
    # Coded by the importer's own name for the test, filed, given the printed range
    assert mine["code", calcium].apply
    assert mine["code", calcium].code == "46099-8"
    assert mine["categorize", calcium].category_slug == "blood-laboratory"
    rng = mine["range", calcium]
    assert (rng.apply, rng.low, rng.high, rng.unit) == (True, 8.4, 10.2, "mg/dL")
    assert rng.unit_id == _units(ha)["mg/dL"]
    assert "2 of 2 readings in mg/dL printed it" in rng.why
    # Hgb. is the test of the system's Hemoglobin: coded, it would take that one's
    # readings, and a Manager cannot merge into it
    assert not mine["code", hgb].apply
    assert "Health Assistant's own Hemoglobin" in mine["code", hgb].warnings[0]
    assert not any(c.apply for (kind, bid), c in mine.items() if bid == hgb and kind != "range")
    kept = " ".join(v for k, vs in data["left_alone"].items() if "kept apart" in k for v in vs)
    assert "Hgb. (LOINC 718-7)" in kept
    _only(plan, set(seeded.values()))
    capsys.readouterr()

    # 1: one change failed (a range in a unit a Manager cannot add), said per change
    assert run("apply", str(plan), "--yes") == 1
    out = capsys.readouterr().out
    assert "    done  range: Calcium, corrected for albumin" in out
    assert "    done  merge: alb" in out
    assert "    done  code: Calcium, corrected for albumin" in out
    assert "    done  rename: Creat urine" in out
    assert "  failed  range: Hgb." in out
    assert "Health Assistant unit \u201cg/dL\u201d: HTTP 403" in out

    rows = _catalog(ha)
    # The range went in: a stratified row in the readings' unit, no global min/max
    (made,) = rows[calcium]["reference_ranges"]
    assert (made["low"], made["high"], made["unit_id"], made["sex"]) == (
        8.4,
        10.2,
        _units(ha)["mg/dL"],
        None,
    )
    assert rows[calcium]["reference_range_min"] is None
    listed = _ok(ha.http.get(f"/api/v1/biomarkers/{calcium}/reference-ranges"), "ranges")
    assert [(r["low"], r["high"]) for r in listed] == [(8.4, 10.2)]
    # The updates went through: coded, renamed, and the merge deleted the duplicate
    # and relinked its readings
    assert rows[calcium]["code"] == "46099-8"
    assert rows[creat]["name"] == "Creatinine, urine"
    assert alb not in rows
    assert rows[hgb]["reference_ranges"] == []
    linked = {o["code"]["text"]: o["biomarker_id"] for o in _observations(ha, stack.patient_id)}
    assert linked["alb"] == albumin

    # Again: what was done is skipped; the range in the unit it cannot add fails as before
    assert run("apply", str(plan), "--yes") == 1
    assert " already  range: Calcium, corrected for albumin" in capsys.readouterr().out


def test_a_system_admin_merges_into_the_systems_own(
    seeded: dict[str, str], ha: HealthAssistant, stack: Stack
) -> None:
    """Signed in as the system admin (with the setup's token: an admin's password
    sign-in waits on MFA enrolment, which the command cannot do), Hgb. is merged into
    Health Assistant's own Hemoglobin: its reading moves there, its name becomes an
    alias of it. No code change: it is deleted. Its readings are in g/dL and the
    system's in g/L, so the merge is proposed unticked; ticked, it goes through."""
    hgb = seeded["Hgb."]
    admin = HealthAssistant(HA_URL, host=HA_HOST, token=stack.admin_token)
    assert catalog.is_system_admin(admin)
    assert not catalog.is_system_admin(ha)
    plan = catalog.plan(
        catalog.read_catalog(admin),
        catalog.read_observations(admin),
        loinc.load(_table_path()),
        catalog.read_concepts(admin),
        catalog.read_units(admin),
        system_admin=True,
    )
    mine = [c for c in plan.changes if c.biomarker == hgb]
    (system,) = [b for b in catalog.read_catalog(admin) if b["code"] == "718-7"]
    assert system["tenant_id"] is None
    (merge,) = [c for c in mine if c.kind == "merge"]
    assert merge.target == str(system["id"])
    # Health Assistant's Hemoglobin is kept in g/L: proposed, for the person to tick
    assert (merge.apply, merge.warnings) == (False, ["units differ: g/L, g/dL"])
    merge.apply = True
    assert [c for c in mine if c.kind == "code"] == []
    (result,) = catalog.apply(admin, [merge])
    assert (result.outcome, result.detail) == ("done", "1 readings relinked")
    rows = _catalog(ha)
    assert hgb not in rows
    assert "Hgb." in rows[str(system["id"])]["aliases"]
    linked = {o["code"]["text"]: o["biomarker_id"] for o in _observations(ha, stack.patient_id)}
    assert linked["Hgb."] == str(system["id"])
    admin.close()
