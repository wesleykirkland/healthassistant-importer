"""What Health Assistant already has on the chart, so the confirmation screen can say
when a record is already there and importing it would add a second copy.

Two cases, shown differently:

- **Already imported** (ours): this app put the record there before. Every record is
  written under a stable id (``phr_sync.transform.stable_id`` of the document's source
  key, the record type and the record's own id; ``ha_importer.ids``), and Health
  Assistant keeps that id on the row it made: the row's ``id`` for what the bundle
  import stores, ``event_metadata.phr_sync_key`` on a clinical event, ``external_id``
  on a vaccination, ``[phr-<id>]`` in a document's file name. Importing again updates
  that row in place, so it is not a duplicate and stays ticked.
- **Possible duplicate**: the same fact is there from somewhere else (another source's
  sync, Health Assistant's own reading of a document, typed by hand). Importing it
  would add a second row, so it starts unticked, and the person can tick it back.

The duplicate rules are kept conservative: each asks for the same coded concept (or
the same words when either side has no code) *and* what makes two such records the
same fact (the day and the value of a reading, the day and the doctor or facility of
a visit). A record they miss is imported as it is today; one they flag by mistake is
one tick away from going in.

Each reading is also looked up in Health Assistant's biomarker catalog the way its
import links one (:func:`biomarker_for`): a reading shows in Health Assistant only
through its biomarker, so the screen says which one it goes to, that Health Assistant
will add a new one, or that it would keep the reading with none (shown nowhere).
Where Health Assistant would add one named as the lab printed the test and in no
category, and LOINC's table knows the reading's code, the importer prepares the
catalog first (:class:`Prepare`, run by ha_importer.importer): it creates the
biomarker with a proper name and category, or adds the printed name to a household
biomarker of the same test, so the reading links there.

Health Assistant is read once per batch of uploads (:meth:`Existing.load`). A list that
cannot be read is a warning, never a failure: its records are then shown with no note
either way.
"""

from __future__ import annotations

import copy
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from phr_sync import documents, extras, visits
from phr_sync.clients import HealthAssistant, SyncError
from phr_sync.transform import IMPORTABLE_TYPES, stable_id, to_ha_entries

from ha_importer import biomarkers as rules
from ha_importer import fhir, ranges, telemetry
from ha_importer.codes import LOINC, RXNORM

PAGE = 200
OURS = "already imported: will be updated"
# The bundle import is run against a placeholder chart to fit each record (weights in
# kg, a medication named through a reference, a condition's text) the way it is sent.
_PLACEHOLDER_PATIENT = "00000000-0000-4000-8000-000000000000"

# What each list is called in a warning, and which records it decides.
_LISTS = {
    "observations": "readings",
    "medications": "medications",
    "events": "clinical events",
    "examinations": "visits",
    "allergies": "allergies",
    "vaccinations": "vaccinations",
    "documents": "documents",
    "biomarkers": "biomarker catalog",
}
telemetry.redact.allow("list", _LISTS)
_UNCHECKED = {
    "": "those are shown without an 'already imported' or 'possible duplicate' note",
    "biomarkers": "readings are shown without the biomarker each would go to",
}
_LIST_OF = {
    "Observation": "observations",
    "MedicationRequest": "medications",
    "MedicationStatement": "medications",
    "Condition": "events",
    "Encounter": "examinations",
    "Organization": "examinations",
    "Practitioner": "examinations",
    "AllergyIntolerance": "allergies",
    "Immunization": "vaccinations",
    **dict.fromkeys(extras.EVENT_TYPES, "events"),
}
# Event types whose title is "<label>: <the record's concept>", matched on that
# concept; the others' titles (a note, an appointment, a plan) are not a fact to
# compare, and only our own earlier import of them is recognised.
_CONCEPT_EVENTS = ("Condition", "Procedure", "ServiceRequest", "MedicationAdministration")
# Of those, the ones that happen on a day (a condition is not): when both sides are
# dated, the day must match too, so a repeated order is not taken for the first one.
_DATED_EVENTS = ("Procedure", "ServiceRequest", "MedicationAdministration")
_LABELS = frozenset(extras.EVENT_TYPES.values())
# A drug's first word says too little after these: "vitamin d3" / "vitamin b12".
_GENERIC_HEADS = frozenset({"vitamin", "insulin"})
# Words a name can start with that are not the drug ("(as hydrochloride)", "100 mg").
_NOT_A_DRUG = frozenset(
    {"as", "and", "with", "of", "the", "for", "oral", "generic", "brand"}
    | {"mg", "mcg", "g", "ml", "l", "unit", "units", "iu", "meq", "tablet", "capsule"}
)
# Letters after a doctor's name that say what they are, not who.
_CREDENTIALS = frozenset(
    {"md", "do", "np", "pa", "pac", "rn", "aprn", "fnp", "dnp", "phd", "dds", "dmd", "od", "dpm"}
)


@dataclass(frozen=True)
class Match:
    """One record Health Assistant already has: ours (updated in place) or a possible
    duplicate, with what it is in Health Assistant."""

    ours: bool
    what: str = ""
    # Health Assistant's id of the document it already has (a file on the chart), so the
    # screen can link to it; "" for every other record.
    document_id: str = ""

    @property
    def text(self) -> str:
        if self.ours:
            return OURS
        return f"possible duplicate: already in Health Assistant ({self.what})"


# ---- reading Health Assistant -------------------------------------------------------


def _items(data: Any) -> list[dict[str, Any]]:
    page = data if isinstance(data, list) else (data or {}).get("items") or []
    return [row for row in page if isinstance(row, dict)]


def _get(ha: HealthAssistant, what: str, path: str, params: dict[str, Any]) -> Any:
    r = ha.http.get(path, params=params)
    if r.status_code >= 400:
        raise SyncError(f"Health Assistant {what}: HTTP {r.status_code} from {path}")
    return r.json()


def _document_ids(ha: HealthAssistant) -> dict[str, str]:
    """Stable id (from the ``[phr-<id>]`` in the filename) -> Health Assistant's document id."""
    out: dict[str, str] = {}
    seen = 0
    while True:
        page = _items(_get(ha, "documents", "/api/v1/documents", {"limit": 200, "offset": seen}))
        seen += len(page)
        for d in page:
            name = d.get("filename")
            found = documents.TAG.search(name) if isinstance(name, str) else None
            if found:
                out.setdefault(found.group("id"), str(d.get("id") or ""))
        if len(page) < 200:
            return out


def _observations(ha: HealthAssistant, patient_id: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while True:
        page = _items(
            _get(
                ha,
                "observations",
                "/api/v1/observations",
                {"patient_id": patient_id, "limit": PAGE, "offset": len(out)},
            )
        )
        out.extend(page)
        if len(page) < PAGE:
            return out


def _allergies(ha: HealthAssistant, patient_id: str) -> list[dict[str, Any]]:
    path = f"/api/v1/allergies/patient/{patient_id}"
    return _items(_get(ha, "allergies", path, {}))


@dataclass
class Existing:
    """Health Assistant's records on one chart, as its list endpoints return them."""

    observations: list[dict[str, Any]] = field(default_factory=list)
    medications: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    examinations: list[dict[str, Any]] = field(default_factory=list)
    allergies: list[dict[str, Any]] = field(default_factory=list)
    vaccinations: list[dict[str, Any]] = field(default_factory=list)
    # The stable ids in the names of the documents this account can see.
    documents: set[str] = field(default_factory=set)
    # ... and Health Assistant's own id for each, to link to the document.
    document_ids: dict[str, str] = field(default_factory=dict)
    # The biomarker catalog the account sees (system and its tenant's own).
    biomarkers: list[dict[str, Any]] = field(default_factory=list)
    # LOINC's table (ha_importer.loinc.Table), to prepare a reading's new biomarker.
    table: Any = None
    # The lists that could not be read: what they decide is unknown.
    unknown: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    # Where the documents' bare dates are days: the import sends them as the start of
    # that day there (fhir.localize_dates), and they are compared as sent.
    zone: ZoneInfo = field(default_factory=lambda: ZoneInfo("UTC"))
    _seen: dict[str, set[str]] = field(default_factory=dict, init=False, repr=False)

    @classmethod
    def load(
        cls,
        ha: HealthAssistant,
        patient_id: str,
        zone: ZoneInfo | None = None,
        table: Any = None,
    ) -> Existing:
        """Everything on the chart; a list that fails is a warning and stays unknown."""
        found = cls(zone=zone or ZoneInfo("UTC"), table=table)
        readers: dict[str, Callable[[], Any]] = {
            "observations": lambda: _observations(ha, patient_id),
            "medications": lambda: ha.medications(patient_id),
            "events": lambda: _items(ha.events(patient_id)),
            "examinations": lambda: ha.examinations(patient_id),
            "allergies": lambda: _allergies(ha, patient_id),
            "vaccinations": lambda: _items(ha.vaccinations(patient_id)),
            "documents": lambda: found._read_documents(ha),
            "biomarkers": lambda: _items(_get(ha, "biomarkers", "/api/v1/biomarkers/", {})),
        }
        with telemetry.span("load existing records") as current:
            for name, read in readers.items():
                found._load(name, read)
            current.set_attribute("ha_importer.lists_failed", len(found.unknown))
            current.set_attributes(
                telemetry.counts("existing", {n: len(getattr(found, n)) for n in readers})
            )
        return found

    def _read_documents(self, ha: HealthAssistant) -> set[str]:
        self.document_ids = _document_ids(ha)
        return set(self.document_ids)

    def _load(self, name: str, read: Callable[[], Any]) -> None:
        """One list, under its own span; a failure is a warning and leaves it unknown."""
        with telemetry.span("existing list", **{"ha_importer.list": name}) as current:
            try:
                setattr(self, name, read())
            except (SyncError, httpx.HTTPError, ValueError, AttributeError) as exc:
                # ValueError: not JSON; AttributeError: JSON of another shape.
                telemetry.fail(current, exc)
                self.unknown.add(name)
                self.warnings.append(
                    f"Could not check Health Assistant's {_LISTS[name]} for records already "
                    f"there ({type(exc).__name__}: {exc}); {_UNCHECKED.get(name, _UNCHECKED[''])}."
                )
            current.set_attribute("ha_importer.records", len(getattr(self, name)))

    def biomarker(self, r: dict[str, Any]) -> Biomarker | None:
        """The biomarker Health Assistant would link a reading to; None when its
        catalog could not be read."""
        if "biomarkers" in self.unknown:
            return None
        return biomarker_for(r, self.biomarkers, self.table)

    def matches(self, resources: list[dict[str, Any]], source_key: str) -> dict[str, Match]:
        """``Type/id`` -> what Health Assistant already has for each of ``resources``
        (one document's records); records it has nothing for are left out."""
        resources = fhir.localize_dates(copy.deepcopy(resources), self.zone)
        fitted = _fitted(resources, source_key)
        visit_of = {v.exam_id: v for v in visits.plan(resources, source_key=source_key)}
        out: dict[str, Match] = {}
        for r in resources:
            rtype, rid = r.get("resourceType"), r.get("id")
            if not isinstance(rtype, str) or not isinstance(rid, str):
                continue
            key = f"{rtype}/{rid}"
            body = fitted.get(key, r)
            match = self._match(r, body, source_key, visit_of)
            if match is not None:
                out[key] = match
        return out

    # ---- one record ------------------------------------------------------------------

    def _match(
        self,
        r: dict[str, Any],
        body: dict[str, Any],
        source_key: str,
        visit_of: dict[str, visits.Visit],
    ) -> Match | None:
        rtype, rid = r["resourceType"], r["id"]
        files = [d.key for d in documents.to_documents([r], source_key=source_key)]
        if files:  # a DocumentReference or a report that carries a file
            match = self._ours_if("documents", lambda: all(k in self.documents for k in files))
            if match is not None and len(files) == 1:
                return Match(True, document_id=self.document_ids.get(files[0], ""))
            return match
        encounter = _note_encounter(r) if extras.note_text(r) is not None else None
        if rtype == "DocumentReference" and encounter:  # a visit note: it rides on the visit
            exam = stable_id(source_key, "Encounter", encounter)
            return self._ours_if("examinations", lambda: exam in self._ids("examinations"))
        which = _LIST_OF.get(rtype)
        if which is None or which in self.unknown:
            return None
        sid = stable_id(source_key, rtype, rid)
        if sid in self._ids(which):
            return Match(True)
        return self._duplicate(rtype, r, body, visit_of.get(sid))

    def _ours_if(self, which: str, ours: Callable[[], bool]) -> Match | None:
        """Ours when ``ours()`` says so; nothing when the list could not be read."""
        if which in self.unknown or not ours():
            return None
        return Match(True)

    def _ids(self, which: str) -> set[str]:
        """The stable ids our earlier imports left in one list."""
        if which not in self._seen:
            self._seen[which] = _stable_ids(which, getattr(self, which)) - {"", "None"}
        return self._seen[which]

    def _duplicate(
        self,
        rtype: str,
        r: dict[str, Any],
        body: dict[str, Any],
        visit: visits.Visit | None,
    ) -> Match | None:
        found: str | None = None
        if rtype == "Observation":
            found = _same_reading(r, body, self.observations)
        elif rtype in ("MedicationRequest", "MedicationStatement"):
            found = _same_drug(body, self.medications)
        elif rtype == "AllergyIntolerance":
            found = _same_allergy(body, self.allergies)
        elif rtype in _CONCEPT_EVENTS:
            found = _same_event(rtype, body, self.events)
        elif rtype == "FamilyMemberHistory":
            found = _same_family_history(r, self.events)
        elif rtype == "Encounter":
            found = _same_visit(body, visit, self.examinations)
        elif rtype == "Immunization":
            found = _same_vaccination(r, self.vaccinations)
        return None if found is None else Match(False, found)


def _stable_ids(which: str, rows: list[dict[str, Any]]) -> set[str]:
    """Where each list keeps the id a record was written under."""
    if which == "events":
        # A Condition from the bundle import keeps its id; phr_sync's own events carry
        # the key in their metadata.
        return {str(e.get("id")) for e in rows} | {
            str((e.get("event_metadata") or {}).get("phr_sync_key")) for e in rows
        }
    if which == "examinations":
        # The visit, and the facility and doctors the import linked to it.
        ids = set()
        for exam in rows:
            ids.add(str(exam.get("id")))
            ids.add(str((exam.get("organization") or {}).get("id")))
            ids.update(str((d or {}).get("id")) for d in exam.get("doctors") or [])
        return ids
    if which == "vaccinations":
        return {str(v.get("external_id")) for v in rows}
    return {str(row.get("id")) for row in rows}


def _fitted(resources: list[dict[str, Any]], source_key: str) -> dict[str, dict[str, Any]]:
    """``Type/id`` -> the record as the bundle import would send it."""
    importable = [r for r in resources if r.get("resourceType") in IMPORTABLE_TYPES]
    if not importable:
        return {}
    entries, _ = to_ha_entries(importable, source_key=source_key, patient_id=_PLACEHOLDER_PATIENT)
    by_sid = {
        stable_id(source_key, r["resourceType"], r["id"]): f"{r['resourceType']}/{r['id']}"
        for r in importable
        if isinstance(r.get("id"), str)
    }
    return {by_sid[e["resource"]["id"]]: e["resource"] for e in entries}


def _note_encounter(r: dict[str, Any]) -> str | None:
    for ref in (r.get("context") or {}).get("encounter") or []:
        value = str((ref or {}).get("reference") or "")
        if value.startswith("Encounter/"):
            return value.split("/", 1)[1]
    return None


# ---- comparing -----------------------------------------------------------------------


def norm(text: Any) -> str:
    """Words only, case folded: "Vitamin-D  deficiency," -> "vitamin d deficiency"."""
    return " ".join(re.sub(r"[^0-9a-z]+", " ", str(text or "").casefold()).split())


def _code(value: Any) -> str:
    """A code compared as text: "e03.9" and "E039" are the same ICD-10 code."""
    return re.sub(r"[\s.]", "", str(value or "")).upper()


def _texts(concept: Any) -> list[str]:
    """A CodeableConcept's words: its text, then each coding's display."""
    if not isinstance(concept, dict):
        return []
    out = [concept.get("text")]
    out += [c.get("display") for c in concept.get("coding") or [] if isinstance(c, dict)]
    return [t.strip() for t in out if isinstance(t, str) and t.strip()]


def _text(concept: Any) -> str:
    return next(iter(_texts(concept)), "")


def _codes(concept: Any, systems: Iterable[str] | None = None) -> set[str]:
    """A CodeableConcept's codes (of ``systems`` only, when given; a coding with no
    system counts as any)."""
    if not isinstance(concept, dict):
        return set()
    wanted = set(systems) if systems is not None else None
    return {
        _code(c["code"])
        for c in concept.get("coding") or []
        if isinstance(c, dict)
        and c.get("code")
        and (wanted is None or not c.get("system") or c.get("system") in wanted)
    }


def _same_concept(
    codes: set[str], texts: Iterable[str], their_codes: set[str], their: Iterable[str]
) -> bool:
    """Same code when both sides have one, else the same words."""
    if codes and their_codes:
        return bool(codes & their_codes)
    mine = {norm(t) for t in texts} - {""}
    return bool(mine & ({norm(t) for t in their} - {""}))


def _days(value: Any) -> set[str]:
    """The day a date or time falls on: as written, and in UTC (Health Assistant
    stores times in UTC, so a late-evening reading can land on the next day)."""
    if not isinstance(value, str) or not re.match(r"\d{4}-\d{2}-\d{2}", value):
        return set()
    days = {value[:10]}
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return days
    if when.tzinfo is not None:
        days.add(when.astimezone(UTC).date().isoformat())
    return days


def _day(value: Any) -> str:
    return value[:10] if isinstance(value, str) else ""


def _close(a: float, b: float) -> bool:
    """The same number, written differently (3.3 / 3.30 / 3.2999999)."""
    return math.isclose(a, b, rel_tol=1e-4, abs_tol=1e-9)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


# ---- readings ------------------------------------------------------------------------


@dataclass
class _Value:
    """What a reading says, in every form it may be stored in."""

    numbers: list[float] = field(default_factory=list)
    components: dict[str, float] = field(default_factory=dict)
    codes: set[str] = field(default_factory=set)
    texts: set[str] = field(default_factory=set)

    def same(self, other: _Value) -> bool:
        if self.components or other.components:
            return self.components.keys() == other.components.keys() and all(
                _close(v, other.components[k]) for k, v in self.components.items()
            )
        if self.numbers and other.numbers:
            return any(_close(a, b) for a in self.numbers for b in other.numbers)
        if self.codes and other.codes:
            return bool(self.codes & other.codes)
        return bool(self.texts and self.texts & other.texts)


def _components(raw: Any) -> dict[str, float]:
    out = {}
    for c in raw or []:
        if not isinstance(c, dict):
            continue
        code = next(iter(sorted(_codes(c.get("code"), [LOINC]))), "") or norm(_text(c.get("code")))
        value = _number((c.get("valueQuantity") or {}).get("value"))
        if code and value is not None:
            out[code] = value
    return out


def _fhir_value(*records: dict[str, Any]) -> _Value:
    """A FHIR Observation's value; several forms of it (as read, as sent) all count."""
    value = _Value()
    for o in records:
        number = _number((o.get("valueQuantity") or {}).get("value"))
        if number is not None:
            value.numbers.append(number)
        value.components.update(_components(o.get("component")))
        value.codes |= _codes(o.get("valueCodeableConcept"))
        value.texts |= {norm(t) for t in _texts(o.get("valueCodeableConcept"))}
        if isinstance(o.get("valueString"), str):
            value.texts.add(norm(o["valueString"]))
    value.texts.discard("")
    return value


def _ha_value(o: dict[str, Any]) -> _Value:
    """A Health Assistant reading's value: as it converted it, and as it was sent
    (``raw_value``: a glucose sent in mg/dL is kept in mmol/L)."""
    numbers = [
        _number(v)
        for v in (
            (o.get("value_quantity") or {}).get("value"),
            o.get("raw_value"),
            o.get("normalized_value"),
        )
    ]
    concept = o.get("value_codeable_concept")
    texts = {norm(t) for t in _texts(concept)}
    if isinstance(o.get("value_string"), str):
        texts.add(norm(o["value_string"]))
    texts.discard("")
    return _Value(
        numbers=[n for n in numbers if n is not None],
        components=_components(o.get("component")),
        codes=_codes(concept),
        texts=texts,
    )


def _effective(o: dict[str, Any]) -> Any:
    period = o.get("effectivePeriod") or {}
    return (
        o.get("effectiveDateTime")
        or o.get("effectiveInstant")
        or period.get("start")
        or period.get("end")
        or o.get("issued")
    )


def _shown(value: _Value, o: dict[str, Any]) -> str:
    """A Health Assistant reading's value as it shows it: "3.3 mEq/L", "120/80"."""
    if value.components:
        return "/".join(f"{v:g}" for v in value.components.values())
    if value.numbers:
        unit = (o.get("value_quantity") or {}).get("unit") or ""
        return f"{value.numbers[0]:g} {unit}".strip()
    return _text(o.get("value_codeable_concept")) or str(o.get("value_string") or "")


def _same_reading(
    r: dict[str, Any], body: dict[str, Any], observations: list[dict[str, Any]]
) -> str | None:
    """Same test (LOINC code, else its name), same day, same value."""
    codes = _codes(body.get("code"), [LOINC])
    texts = _texts(body.get("code"))
    days = _days(_effective(r))
    value = _fhir_value(r, body)
    if not days:
        return None
    for o in observations:
        if not _same_concept(codes, texts, _codes(o.get("code"), [LOINC]), _texts(o.get("code"))):
            continue
        theirs = _ha_value(o)
        if days & _days(o.get("effective_datetime")) and value.same(theirs):
            what = _text(o.get("code")) or "reading"
            shown = _shown(theirs, o)
            return f"{what} {shown}, {_day(o.get('effective_datetime'))}"
    return None


# ---- medications, allergies --------------------------------------------------------


def drug_names(text: str) -> set[str]:
    """The ingredient a drug's name starts with, and any named in brackets:
    "Vitamin D3 (cholecalciferol) 1000 unit" -> {"vitamin d3", "cholecalciferol"};
    "traZODone 100 MG Oral Tablet" -> {"trazodone"}."""
    out = set()
    inside = re.findall(r"\(([^)]*)\)", text)
    for part in [re.sub(r"\([^)]*\)", " ", text), *inside]:
        words = re.findall(r"[a-z][a-z0-9-]*", part.casefold())
        while words and words[0] in _NOT_A_DRUG:
            words.pop(0)
        if not words:
            continue
        name = words[0]
        if name in _GENERIC_HEADS and len(words) > 1:
            name = f"{name} {words[1]}"
        out.add(name)
    return out


def _drug(concept: Any) -> tuple[set[str], set[str]]:
    """(RxNorm codes, ingredient names) of a medication's concept."""
    names: set[str] = set()
    for text in _texts(concept):
        names |= drug_names(text)
    return _codes(concept, [RXNORM]), names


def _shown_drug(m: dict[str, Any]) -> str:
    """A Health Assistant medication as the screen names it: "Trazodone 100 mg, active"."""
    extra = [str(m["status"]).lower()] if m.get("status") else []
    if m.get("start_date"):
        extra.append(f"since {_day(m['start_date'])}")
    return (_text(m.get("code")) or "medication") + "".join(f", {e}" for e in extra)


def _same_drug(body: dict[str, Any], medications: list[dict[str, Any]]) -> str | None:
    """The same ingredient (or RxNorm code), whatever the strength or form."""
    codes, names = _drug(body.get("medicationCodeableConcept"))
    for m in medications:
        their_codes, their_names = _drug(m.get("code"))
        same = codes & their_codes if codes and their_codes else names & their_names
        if same:
            return _shown_drug(m)
    return None


def _same_allergy(body: dict[str, Any], allergies: list[dict[str, Any]]) -> str | None:
    """The same substance: its code, else its name."""
    concept = body.get("code")
    for a in allergies:
        if _same_concept(
            _codes(concept), _texts(concept), _codes(a.get("code")), _texts(a.get("code"))
        ):
            return f"allergy: {_text(a.get('code')) or 'unnamed'}"
    return None


# ---- clinical events -----------------------------------------------------------------


def _event_title(title: Any) -> tuple[str | None, str]:
    """(label, the rest) of an event title: "Procedure: Appendectomy" -> ("Procedure",
    "Appendectomy"); a title with no label of phr_sync's has none."""
    title = str(title or "")
    label, sep, rest = title.partition(": ")
    if sep and label in _LABELS:
        return label, rest
    return None, title


def _event_codes(e: dict[str, Any]) -> set[str]:
    meta = e.get("event_metadata") if isinstance(e.get("event_metadata"), dict) else {}
    codes = {_code(c.split("|", 1)[-1]) for c in meta.get("codes") or [] if isinstance(c, str)}
    if e.get("code"):
        codes.add(_code(e["code"]))
    return codes


def _main_concept(r: dict[str, Any]) -> Any:
    """The concept an event is titled from (as phr_sync.extras titles it)."""
    for key in ("code", "medicationCodeableConcept", "type", "category"):
        value = r.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if _texts(value):
            return value
    return None


def _when(r: dict[str, Any]) -> Any:
    for key in ("performedDateTime", "occurrenceDateTime", "effectiveDateTime", "authoredOn"):
        if isinstance(r.get(key), str):
            return r[key]
    for key in ("performedPeriod", "occurrencePeriod", "effectivePeriod"):
        period = r.get(key)
        if isinstance(period, dict) and (period.get("start") or period.get("end")):
            return period.get("start") or period.get("end")
    return None


def _shown_event(e: dict[str, Any]) -> str:
    day = _day(e.get("onset_date"))
    return str(e.get("title") or "event") + (f", {day}" if day else "")


def _same_event(rtype: str, body: dict[str, Any], events: list[dict[str, Any]]) -> str | None:
    """A condition, procedure, order or medication given: the same code when both
    have one, else the same title; on the same day too for what happens on a day."""
    concept = _main_concept(body)
    codes, texts = _codes(concept), _texts(concept)
    label = extras.EVENT_TYPES.get(rtype)
    days = _days(_when(body)) if rtype in _DATED_EVENTS else set()
    for e in events:
        their_label, title = _event_title(e.get("title"))
        if their_label not in (None, label):
            continue
        if not _same_concept(codes, texts, _event_codes(e), [title]):
            continue
        their_days = _days(e.get("onset_date"))
        if days and their_days and not days & their_days:
            continue
        return _shown_event(e)
    return None


def _same_family_history(r: dict[str, Any], events: list[dict[str, Any]]) -> str | None:
    """The same relative with a condition in common (or neither naming any)."""
    who = norm(_text(r.get("relationship")))
    conditions = {norm(_text(c.get("code"))) for c in r.get("condition") or [] if c} - {""}
    if not who:
        return None
    for e in events:
        label, rest = _event_title(e.get("title"))
        if label != extras.EVENT_TYPES["FamilyMemberHistory"]:
            continue
        relative, _, named = rest.partition(": ")
        theirs = {norm(c) for c in named.split(", ")} - {""}
        if norm(relative) == who and (conditions & theirs or not (conditions or theirs)):
            return _shown_event(e)
    return None


# ---- visits, vaccinations ------------------------------------------------------------


def _person(name: Any) -> str:
    """A doctor's name without credentials: "Alex Rivera, MD" -> "alex rivera"."""
    words = norm(name).split()
    while words and words[-1] in _CREDENTIALS:
        words.pop()
    return " ".join(words)


def _same_place_or_doctor(
    exam: dict[str, Any], doctors: set[str], places: set[str]
) -> tuple[list[str], str] | None:
    """(the visit's doctors, its facility) when either is one of ours, else None."""
    their_doctors = [str(d.get("name") or "") for d in exam.get("doctors") or [] if d]
    org = str((exam.get("organization") or {}).get("name") or "")
    if doctors & {_person(n) for n in their_doctors} or (org and norm(org) in places):
        return [n for n in their_doctors if n], org
    return None


def _same_visit(
    body: dict[str, Any], visit: visits.Visit | None, examinations: list[dict[str, Any]]
) -> str | None:
    """The same day with the same doctor or at the same facility."""
    period = body.get("period") or {}
    days = _days(period.get("start") or period.get("end"))
    if not days or visit is None:
        return None
    doctors = {_person(name) for _, name in visit.doctors} - {""}
    places = {norm(visit.facility), norm(visit.parent)} - {""}
    for exam in examinations:
        same = _same_place_or_doctor(exam, doctors, places)
        day = _day(exam.get("examination_date"))
        if day in days and same is not None:
            who, org = same
            with_who = f" with {', '.join(who)}" if who else ""
            return f"visit on {day}{with_who}" + (f" at {org}" if org else "")
    return None


def _same_vaccination(r: dict[str, Any], vaccinations: list[dict[str, Any]]) -> str | None:
    """The same vaccine (CVX code, else its name) on the same day."""
    concept = r.get("vaccineCode")
    days = _days(r.get("occurrenceDateTime"))
    if not days:
        return None
    for v in vaccinations:
        theirs = v.get("vaccine_code")
        if days & _days(v.get("administered_at")) and _same_concept(
            _codes(concept), _texts(concept), _codes(theirs), _texts(theirs)
        ):
            return f"vaccination: {_text(theirs) or 'vaccine'}, {_day(v.get('administered_at'))}"
    return None


# ---- biomarkers ----------------------------------------------------------------------
#
# Health Assistant 0.17.1 shows a reading only through the biomarker it is linked to.
# After a bundle import it links each Observation (fhir_service.map_observations_to_
# biomarkers, with the import's defaults: auto_map_biomarkers on, AI normalisation off):
#
# 1. the catalog entry whose ``code`` is the reading's first loinc.org code; else the
#    one whose name, else one of whose aliases, is the reading's ``code.text`` (case
#    folded, exact); the account's own entries before the system catalog's;
# 2. else, when the reading has a ``code.text``, the entry with that text's slug, or a
#    new one it creates on the spot: named after the text, holding numbers, in no
#    category ("vital-signs" when the name has "rate" or "pressure");
# 3. a reading with neither a known code nor a ``code.text`` gets none;
# 4. a link whose value does not fit the biomarker is dropped (a coded answer for one
#    that holds numbers, a number or words for one that holds states).
#
# A reading with no biomarker is still stored, but shows on no chart or trend, and
# the import answer says nothing about it.


@dataclass(frozen=True)
class Prepare:
    """What the importer does to Health Assistant's catalog before an import, so a
    reading links to a proper biomarker instead of one Health Assistant would name
    after the printed test, in no category: create it (``name``, ``category``), or
    add the reading's name to a household biomarker of the same test (``alias_for``,
    its id: Health Assistant links a reading by an alias)."""

    code: str  # the reading's LOINC code
    text: str  # the reading's name (code.text), an alias of the biomarker
    name: str = ""
    category: str = ""  # a category slug (ha_importer.biomarkers.CATEGORIES)
    telemetry: bool = False  # as Health Assistant would make it (wearable vitals)
    alias_for: str = ""
    # The reading's printed range, made the new biomarker's own (ha_importer.ranges).
    range: ranges.Printed | None = None


@dataclass(frozen=True)
class Biomarker:
    """Which biomarker a reading would be linked to, or why none."""

    name: str = ""
    category: str = ""
    new: bool = False  # Health Assistant would create it on import
    problem: str = ""  # why the reading would be stored with no biomarker
    id: str = ""  # its catalog id, for a link to its page; "" until it exists
    prepare: Prepare | None = None  # what the importer does first (see Prepare)

    @property
    def text(self) -> str:
        if self.problem:
            return f"no biomarker in Health Assistant: {self.problem}"
        where = f"in {self.category}" if self.category else "with no category"
        if self.prepare is not None and self.prepare.alias_for:
            return (
                f"biomarker \u201c{self.name}\u201d ({where}); the importer adds "
                f"\u201c{self.prepare.text}\u201d to its names"
            )
        if self.prepare is not None:
            made = f"new biomarker \u201c{self.name}\u201d ({where}), created by the importer"
            printed = self.prepare.range
            return made + (f", range {printed.shown()} from this report" if printed else "")
        if self.new:
            return f"new biomarker \u201c{self.name}\u201d (Health Assistant adds it, {where})"
        return f"biomarker \u201c{self.name}\u201d ({where})"


def _loinc(r: dict[str, Any]) -> str | None:
    """The first loinc.org code, as Health Assistant takes it."""
    for coding in (r.get("code") or {}).get("coding") or []:
        if isinstance(coding, dict) and "loinc.org" in str(coding.get("system") or ""):
            return coding.get("code")
    return None


def _catalog_order(b: dict[str, Any]) -> tuple[bool, str]:
    return b.get("tenant_id") is None, str(b.get("id"))


def _in_catalog(loinc: str | None, text: str, catalog: list[dict[str, Any]]) -> Any:
    """The catalog entry for a reading: by LOINC, then name, then alias, then slug."""
    folded = text.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    tiers = [
        lambda b: bool(loinc) and b.get("code") == loinc,
        lambda b: bool(text) and str(b.get("name") or "").lower() == folded,
        lambda b: bool(text) and folded in {str(a).lower() for a in b.get("aliases") or []},
        lambda b: bool(slug) and b.get("slug") == slug,
    ]
    ordered = sorted(catalog, key=_catalog_order)
    return next((b for tier in tiers for b in ordered if tier(b)), None)


def _misfit(value_type: str, r: dict[str, Any]) -> str:
    """Why a reading's value does not fit a biomarker's kind, or ""."""
    coded = r.get("valueCodeableConcept") is not None
    if value_type == "quantity":
        return "a coded answer" if coded and not r.get("valueQuantity") else ""
    if r.get("valueQuantity") is not None or r.get("valueString") is not None:
        return "not one of its states"
    return ""


def _linked(found: dict[str, Any], r: dict[str, Any]) -> Biomarker:
    """The catalog entry ``found``, unless the reading's value does not fit it."""
    name = str(found.get("name") or found.get("slug") or "")
    ident = str(found.get("id") or "")
    value_type = str(found.get("value_type") or "quantity")
    misfit = _misfit(value_type, r)
    if misfit:
        holds = "numbers" if value_type == "quantity" else "states"
        return Biomarker(
            name,
            problem=f"\u201c{name}\u201d holds {holds}, and this reading is {misfit}",
            id=ident,
        )
    category = found.get("class_concept_name") or found.get("class_concept_slug") or ""
    return Biomarker(name, str(category), id=ident)


def biomarker_for(r: dict[str, Any], catalog: list[dict[str, Any]], table: Any = None) -> Biomarker:
    """What Health Assistant would link Observation ``r`` to (see above), and what the
    importer prepares first when ``table`` (LOINC's) knows its code."""
    loinc = _loinc(r)
    text = (r.get("code") or {}).get("text") or ""
    found = _in_catalog(loinc, text, catalog)
    if found is not None:
        return _linked(found, r)
    if not text:
        what = f"LOINC {loinc}" if loinc else "this test"
        return Biomarker(problem=f"none for {what}, and no name to create one from")
    misfit = _misfit("quantity", r)
    if misfit:
        return Biomarker(
            text, problem=f"a new one would hold numbers, and this reading is {misfit}"
        )
    term = table.get(loinc) if table is not None and loinc else None
    if term is not None:
        return _prepared(term, r, catalog, table)
    vital = "rate" in text.lower() or "pressure" in text.lower()
    return Biomarker(text, "Vital Signs" if vital else "", new=True)


# Codes Health Assistant creates as telemetry biomarkers (fhir_service, 0.17.1).
TELEMETRY_CODES = frozenset({"8867-4", "55423-8", "59408-5"})


def _prepared(term: Any, r: dict[str, Any], catalog: list[dict[str, Any]], table: Any) -> Biomarker:
    """The biomarker the importer readies for a reading Health Assistant has none
    for: a household one of the same test gets the reading's name as an alias, else
    a new one is created, named and filed by LOINC's table."""
    text = str(r["code"]["text"])
    key = rules.same_test_key(term, "quantity")
    for b in sorted(catalog, key=_catalog_order):
        code = str(b.get("code") or "")
        theirs = table.get(code) if b.get("tenant_id") is not None and code else None
        value_type = str(b.get("value_type") or "quantity")
        if theirs is not None and rules.same_test_key(theirs, value_type) == key:
            linked = _linked(b, {})
            prepare = Prepare(term.code, text, alias_for=str(b.get("id") or ""))
            return Biomarker(linked.name, linked.category, id=linked.id, prepare=prepare)
    found = rules.category(term)
    slug = found[0] if found else ""
    name = _distinct_name(term, catalog)
    printed = ranges.of_resource(r)
    prepare = Prepare(term.code, text, name, slug, term.code in TELEMETRY_CODES, range=printed)
    return Biomarker(name, rules.CATEGORIES.get(slug, ""), new=True, prepare=prepare)


def _distinct_name(term: Any, catalog: list[dict[str, Any]]) -> str:
    """The test's proper name, qualified when the catalog has a biomarker of that name
    (a system one for the same test by another code, say)."""
    taken = {rules.fold(b.get("name") or "") for b in catalog}
    name = rules.good_name(term)
    if rules.fold(name) not in taken:
        return name
    qualified = f"{name} ({rules.qualifier(term) or f'LOINC {term.code}'})"
    return qualified if rules.fold(qualified) not in taken else f"{name} (LOINC {term.code})"
