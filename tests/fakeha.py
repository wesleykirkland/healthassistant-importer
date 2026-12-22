"""A fake Health Assistant for httpx.MockTransport: just enough of its API for the
sign-in, the patient list and what phr_sync's import and follow-up steps call.

What a bundle import stores is kept the way Health Assistant 0.17.1 lists it back
(the shapes seen from the e2e stack: ``GET /observations`` is ``{"items", "total"}``
with ``code``, ``effective_datetime``, ``value_quantity``, ``raw_value``; a Condition
becomes a clinical event under its own id; ...), so reading a document again sees it."""

from __future__ import annotations

import json
import re
from typing import Any

import httpx

PATIENT_ID = "6f1c2a4e-8b3d-4c5e-9f7a-1b2c3d4e5f60"
EMAIL = "manager@example.test"
PASSWORD = "correct horse"


class FakeHA:
    def __init__(self) -> None:
        self.patients: list[Any] = [
            {"id": PATIENT_ID, "name": "Jane Q Sample", "birth_date": "1990-01-02T00:00:00"},
            {
                "id": "other",
                "name": {"given": ["Sam"], "family": "Example"},
                "birth_date": "1985-05-05",
            },
        ]
        self.patients_as_items = False
        self.patients_status = 200
        self.import_mode = "ok"  # ok | reject | partial | http500
        self.events_status = 200
        self.imports: list[dict] = []
        self.events: dict[str, dict] = {}
        self.exams: list[dict] = []
        self.doctors: list[dict] = []
        self.orgs: list[dict] = []
        self.documents: list[dict] = []
        self.uploads: list[bytes] = []
        self.observations: list[dict] = []
        self.medications: list[dict] = []
        self.allergies: list[dict] = []
        self.vaccinations: list[dict] = []
        # The biomarker catalog, as GET /biomarkers/ lists it: a system entry, and
        # the account's own (Health Assistant adds one per new test name it imports).
        self.biomarkers: list[dict] = [
            {
                "id": "bio-glucose",
                "slug": "fasting-glucose",
                "coding_system": "loinc",
                "code": "2345-7",
                "name": "Fasting Glucose",
                "aliases": ["Glucose", "FBS"],
                "value_type": "quantity",
                "class_concept_slug": "blood-laboratory",
                "class_concept_name": "Blood Laboratory",
                "scope": "system",
                "tenant_id": None,
            }
        ]
        # A list endpoint -> the HTTP status it fails with ("observations", "allergies", ...).
        self.fail_lists: dict[str, int] = {}
        self.requests: list[httpx.Request] = []
        self.unreachable = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            raise httpx.ConnectError("connection refused", request=request)
        path = request.url.path
        if path == "/api/v1/auth/login":
            return self._login(request)
        if request.headers.get("authorization") != "Bearer tok-1":
            return httpx.Response(401, json={"detail": "not signed in"})
        if path == "/api/v1/patients":
            return self._patients(request)
        if path == "/api/v1/import/fhir":
            return self._import(request)
        failed = self._failed(path, request.method)
        if failed is not None:
            return failed
        if path.startswith("/api/v1/clinical-events"):
            return self._events(request)
        if path.startswith("/api/v1/examinations"):
            return self._exams(request)
        if path in ("/api/v1/doctors", "/api/v1/organizations"):
            table = self.doctors if path.endswith("doctors") else self.orgs
            if request.method == "GET":
                return httpx.Response(200, json=table)
            row = {"id": f"{path.rsplit('/', 1)[1]}-{len(table)}", **json.loads(request.content)}
            table.append(row)
            return httpx.Response(201, json=row)
        if path == "/api/v1/documents":
            return self._documents(request)
        if path == "/api/v1/observations":
            offset = int(request.url.params["offset"])
            limit = int(request.url.params["limit"])
            page = self.observations[offset : offset + limit]
            return httpx.Response(200, json={"items": page, "total": len(self.observations)})
        if path == "/api/v1/biomarkers/":
            return httpx.Response(200, json=self.biomarkers)
        if path.startswith("/api/v1/allergies/patient/"):
            return httpx.Response(200, json=self.allergies)
        if path.startswith("/api/v1/vaccines/patient/"):
            return httpx.Response(200, json=self.vaccinations)
        if path.startswith("/api/v1/vaccines"):
            return httpx.Response(200, json=[])
        if path.startswith("/api/v1/medications/patient/"):
            return httpx.Response(200, json=self.medications)
        return httpx.Response(404, json={"detail": f"no route {path}"})

    def _failed(self, path: str, method: str) -> httpx.Response | None:
        """A list endpoint set to fail (``fail_lists``)."""
        if method != "GET":
            return None
        for name, status in self.fail_lists.items():
            if name in path:
                return httpx.Response(status, json={"detail": "down"})
        return None

    def _documents(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=self.documents)
        self.uploads.append(request.content)
        form = request.content
        name = re.search(rb'filename="([^"]+)"', form)
        patient = re.search(rb'name="patient_id"\r\n\r\n([^\r]+)', form)
        doc = {
            "id": f"doc-{len(self.documents)}",
            "filename": name.group(1).decode() if name else "x",
            "patient_id": patient.group(1).decode() if patient else None,
            "examination_id": None,
        }
        self.documents.append(doc)
        return httpx.Response(200, json=doc)

    def _login(self, request: httpx.Request) -> httpx.Response:
        form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
        if form.get("password") == "correct+horse":
            return httpx.Response(200, json={"access_token": "tok-1", "token_type": "bearer"})
        if form.get("password") == "mfa":
            return httpx.Response(401, json={"detail": "mfa_required"})
        return httpx.Response(401, json={"detail": "Incorrect email or password"})

    def _patients(self, request: httpx.Request) -> httpx.Response:
        if self.patients_status != 200:
            return httpx.Response(self.patients_status, json={"detail": "nope"})
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        page = self.patients[offset : offset + limit]
        return httpx.Response(200, json={"items": page} if self.patients_as_items else page)

    def _import(self, request: httpx.Request) -> httpx.Response:
        if self.import_mode == "http500":
            return httpx.Response(500, json={"detail": "boom"})
        body = request.content
        bundle = json.loads(body[body.index(b"{") : body.rindex(b"}") + 1])
        self.imports.append(bundle)
        n = len(bundle["entry"])
        if self.import_mode == "reject":
            return httpx.Response(
                200,
                json={"status": "partial", "created_resources": {}, "errors": ["invalid"]},
            )
        if self.import_mode == "partial":
            return httpx.Response(
                200,
                json={
                    "status": "partial",
                    "created_resources": {"Observation": n - 1},
                    "updated_resources": {"Observation": 1},
                    "errors": ["one refused"],
                    "warnings": ["Skipped unsupported FHIR resource type: Device"],
                },
            )
        for entry in bundle["entry"]:
            self._store(entry["resource"])
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "created_resources": {"Observation": n},
                "updated_resources": {},
                "errors": [],
            },
        )

    def _store(self, r: dict[str, Any]) -> None:
        """One imported record, kept (or replaced, by id) as Health Assistant lists it."""
        rtype, rid = r["resourceType"], r["id"]
        if rtype == "Observation":
            quantity = r.get("valueQuantity")
            row = {
                "id": rid,
                "code": r.get("code"),
                "effective_datetime": r.get("effectiveDateTime"),
                "value_quantity": quantity,
                "value_string": r.get("valueString"),
                "value_codeable_concept": r.get("valueCodeableConcept"),
                "component": r.get("component"),
                "raw_value": (quantity or {}).get("value"),
                "normalized_value": (quantity or {}).get("value"),
            }
            _put(self.observations, row)
            self._biomarker(r)
        elif rtype in ("MedicationStatement", "MedicationRequest"):
            row = {
                "id": rid,
                "code": r.get("medicationCodeableConcept"),
                "status": "ACTIVE",
                "start_date": None,
            }
            _put(self.medications, row)
        elif rtype == "AllergyIntolerance":
            _put(self.allergies, {"id": rid, "code": r.get("code")})
        elif rtype == "Condition":
            coding = ((r.get("code") or {}).get("coding") or [{}])[0]
            self.events[rid] = {
                "id": rid,
                "title": (r.get("code") or {}).get("text"),
                "coding_system": "custom" if coding.get("code") else None,
                "code": coding.get("code"),
                "onset_date": r.get("onsetDateTime"),
                "event_metadata": {},
                "examinations": [],
            }
        elif rtype == "Encounter":
            day = str((r.get("period") or {}).get("start") or "")[:10]
            row = {"id": rid, "examination_date": day, "doctors": [], "organization": None}
            _put(self.exams, row)

    def _events(self, request: httpx.Request) -> httpx.Response:
        if self.events_status != 200:
            return httpx.Response(self.events_status, json={"detail": "down"})
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(200, json=list(self.events.values()))
        if request.method == "DELETE":
            self.events.pop(path.rsplit("/", 1)[1], None)
            return httpx.Response(200, json={})
        body = json.loads(request.content)
        if request.method == "POST":
            event_id = f"ev-{len(self.events)}"
            self.events[event_id] = {"id": event_id, **body}
            return httpx.Response(200, json=self.events[event_id])
        event_id = path.rsplit("/", 1)[1]
        self.events[event_id].update(body)
        return httpx.Response(200, json=self.events[event_id])

    def _exams(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=self.exams)
        exam_id = request.url.path.rsplit("/", 1)[1]
        exam = next(e for e in self.exams if e["id"] == exam_id)
        exam.update(json.loads(request.content))
        return httpx.Response(200, json=exam)

    def _biomarker(self, r: dict[str, Any]) -> None:
        """Health Assistant's import adds a biomarker for a test name it does not know."""
        text = (r.get("code") or {}).get("text")
        codes = {c.get("code") for c in (r.get("code") or {}).get("coding") or []}
        known = any(
            b["code"] in codes or b["name"].lower() == str(text).lower() for b in self.biomarkers
        )
        if text and not known:
            slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
            row = {"id": f"bio-{slug}", "slug": slug, "code": None, "name": text}
            self.biomarkers.append(
                row | {"aliases": [], "value_type": "quantity", "tenant_id": "tenant-1"}
            )


def _put(table: list[dict], row: dict) -> None:
    """A PUT by id: the row replaces the one with its id, or is added."""
    table[:] = [r for r in table if r["id"] != row["id"]]
    table.append(row)
