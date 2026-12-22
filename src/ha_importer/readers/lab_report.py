"""Lab reports of any layout, and the athenahealth patient portal's test results.

:class:`LabReport` reads a lab report no other reader knows the layout of: a lab's own
report (Quest, LabCorp, a hospital lab), a portal's print, a scan or a photo of one.
Its results are read as results lines or cards (ha_importer.labs) from the text layer,
else by OCR, read several times and compared. What the report says about itself (the
patient, the collection date, ...) is read from its labelled fields
(ha_importer.labinfo). A document is taken for a lab report when at least one result
is plainly one (:func:`ha_importer.labs.confident`): a known test with a plausible
value and its range or unit. Anything else is left to the next reader.

:class:`AthenaPortal` reads the print of a test result from athenahealth's patient
portal: the test's name, "Ordered by ...", the date, then a card per result.

The results are dated by the collection date, else the date the report was resulted,
else the first date it prints, saying so. A report that gives no date at all, or
whose date OCR could not read for certain, is held back: a reading filed on the
wrong day would sit in the wrong place on every trend.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date

from ha_importer import fhir, labinfo, labs
from ha_importer.config import Settings, Source
from ha_importer.document import Document, has_text
from ha_importer.ids import record_id, source_key
from ha_importer.model import Extraction, Issue, Item, PatientOnDocument, Skipped
from ha_importer.readers.base import Reader

# ---- the records of a report's results (every lab reader) ---------------------------


def panel_report(rid: str, name: str, when: str, members: list[Item], conclusion: str) -> dict:
    """The lab report (DiagnosticReport) of one panel."""
    report = {
        "resourceType": "DiagnosticReport",
        "id": rid,
        "status": "final",
        "category": fhir.category(fhir.V2_0074, "LAB", "Laboratory"),
        "code": {"text": name},
        **({"effectiveDateTime": when} if when else {}),
        "result": [fhir.ref(m.resource, m.label) for m in members],
    }
    if "T" in when:
        report["issued"] = when
    if conclusion:
        report["conclusion"] = conclusion
    return report


@dataclass
class Records:
    """How a reader names and dates the records of its results."""

    when: str
    result_id: Callable[[labs.Result], str]
    panel_id: Callable[[int, str, list[Item]], str]
    panels: dict[int, str]
    notes: list[str] = field(default_factory=list)
    conclusion: str = ""
    # Why every result is held back ("" for none): an error on each, which correcting
    # the value does not clear.
    held: str = ""
    # Something to say about the whole report (how it was dated), on its lab reports.
    note: Issue | None = None


def records(
    results: list[labs.Result], how: Records, *, ocr: bool
) -> tuple[list[Item], list[Skipped]]:
    """A record per result, then a lab report per panel, and what was not made into one."""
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
        entry = labs.item(
            how.result_id(result),
            result,
            when=how.when,
            notes=how.notes,
            ocr=ocr,
            correctable=not how.held,
        )
        items.append(entry)
        first.setdefault(same, entry)
        by_panel.setdefault(result.panel, []).append(entry)
    for n, members in by_panel.items():
        name = how.panels.get(n, "Results")
        rid = how.panel_id(n, name, members)
        report = panel_report(rid, name, how.when, members, how.conclusion)
        entry = Item(section="Lab reports", label=name, value=_count(len(members)), resource=report)
        entry.issues += [how.note] if how.note else []
        items.append(entry)
    if how.held:
        for entry in items:
            entry.issues.append(Issue("error", how.held))
    if not results:
        skipped.append(Skipped("Results", "no results lines found in this report"))
    return items, skipped


def _count(n: int) -> str:
    return f"{n} result" if n == 1 else f"{n} results"


def conclusion(reports: list[labs.Report]) -> tuple[list[str], str]:
    """The report's notes, and its conclusion: the notes and the lab that did the tests."""
    notes = next((r.notes for r in reports if r.notes), [])
    performer = next((r.performer for r in reports if r.performer), "")
    return notes, "; ".join([*notes, *([f"Performed at {performer}"] if performer else [])])


# ---- any lab report ----------------------------------------------------------------

# Panel names that say nothing of what the panel is (a report with no panel headings),
# and the name such a panel is shown under.
LAB_RESULTS = "Lab results"
GENERIC_PANELS = ("Results", LAB_RESULTS)
RESULTED = "no collection date on the document: dated the day it was resulted"
FIRST_DATE = "no collection or result date on the document: dated by the first date it prints"
NO_DATE = (
    "the document gives no date for its results: not imported (a reading needs the day "
    "it was taken); the file is kept"
)


@dataclass
class Heading:
    """What a report says about itself, as a reader reads it."""

    details: labinfo.Details
    title: str = ""
    date: str = ""  # YYYY-MM-DD: the report's own date, when its layout gives one
    disagree: list[str] = field(default_factory=list)  # fields OCR passes disagree on


class LabReport(Reader):
    name = "lab report (any layout)"
    # Lines a layout prints that are not the report's, lower case (ha_importer.labs.parse).
    noise: tuple[str, ...] = ()

    def matches(self, doc: Document) -> bool:
        if not (doc.is_pdf or doc.is_image):
            return False
        text, _ = doc.readable()
        results = labs.consensus([labs.parse(text, self.noise)], ocr=False)
        return any(labs.confident(r) for r in results)

    def heading(self, passes: list[str], *, ocr: bool) -> Heading:
        found, disagree = labinfo.agreed([labinfo.details(p) for p in passes], ocr=ocr)
        return Heading(found, disagree=disagree)

    def read(self, doc: Document, source: Source, settings: Settings) -> Extraction:
        layer = doc.text_layer()
        ocr = not has_text(layer)
        passes = doc.ocr() if ocr else [layer]
        reports = [labs.parse(p, self.noise) for p in passes]
        results = labs.consensus(reports, ocr=ocr)
        head = self.heading(passes, ocr=ocr)
        found = head.details
        when, note, held = _when(head, settings)
        chart = found.chart
        panels = {
            n: (head.title or LAB_RESULTS) if name in GENERIC_PANELS else name
            for n, name in labs.panel_names(reports).items()
        }
        for result in results:
            result.panel_name = panels[result.panel]
        keys = sorted(r.key for r in results)
        notes, said = conclusion(reports)
        how = Records(
            when=when,
            # The panel too: one test in two panels can be two readings (a glucose
            # fasting and at two hours), which must not share a record.
            result_id=lambda r: record_id(chart, "lab", when, r.panel_name, r.key),
            panel_id=lambda n, name, members: record_id(
                chart, "lab-panel", when, name, *(keys if name == LAB_RESULTS else ())
            ),
            panels=panels,
            notes=notes,
            conclusion=said,
            held=held,
            note=note,
        )
        items, skipped = records(results, how, ocr=ocr)
        day = head.date or when[:10]
        title = head.title or ", ".join(n for n in panels.values() if n != LAB_RESULTS)
        items.append(_file(doc, chart, day, title or "Lab report", keys))
        if found.orderer:
            skipped.append(Skipped("Ordered by", "kept on the document", found.orderer))
        return Extraction(
            reader=self.name,
            kind="Lab report",
            title=title,
            date=day,
            source_key=source_key(source),
            patient=PatientOnDocument(found.patient, found.birth_date, chart),
            items=items,
            skipped=skipped,
            how_read=f"OCR, {len(passes)} passes compared" if ocr else "text layer",
        )


def _when(head: Heading, settings: Settings) -> tuple[str, Issue | None, str]:
    """When the results were taken, what to say about how that was worked out, and why
    the results are held back ("" when they are not)."""
    found = head.details
    resulted = None if head.date else Issue("info", RESULTED)
    candidates = (
        ("collected", labinfo.collected_at(found, settings.zone), None),
        ("reported", head.date or found.reported, resulted),
        ("first_date", found.first_date, Issue("warning", FIRST_DATE)),
    )
    for name, value, note in candidates:
        if name in head.disagree:
            return "", None, "OCR passes disagree on the report's date: not imported"
        if value:
            return value, note, ""
    return "", None, NO_DATE


def _file(doc: Document, chart: str, day: str, kind: str, keys: list[str]) -> Item:
    """The document itself, named by what it holds (never by its bytes: a reprint
    updates the same record)."""
    rid = record_id(chart, "file", day, kind, *keys)
    resource = fhir.document_reference(
        rid,
        kind=kind,
        when=day or date.today().isoformat(),
        content=fhir.attachment(doc.data, doc.content_type, kind),
    )
    return Item(
        section="Original document",
        label=doc.filename,
        value=f"{doc.content_type}, {len(doc.data) // 1024 or 1} KB",
        resource=resource,
    )


# ---- athenahealth patient portal -----------------------------------------------------

ORDERED_BY = re.compile(r"Ordered by\s++(?P<who>\S.*+)")
EXPECTED = re.compile(r"^\s*+Expected range:", re.M)
# The portal's buttons and links, as printed and as OCR reads them.
PORTAL_NOISE = ("ask ai", "ask al", "view results over time")
# How far from the top the test's name and "Ordered by" are looked for.
HEAD_LINES = 15


def portal_heading(text: str) -> tuple[str, str, str] | None:
    """The test's name, who ordered it and the date, from the top of a portal print."""
    lines = [c for line in text.split("\n") if (c := labs.first_column(line, PORTAL_NOISE))]
    for i, line in enumerate(lines[:HEAD_LINES]):
        ordered = ORDERED_BY.fullmatch(line)
        if ordered and 0 < i < len(lines) - 1 and (day := labinfo.find_date(lines[i + 1])):
            return lines[i - 1], ordered["who"], day
    return None


class AthenaPortal(LabReport):
    name = "athenahealth patient portal test result"
    noise = PORTAL_NOISE

    def matches(self, doc: Document) -> bool:
        if not (doc.is_pdf or doc.is_image):
            return False
        text, _ = doc.readable()
        return (
            bool(EXPECTED.search(text))
            and portal_heading(text) is not None
            and (super().matches(doc))
        )

    def heading(self, passes: list[str], *, ocr: bool) -> Heading:
        head = super().heading(passes, ocr=ocr)
        found = [h for p in passes if (h := portal_heading(p))]
        titles = Counter(h[0] for h in found).most_common(1)
        orderers = Counter(h[1] for h in found).most_common(1)
        days = Counter(h[2] for h in found).most_common(1)
        head.title = titles[0][0] if titles else ""
        head.details = replace(head.details, orderer=orderers[0][0] if orderers else "")
        # With OCR, the date two passes read the same way; no such date holds it back.
        day, n = days[0] if days else ("", 0)
        if n >= 2 or not ocr or len(passes) < 2:
            head.date = day
        else:
            head.disagree.append("reported")
        return head
