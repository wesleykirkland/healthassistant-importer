"""athenaPractice (formerly Centricity EMR) chart printouts.

Patient portals in front of athenaPractice (ezAccess and others) hand out each
chart document as a PDF that starts with the same four lines on every page:

    Alex Rivera MD ( Main Office )
    Office Visit: Hypothyroidism ( 01/15/2025 )
    Patient: Jane Q Sample [123456]
    DOB: 01/02/1990

The second line says what the document is. A ``Lab Report`` holds results lines
from the lab system (ha_importer.labs; often a picture of text, read by OCR); any
other kind is a chart note whose sections (history, vitals, assessment, active
medications, ...) are read into records, with the whole note kept as text on the
visit.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ha_importer import fhir, labs
from ha_importer.codes import (
    BLOOD_PRESSURE,
    DIASTOLIC,
    ICD10CM,
    LOINC,
    MM_HG,
    RELATIONS,
    SMOKING,
    SMOKING_STATUS,
    SNOMED,
    SYSTOLIC,
    VITALS,
)
from ha_importer.config import Settings, Source
from ha_importer.document import Document, has_text
from ha_importer.ids import record_id, source_key
from ha_importer.model import Extraction, Issue, Item, PatientOnDocument, Skipped
from ha_importer.readers.base import Reader

# The provider and location keep the spaces around them (the caller strips them): a
# pattern that left them out would backtrack over every run of spaces.
HEADER = re.compile(r"^(?P<provider>[^()]+)\((?P<location>[^()]+)\)\s*$")
TITLE = re.compile(
    r"^\s*(?P<kind>[A-Za-z][A-Za-z /&-]{1,40}?):\s*(?P<title>.*?)\s*"
    r"\(\s*(?P<date>\d{1,2}/\d{1,2}/\d{4})\s*\)\s*$"
)
PATIENT = re.compile(r"^\s*Patient:(?P<name>.+)\[(?P<chart>[A-Za-z0-9-]++)\]\s*$")
DOB = re.compile(r"^\s*DOB:\s*(?P<dob>\d{1,2}/\d{1,2}/\d{4})\s*$")
PAGE = re.compile(r"^\s*Page \d+ of \d+\s*$", re.I)


@dataclass(frozen=True)
class Header:
    provider: str
    location: str
    kind: str
    title: str
    date: str  # YYYY-MM-DD
    patient: str
    chart: str
    dob: str  # YYYY-MM-DD
    lines: tuple[str, ...]  # the header as printed, to strip from every page


def header(text: str) -> Header | None:
    lines = [line for line in text.split("\n") if line.strip()][:12]
    for i in range(len(lines) - 3):
        head, title = HEADER.match(lines[i]), TITLE.match(lines[i + 1])
        patient, dob = PATIENT.match(lines[i + 2]), DOB.match(lines[i + 3])
        if head and title and patient and dob:
            return Header(
                provider=head["provider"].strip(),
                location=head["location"].strip(),
                kind=title["kind"].strip(),
                title=title["title"].strip(" ."),
                date=fhir.us_date(title["date"]),
                patient=patient["name"].strip(),
                chart=patient["chart"],
                dob=fhir.us_date(dob["dob"]),
                lines=tuple(line.strip() for line in lines[i : i + 4]),
            )
    return None


def body(text: str, head: Header) -> list[str]:
    """The document's lines without the header every page repeats and page numbers."""
    out = []
    for line in text.split("\n"):
        stripped = line.strip()
        if stripped in head.lines or PAGE.match(line):
            continue
        out.append(line)
    return out


def tidy(lines: list[str]) -> str:
    """Lines as note text: runs of blank lines folded into one."""
    text = "\n".join(lines).strip("\n")
    return re.sub(r"\n\s*\n(\s*\n)+", "\n\n", text)


class AthenaPractice(Reader):
    name = "athenaPractice chart document"

    def matches(self, doc: Document) -> bool:
        text, _ = doc.readable()
        return header(text) is not None

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction:
        text, how = doc.readable()
        head = header(text)
        if head is None:
            raise ValueError("not an athenaPractice chart document")
        if head.kind.lower().startswith("lab report"):
            return _lab(doc, head, source, settings)
        return _note(doc, text, how, head, source, settings)


# ---- shared records ------------------------------------------------------------


def _patient(head: Header) -> PatientOnDocument:
    return PatientOnDocument(name=head.patient, birth_date=head.dob, chart_number=head.chart)


def _file_item(doc: Document, head: Header, rid: str, encounter: dict | None) -> Item:
    kind = f"{head.kind}: {head.title}" if head.title else head.kind
    resource = fhir.document_reference(
        rid,
        kind=kind,
        when=head.date,
        content=fhir.attachment(doc.data, doc.content_type, kind),
        encounter=encounter,
        author=head.provider,
    )
    return Item(
        section="Original document",
        label=doc.filename,
        value=f"{doc.content_type}, {len(doc.data) // 1024 or 1} KB",
        resource=resource,
    )


def _org_item(source: Source, head: Header) -> Item:
    org = fhir.organization(record_id("organization"), source.name, head.location)
    return Item(section="Provider", label="Facility", value=source.name, resource=org)


def _practitioner_item(head: Header) -> Item:
    name, _ = fhir.split_credentials(head.provider)
    resource = fhir.practitioner(record_id("practitioner", name), head.provider)
    return Item(section="Provider", label="Clinician", value=head.provider, resource=resource)


# ---- lab reports ---------------------------------------------------------------


def _lab(doc: Document, head: Header, source: Source, settings: Settings) -> Extraction:
    layer = doc.text_layer()
    ocr = not has_text(layer)
    passes = doc.ocr() if ocr else [layer]
    reports = [labs.parse(p) for p in passes]
    results = labs.consensus(reports, ocr=ocr)
    collected = next((r.collected for r in reports if r.collected), None)
    when = _collected_when(collected, settings) or head.date
    notes = next((r.notes for r in reports if r.notes), [])
    performer = next((r.performer for r in reports if r.performer), "")
    chart = head.chart

    items, by_panel, skipped = _lab_results(results, chart, when, notes, ocr=ocr)
    panels = labs.panel_names(reports)
    conclusion = "; ".join([*notes, *([f"Performed at {performer}"] if performer else [])])
    for n, members in by_panel.items():
        rid = record_id(chart, "lab-panel", when, str(n))
        report = _panel_report(rid, panels.get(n, "Results"), when, members, conclusion)
        items.append(
            Item(
                section="Lab reports",
                label=panels.get(n, "Results"),
                value=f"{len(members)} results",
                resource=report,
            )
        )
    items.append(_file_item(doc, head, record_id(chart, "file", head.date, head.kind), None))
    if not results:
        skipped.append(Skipped("Results", "no results lines found in this report"))
    return Extraction(
        reader=AthenaPractice.name,
        kind="Lab report",
        title=head.title,
        date=head.date,
        source_key=source_key(source),
        patient=_patient(head),
        items=items,
        skipped=skipped,
        how_read=f"OCR, {len(passes)} passes compared" if ocr else "text layer",
    )


def _collected_when(collected: tuple[str, str] | None, settings: Settings) -> str:
    """When the samples were collected: the date and time, else the date ("" for none)."""
    if not collected:
        return ""
    date, time = collected
    # An unreadable time still leaves the day.
    return (fhir.us_datetime(date, time, settings.zone) if time else "") or fhir.us_date(date)


def _lab_results(
    results: list[labs.Result], chart: str, when: str, notes: list[str], *, ocr: bool
) -> tuple[list[Item], dict[int, list[Item]], list[Skipped]]:
    """The results' records, and each panel's members (by panel number)."""
    items: list[Item] = []
    by_panel: dict[int, list[Item]] = {}
    skipped: list[Skipped] = []
    first: dict[tuple[str, str, str], Item] = {}
    for result in results:
        # One draw printed in two panels (calcium in a CMP and with a PTH): one reading,
        # which both panels' reports point at.
        same = (result.display, f"{result.comparator}{result.value}", result.unit_raw)
        if same in first and not result.issues:
            by_panel.setdefault(result.panel, []).append(first[same])
            skipped.append(
                Skipped(
                    f"Lab results: {result.panel_name}",
                    f"{result.display} {result.value} is the same result as in "
                    f"{first[same].section.removeprefix('Lab results: ')}: imported once",
                )
            )
            continue
        rid = record_id(chart, "lab", when, str(result.panel), result.key)
        entry = labs.item(rid, result, when=when, notes=notes, ocr=ocr)
        items.append(entry)
        first.setdefault(same, entry)
        by_panel.setdefault(result.panel, []).append(entry)
    return items, by_panel, skipped


def _panel_report(rid: str, name: str, when: str, members: list[Item], conclusion: str) -> dict:
    report = {
        "resourceType": "DiagnosticReport",
        "id": rid,
        "status": "final",
        "category": fhir.category(fhir.V2_0074, "LAB", "Laboratory"),
        "code": {"text": name},
        "effectiveDateTime": when,
        "result": [fhir.ref(m.resource, m.label) for m in members],
    }
    if "T" in when:
        report["issued"] = when
    if conclusion:
        report["conclusion"] = conclusion
    return report


# ---- chart notes (visits and the rest) -----------------------------------------

# Section headings, matched against a whole line that starts at the left margin.
HEADINGS: tuple[tuple[str, str], ...] = (
    ("hpi", r"History of Present Illness:?"),
    ("pmh", r"Past Medical History:?"),
    ("psh", r"Past Surgical History:?"),
    ("family", r"Family History(?: Summary.*|:)?"),
    ("social", r"Social History(?: Summary.*|:)?"),
    ("ros", r"Review of Systems:?"),
    ("vitals", r"Vital Signs:?"),
    ("allergies", r"Allergies:.*"),
    ("exam", r"Physical Exam(?:ination)?:?"),
    (
        "assessment",
        r"(?:Impression & Recommendations|Impression and Recommendations|Assessment & Plan|"
        r"Assessment and Plan|Assessment/Plan|Assessment|Impression|Plan):?",
    ),
    ("active_meds", r"(?:Active )?Medication List:?"),
    ("med_changes", r"Medications:"),
    ("signature", r"Electronically signed by .*"),
)
_HEADINGS = [(name, re.compile(pattern, re.I)) for name, pattern in HEADINGS]

PROBLEM = re.compile(
    r"^\s*Problem\s*#\s*\d+\s*:\s*(?P<text>.+?)\s*"
    r"(?:\(\s*ICD-?10\s*[-: ]\s*(?P<code>[A-Z]\d{2}(?:\.\w{1,4})?)\s*\))?\s*$",
    re.I,
)
MINUTES = re.compile(r"^\s*(?P<min>\d{1,3})\s*min(?:utes)?\s+in\s+encounter", re.I)
# The parenthesis that ends a drug's name, as in "Vitamin D3 (cholecalciferol) 1000 unit":
# one with directions after it (see _medication for which one).
MEDICATION = re.compile(r"\([^()]+\)(?=\s+\S)")
SIGNED = re.compile(
    r"Electronically signed by (?P<who>.+?) on (?P<date>\d{1,2}/\d{1,2}/\d{4})"
    r"(?: at (?P<time>\d{1,2}:\d{2}\s*[AP]M))?",
    re.I,
)
# Possessive quantifiers (*+, ++, ?+) never give back what they took, so there is no
# backtracking between the parts; the label and rest keep spaces the caller strips.
VITAL = re.compile(r"^\s*(?P<label>[A-Za-z][A-Za-z0-9 .()/-]*+)\s*:\s+(?P<rest>\S.*)$")
VALUE = re.compile(r"^(?P<value>\d++(?:\.\d++)?+)\s*+(?P<unit>.*)$")
PRESSURE = re.compile(r"^(?P<sys>\d{2,3})\s*/\s*(?P<dia>\d{2,3})(?:\s*\((?P<site>[^)]+)\))?")
VITAL_LABELS = {
    "height": "height",
    "weight": "weight",
    "bmi": "bmi",
    "pulse rate": "pulse",
    "pulse": "pulse",
    "heart rate": "pulse",
    "resp rate": "respiration",
    "respiratory rate": "respiration",
    "respirations": "respiration",
    "temperature": "temperature",
    "temp": "temperature",
    "o2 sat": "spo2",
    "spo2": "spo2",
    "pulse ox": "spo2",
}
NO_ALLERGIES = re.compile(r"no known (?:drug )?allerg|nkda|nka\b", re.I)
REVIEWED = re.compile(r"were reviewed|reviewed and updated|entered by", re.I)


def sections(lines: list[str]) -> dict[str, list[str]]:
    """The note's lines by section; lines before the first heading are "preamble"."""
    out: dict[str, list[str]] = {"preamble": []}
    current = "preamble"
    for line in lines:
        at_margin = line[:1] not in (" ", "\t") and line.strip()
        matched = next((n for n, p in _HEADINGS if at_margin and p.fullmatch(line.strip())), None)
        if matched:
            current = matched
            out.setdefault(current, [])
            if matched in ("allergies", "signature"):
                out[current].append(line.strip())
            continue
        out.setdefault(current, []).append(line)
    return out


def _entries(lines: list[str]) -> list[str]:
    return [
        line.strip()
        for line in lines
        if line.strip() and not REVIEWED.search(line) and not line.strip().endswith(":")
    ]


def _relatives(lines: list[str]) -> list[tuple[str, list[str]]]:
    """Family history as (relative, their conditions): a relative at the margin, then
    their conditions indented under them."""
    relation, conditions = "", []
    groups: list[tuple[str, list[str]]] = []
    for line in lines:
        if not line.strip():
            continue
        if line[:1] not in (" ", "\t"):
            if relation:
                groups.append((relation, conditions))
            relation, conditions = line.strip(), []
        else:
            conditions.append(line.strip())
    if relation:
        groups.append((relation, conditions))
    return groups


def _medication(line: str) -> tuple[str, str]:
    """A medication line as (drug, directions); a line with no directions is all drug."""
    text = line.lstrip()
    # The name runs to the first parenthesis after its first character that has
    # directions after it. Failing that, an indented line may start with one: the
    # indent then stands for the name's first character.
    m = MEDICATION.search(text, 1) or (MEDICATION.match(text) if text != line else None)
    if m is None:
        return line.strip(), ""
    return text[: m.end()].strip(), text[m.end() :].strip()


class _Note:
    """Builds the records of one chart note."""

    def __init__(self, head: Header, source: Source, settings: Settings) -> None:
        self.head = head
        self.chart = head.chart
        self.settings = settings
        self.items: list[Item] = []
        self.skipped: list[Skipped] = []
        self.encounter: dict | None = None
        self.source = source

    def add(self, section: str, label: str, value: str, resource: dict, **kw) -> Item:
        entry = Item(section=section, label=label, value=value, resource=resource, **kw)
        self.items.append(entry)
        return entry

    def visit(self, org: Item, doctor: Item, parts: dict[str, list[str]]) -> None:
        head = self.head
        enc: dict = {
            "resourceType": "Encounter",
            "id": record_id(self.chart, "encounter", head.date, head.kind, head.title),
            "status": "finished",
            "class": {"system": fhir.ACT_CODE, "code": "AMB", "display": "ambulatory"},
            "type": [{"text": head.kind}],
            "period": {"start": head.date},
            "serviceProvider": fhir.ref(org.resource, self.source.name),
            "participant": [{"individual": fhir.ref(doctor.resource, head.provider)}],
        }
        if head.title:
            enc["reasonCode"] = [{"text": head.title}]
        minutes = next(
            (int(m["min"]) for line in parts.get("assessment", []) if (m := MINUTES.match(line))),
            None,
        )
        if minutes:
            enc["length"] = {"value": minutes, "unit": "min", "system": fhir.UCUM, "code": "min"}
        self.encounter = enc
        detail = f"{head.date} · {head.provider} · {self.source.name}"
        self.add("Visit", f"{head.kind}: {head.title}" if head.title else head.kind, detail, enc)

    def encounter_ref(self) -> dict | None:
        return fhir.ref(self.encounter) if self.encounter else None

    def diagnoses(self, lines: list[str]) -> None:
        for line in lines:
            m = PROBLEM.match(line)
            if not m:
                continue
            text, code = m["text"].strip(), m["code"]
            cond = {
                "resourceType": "Condition",
                "id": record_id(self.chart, "diagnosis", self.head.date, code or text),
                "clinicalStatus": fhir.concept(
                    "Active", fhir.CONDITION_CLINICAL, "active", "Active"
                ),
                "category": fhir.category(
                    fhir.CONDITION_CATEGORY, "encounter-diagnosis", "Encounter Diagnosis"
                ),
                "code": fhir.concept(text, ICD10CM, code, text) if code else {"text": text},
                "onsetDateTime": self.head.date,
            }
            if self.encounter:
                cond["encounter"] = self.encounter_ref()
            self.add(
                "Assessment",
                "Diagnosis",
                f"{text} ({code})" if code else text,
                cond,
                source=line.strip(),
            )

    def history(self, lines: list[str], *, surgical: bool) -> None:
        for entry in _entries(lines):
            if surgical:
                res = {
                    "resourceType": "Procedure",
                    "id": record_id(self.chart, "surgical-history", entry),
                    "status": "completed",
                    "code": {"text": entry},
                }
                self.add(
                    "Past surgical history",
                    "Past surgery",
                    entry,
                    res,
                    issues=[Issue("info", "no date on the document: the event has none")],
                )
                continue
            res = {
                "resourceType": "Condition",
                "id": record_id(self.chart, "medical-history", entry),
                "category": fhir.category(
                    fhir.CONDITION_CATEGORY, "problem-list-item", "Problem List Item"
                ),
                "code": {"text": entry},
            }
            self.add(
                "Past medical history",
                "Condition",
                entry,
                res,
                issues=[Issue("info", "no onset date on the document")],
            )

    def family(self, lines: list[str]) -> None:
        for relation, conds in _relatives(lines):
            code = RELATIONS.get(relation.lower())
            rel = (
                fhir.concept(relation, fhir.ROLE_CODE, code[0], code[1])
                if code
                else {"text": relation}
            )
            res = {
                "resourceType": "FamilyMemberHistory",
                "id": record_id(self.chart, "family", relation),
                "status": "completed",
                "relationship": rel,
                "date": self.head.date,
            }
            if conds:
                res["condition"] = [{"code": {"text": c}} for c in conds]
            self.add("Family history", relation, ", ".join(conds) or "(none listed)", res)

    def social(self, lines: list[str]) -> None:
        rest = []
        for line in _entries(lines):
            found = next((s for s in SMOKING if s[0] in line.lower()), None)
            if found is None:
                rest.append(line)
                continue
            res = {
                "resourceType": "Observation",
                "id": record_id(self.chart, "smoking", self.head.date),
                "status": "final",
                "category": fhir.category(
                    fhir.OBSERVATION_CATEGORY, "social-history", "Social History"
                ),
                "code": fhir.concept(SMOKING_STATUS[1], LOINC, *SMOKING_STATUS),
                "effectiveDateTime": self.head.date,
                "valueCodeableConcept": fhir.concept(found[2], SNOMED, found[1], found[2]),
            }
            if self.encounter:
                res["encounter"] = self.encounter_ref()
            self.add("Social history", "Smoking status", found[2], res, source=line)
        if rest:
            self.skipped.append(
                Skipped("Social history", "kept in the visit note", "; ".join(rest))
            )

    def vitals(self, lines: list[str]) -> None:
        for line in lines:
            m = VITAL.match(line)
            if not m:
                continue
            label, rest = m["label"].strip(), m["rest"].rstrip()
            if label.lower().startswith(("bp", "blood pressure")):
                self.pressure(label, rest, line)
                continue
            key = VITAL_LABELS.get(label.lower())
            value = VALUE.match(rest)
            if key is None or value is None:
                continue
            vital = VITALS[key]
            spelled = re.sub(r"\s+", "", value["unit"]).lower()
            unit = vital.units.get(spelled)
            issues = (
                []
                if unit
                else [Issue("warning", f"unit {value['unit']!r} not recognised: kept as printed")]
            )
            res = self.vital(
                key,
                fhir.concept(vital.display, LOINC, vital.loinc, vital.display),
                valueQuantity=fhir.quantity(fhir.number(value["value"]), unit, value["unit"]),
            )
            shown = f"{value['value']} {unit.display if unit else value['unit']}"
            self.add("Vital signs", vital.display, shown, res, issues=issues, source=line.strip())

    def vital(self, key: str, code: dict, **values) -> dict:
        res = {
            "resourceType": "Observation",
            "id": record_id(self.chart, "vital", self.head.date, key),
            "status": "final",
            "category": fhir.category(fhir.OBSERVATION_CATEGORY, "vital-signs", "Vital Signs"),
            "code": code,
            "effectiveDateTime": self.head.date,
            **values,
        }
        if self.encounter:
            res["encounter"] = self.encounter_ref()
        return res

    def pressure(self, label: str, rest: str, line: str) -> None:
        m = PRESSURE.match(rest)
        if not m:
            return
        code = fhir.concept(BLOOD_PRESSURE[1], LOINC, *BLOOD_PRESSURE)
        res = self.vital(
            f"bp-{label.lower()}",
            code,
            component=[
                {
                    "code": fhir.concept(SYSTOLIC[1], LOINC, *SYSTOLIC),
                    "valueQuantity": fhir.quantity(int(m["sys"]), MM_HG),
                },
                {
                    "code": fhir.concept(DIASTOLIC[1], LOINC, *DIASTOLIC),
                    "valueQuantity": fhir.quantity(int(m["dia"]), MM_HG),
                },
            ],
        )
        if m["site"]:
            res["bodySite"] = {"text": m["site"]}
        shown = f"{m['sys']}/{m['dia']} mmHg" + (f" ({label}, {m['site']})" if m["site"] else "")
        self.add("Vital signs", "Blood pressure", shown, res, source=line.strip())

    def allergies(self, lines: list[str]) -> None:
        # _entries drops a bare "Allergies:" (it ends in ':'), so none comes out empty.
        entries = [re.sub(r"^Allergies:\s*", "", e, flags=re.I) for e in _entries(lines)]
        if entries and all(NO_ALLERGIES.search(e) for e in entries):
            self.skipped.append(
                Skipped("Allergies", "no known allergies: nothing to record", "; ".join(entries))
            )
            return
        for entry in entries:
            if NO_ALLERGIES.search(entry):
                continue
            res = {
                "resourceType": "AllergyIntolerance",
                "id": record_id(self.chart, "allergy", entry),
                "code": {"text": entry},
                "recordedDate": self.head.date,
            }
            self.add(
                "Allergies",
                "Allergy",
                entry,
                res,
                issues=[Issue("warning", "allergy lines vary by practice: check the name")],
            )

    def medications(self, lines: list[str]) -> None:
        for line in lines:
            if not line.strip():
                continue
            drug, sig = _medication(line)
            res = {
                "resourceType": "MedicationStatement",
                "id": record_id(self.chart, "medication", drug),
                "status": "active",
                "medicationCodeableConcept": {"text": drug},
                "dateAsserted": self.head.date,
            }
            if sig:
                res["dosage"] = [{"text": sig}]
            if self.encounter:
                res["context"] = self.encounter_ref()
            self.add("Active medications", drug, sig or "(no directions)", res)


def _note(
    doc: Document, text: str, how: str, head: Header, source: Source, settings: Settings
) -> Extraction:
    lines = body(text, head)
    parts = sections(lines)
    note = _Note(head, source, settings)
    org, doctor = _org_item(source, head), _practitioner_item(head)
    note.items += [org, doctor]
    if "visit" in head.kind.lower() or "encounter" in head.kind.lower():
        note.visit(org, doctor, parts)
    note.diagnoses(parts.get("assessment", []))
    note.history(parts.get("pmh", []), surgical=False)
    note.history(parts.get("psh", []), surgical=True)
    note.family(parts.get("family", []))
    note.social(parts.get("social", []))
    note.vitals(parts.get("vitals", []))
    note.allergies(parts.get("allergies", []))
    note.medications(parts.get("active_meds", []))

    signed = next((m for line in parts.get("signature", []) if (m := SIGNED.search(line))), None)
    when = (
        fhir.us_datetime(signed["date"], signed["time"] or "", settings.zone) if signed else ""
    ) or head.date
    kind = f"{head.kind}: {head.title}" if head.title else head.kind
    text_note = fhir.note(
        record_id(head.chart, "note", head.date, head.kind, head.title),
        kind=f"{kind} (note)",
        when=when,
        text=tidy(lines),
        encounter=note.encounter,
        author=head.provider,
    )
    where = "on the visit's notes" if note.encounter else "as a note"
    note.add("Note", "Full text", f"{len(tidy(lines))} characters, kept {where}", text_note)
    note.items.append(
        _file_item(
            doc,
            head,
            record_id(head.chart, "file", head.date, head.kind, head.title),
            note.encounter,
        )
    )
    for section, label in (
        ("hpi", "History of present illness"),
        ("ros", "Review of systems"),
        ("exam", "Physical exam"),
    ):
        if any(line.strip() for line in parts.get(section, [])):
            note.skipped.append(Skipped(label, "kept in the full text of the note"))
    if any(line.strip() for line in parts.get("assessment", [])):
        note.skipped.append(
            Skipped("Assessment and plan", "diagnoses are records; the plan is in the note")
        )
    if any(line.strip() for line in parts.get("med_changes", [])):
        note.skipped.append(
            Skipped(
                "Medication changes",
                "the same medications as the active list; the change log stays in the note",
            )
        )
    return Extraction(
        reader=AthenaPractice.name,
        kind=head.kind,
        title=head.title,
        date=head.date,
        source_key=source_key(source),
        patient=_patient(head),
        items=note.items,
        skipped=note.skipped,
        how_read=how,
    )
