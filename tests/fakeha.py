"""A fake Health Assistant for httpx.MockTransport: just enough of its API for the
sign-in, the patient list and what phr_sync's import and follow-up steps call.

What a bundle import stores is kept the way Health Assistant 0.17.1 lists it back
(the shapes seen from the e2e stack: ``GET /observations`` is ``{"items", "total"}``
with ``code``, ``effective_datetime``, ``value_quantity``, ``raw_value``; a Condition
becomes a clinical event under its own id; ...), so reading a document again sees it."""

from __future__ import annotations

import json
import re
import uuid
from typing import Any

import httpx

# Health Assistant's examination categories (concepts); only the first two are also
# biomarker classes, the only ones a biomarker's ``class_concept_slug`` resolves to.
CONCEPTS = {
    "blood-laboratory": "Blood Laboratory",
    "vital-signs": "Vital Signs",
    "urine-laboratory": "Urine Laboratory",
    "laboratory-tests": "Laboratory Tests",
    "pathology": "Pathology",
}
BIOMARKER_CLASSES = ("blood-laboratory", "vital-signs")
QUANTITY_TYPES = {
    "MASS_CONCENTRATION",
    "MOLAR_CONCENTRATION",
    "NUMBER_CONCENTRATION",
    "PERCENTAGE",
    "PRESSURE",
    "VOLUME",
    "MASS",
    "TIME",
    "RATIO",
    "TEMPERATURE",
    "OTHER",
}
# Health Assistant's unit table (a few), as GET /biomarkers/units lists it.
UNITS = [
    {"id": f"unit-{n}", "symbol": symbol, "name": symbol, "quantity_type": "x"}
    for n, symbol in enumerate(["mg/dL", "g/dL", "mmol/L", "mEq/L", "U/L", "pg/mL", "%"])
]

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
        # A catalog write -> the HTTP status it fails with: "create", "patch", "delete",
        # "remap" (each, or "<write>:<biomarker id>" for one biomarker only).
        self.fail_writes: dict[str, int] = {}
        self.units: list[dict] = list(UNITS)
        self.role = "MANAGER"  # SYSTEM_ADMIN may write system biomarkers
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
        if path.startswith("/api/v1/biomarkers/"):
            return self._catalog(request)
        if path == "/api/v1/users/me":
            return httpx.Response(200, json={"id": "u1", "role": self.role})
        if path == "/api/v1/concepts":
            rows = [
                {"id": f"concept-{slug}", "slug": slug, "name": name}
                for slug, name in CONCEPTS.items()
            ]
            return httpx.Response(200, json=rows)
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
            params = request.url.params
            if "limit" in params:  # a paged read
                start = int(params.get("offset", 0))
                page = self.documents[start : start + int(params["limit"])]
                return httpx.Response(200, json=page)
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
                "biomarker_id": self._biomarker(r),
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

    def _biomarker(self, r: dict[str, Any]) -> str | None:
        """The biomarker Health Assistant's import links a reading to: by its first
        LOINC code, else its name, else an alias (household rows first); else one it
        adds, named after the reading."""
        text = str((r.get("code") or {}).get("text") or "")
        codings = (r.get("code") or {}).get("coding") or []
        code = next((c.get("code") for c in codings if "loinc" in str(c.get("system"))), None)
        ordered = sorted(self.biomarkers, key=lambda b: b.get("tenant_id") is None)
        tiers = [
            lambda b: bool(code) and b.get("code") == code,
            lambda b: bool(text) and str(b.get("name")).lower() == text.lower(),
            lambda b: bool(text) and text.lower() in {a.lower() for a in b.get("aliases") or []},
        ]
        found = next((b for tier in tiers for b in ordered if tier(b)), None)
        if found is not None:
            return found["id"]
        if not text:
            return None
        slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
        made = str(uuid.uuid5(uuid.NAMESPACE_URL, f"auto/{slug}"))  # no name in a URL
        row = {"id": made, "slug": slug, "code": code, "name": text}
        system = "loinc" if code else "custom"
        self.biomarkers.append(
            row
            | {
                "coding_system": system,
                "aliases": [],
                "value_type": "quantity",
                "tenant_id": "tenant-1",
                "scope": "tenant",
            }
        )
        return row["id"]

    # ---- the catalog's writes ----------------------------------------------------

    def _write_fails(self, what: str, bid: str = "") -> httpx.Response | None:
        status = self.fail_writes.get(f"{what}:{bid}") or self.fail_writes.get(what)
        return httpx.Response(status, json={"detail": "nope"}) if status else None

    def _row(self, bid: str) -> dict | None:
        return next((b for b in self.biomarkers if b["id"] == bid), None)

    def _classify(self, row: dict, body: dict) -> httpx.Response | None:
        """class_concept_id: any concept; a slug: only a biomarker class (as 0.17.1)."""
        if body.get("class_concept_id"):
            slug = str(body.pop("class_concept_id")).removeprefix("concept-")
        elif body.get("class_concept_slug"):
            slug = body.pop("class_concept_slug")
            if slug not in BIOMARKER_CLASSES:
                return httpx.Response(400, json={"detail": "class concept not found"})
        else:
            return None
        row.update(
            class_concept_id=f"concept-{slug}",
            class_concept_slug=slug,
            class_concept_name=CONCEPTS[slug],
        )
        return None

    def _catalog(self, request: httpx.Request) -> httpx.Response:
        rest = request.url.path.removeprefix("/api/v1/biomarkers/").strip("/")
        if request.method == "GET":
            return httpx.Response(200, json=self.units if rest == "units" else self.biomarkers)
        body = json.loads(request.content) if request.content else {}
        if not rest:
            return self._create(body)
        if rest == "units":
            return self._unit(body)
        bid, _, action = rest.partition("/")
        row = self._row(bid)
        if row is None:
            return httpx.Response(404, json={"detail": "Biomarker not found"})
        what = action or request.method.lower()
        failed = self._write_fails(what, bid)
        if failed is not None:
            return failed
        if row.get("tenant_id") is None and self.role != "SYSTEM_ADMIN":
            return httpx.Response(403, json={"detail": "only SYSTEM_ADMIN"})
        if what == "remap":
            return self._remap(bid, body["source_name"])
        if what == "reference-ranges":
            made = {"id": f"range-{bid}-{len(row.get('reference_ranges') or [])}", **body}
            made = {k: made.get(k) for k in ("id", "low", "high", "text", "unit_id", "sex")}
            row.setdefault("reference_ranges", []).append(made)
            return httpx.Response(201, json=made | {"biomarker_id": bid})
        if what == "delete":
            self.biomarkers.remove(row)
            for o in self.observations:
                if o.get("biomarker_id") == bid:
                    o["biomarker_id"] = None
            return httpx.Response(200, json={"status": "success"})
        refused = self._classify(row, body)
        if refused is not None:
            return refused
        row.update(body)
        return httpx.Response(200, json=row)

    def _create(self, body: dict) -> httpx.Response:
        failed = self._write_fails("create")
        if failed is not None:
            return failed
        slug = re.sub(r"[^a-z0-9]+", "-", body["name"].lower()).strip("-")
        row = {
            # A UUID, as Health Assistant's: a name in an id would be in every URL.
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"biomarker/{slug}")),
            "slug": slug,
            "tenant_id": "tenant-1",
            "scope": "tenant",
            "class_concept_id": None,
        }
        refused = self._classify(row, body)
        if refused is not None:
            return refused
        row.update(body)
        self.biomarkers.append(row)
        return httpx.Response(201, json=row)

    def _unit(self, body: dict) -> httpx.Response:
        """As 0.17.1: an exact symbol taken is a 400, a quantity type that is not one
        of its enum's (its own default, "other", included) a 500."""
        failed = self._write_fails("units")
        if failed is not None:
            return failed
        if any(u["symbol"] == body["symbol"] for u in self.units):
            return httpx.Response(400, json={"detail": "Unit symbol already exists"})
        if body.get("quantity_type", "other") not in QUANTITY_TYPES:
            return httpx.Response(500, json={"detail": "internal error"})
        made = {"id": f"unit-{len(self.units)}", **body}
        self.units.append(made)
        return httpx.Response(200, json=made)

    def _remap(self, bid: str, pattern: str) -> httpx.Response:
        """Unlinked readings whose name matches ``pattern`` as SQL ILIKE does."""
        parts = re.split(r"(\\.|%|_)", pattern)
        regex = "".join(
            ".*" if p == "%" else "." if p == "_" else re.escape(p[1:] if p[:1] == "\\" else p)
            for p in parts
        )
        moved = 0
        for o in self.observations:
            text = str((o.get("code") or {}).get("text") or "")
            if not o.get("biomarker_id") and re.fullmatch(regex, text, re.IGNORECASE | re.DOTALL):
                o["biomarker_id"] = bid
                moved += 1
        return httpx.Response(200, json={"status": "success", "observations_remapped": moved})


def _put(table: list[dict], row: dict) -> None:
    """A PUT by id: the row replaces the one with its id, or is added."""
    table[:] = [r for r in table if r["id"] != row["id"]]
    table.append(row)
