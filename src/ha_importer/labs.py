"""Lab results, as a report prints them, and how much to trust each one.

Two layouts are read, in any mix:

- a results line, ``NAME  [flag] value unit  low-high``, the layout most lab systems
  print (Orchard Harvest, LabCorp and Quest reports, practice flowsheets). The columns
  after the value vary: a flag of its own (``215 H``, ``5.9 High``), the unit before
  or after the range (``%  4.8-5.6``, ``65-99 mg/dL``), a lab's code at the end;
- a card, one result to a block, as patient portals print them (athenahealth,
  MyChart): the name on a line of its own, then its flag in words (``Normal``), its
  range (``Expected range: 3.8-11.0``) and its value (``6.4 K/uL``), each on a line,
  and perhaps a comment from the lab under it.

:func:`parse` reads one text of a report into results; :func:`consensus` puts
several readings of the same report side by side.

Text from a PDF's text layer is exact, and one reading is enough. Text from OCR is
not: across three passes at different resolutions this layout was misread as
``5.90`` for ``5.0``, ``7z.0`` for ``72.0`` and ``6.4`` for ``8.4``, each time in
only one pass. So with OCR a value, flag or range is taken only when at least two
passes read it the same way. Anything else is an error on the confirmation screen,
where the person reads the number off the document and types it in (:func:`correct`).
A result whose flag contradicts its value and range (``[L]`` on a value inside the
range) is also held back: with OCR that almost always means a misread digit.
"""

from __future__ import annotations

import difflib
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ha_importer import fhir, telemetry, ucum
from ha_importer.codes import LOINC, UNITS, Test, Unit, find_test, find_unit, norm_name, norm_unit
from ha_importer.model import Issue, Item

# Possessive quantifiers (``*+``, ``++``) mark the parts that never need to give a
# character back for the rest to match: without them a line that is not a result can
# take the matcher a time that grows with the square of its length.
PANEL = re.compile(r"^\s*+Tests?:\s*+\(\d++\)(?P<rest>.+)$", re.I)
# A results line is a name, a gap of two or more spaces, then [flag] value unit, then
# the range after another gap. A name can have a gap of its own ("Calcium  Corrected"),
# so each gap is tried in turn (:func:`_row`) until what follows it reads as a result.
ROW_NAME = re.compile(r"[A-Za-z][A-Za-z0-9 .,'/%()+\-]*")
ROW_GAP = re.compile(r"\s{2,}")
ROW_FLAG = re.compile(r"(?P<flag>[\[{(|]{1,2}\s*+[LHAN]{1,2}\s*+[\]})|]{1,2}|\*[LH]{1,2})\s*+")
ROW_GLUED_FLAG = re.compile(r"(?P<flag>HH|LL|H|L)(?=\s|$)")
ROW_VALUE = re.compile(r"(?P<cmp>[<>]=?)?\s?(?P<value>-?\d++(?:[.,]++\d++)*+)")
# The unit is not possessive as a whole: "5  mg/dL 1-2" has no unit, and a range of
# "mg/dL 1-2".
ROW_END = re.compile(r"(?:\s++(?P<unit>[A-Za-z%/]\S*+))?(?:\s{2,}+(?P<range>\S.*+))?\s*+$")
# The high end is not possessive as a whole: "1-1.5x" reads as 1-1, as it always has.
RANGE = re.compile(r"^(?P<low>-?\d++(?:\.\d++)?+)\s*+-\s*+(?P<high>-?\d++(?:\.\d++)?)\b")
BELOW = re.compile(r"^<\s*+=?\s*+(?P<high>\d++(?:\.\d++)?)\b")
ABOVE = re.compile(r"^>\s*+=?\s*+(?P<low>\d++(?:\.\d++)?)\b")
COLLECTED = re.compile(
    r"(?:Document Creation Date|Date Collected|Collection Date|Collected(?: on)?)\s*:?\s*"
    r"(?P<date>\d{1,2}/\d{1,2}/\d{4})(?:\s+(?P<time>\d{1,2}:\d{2}(?:\s*[AP]M)?))?",
    re.I,
)
# The note and the lab's name are taken to the end of the line, and trimmed after.
PATIENT_NOTE = re.compile(r"^\s*+Patient Note:\s*+(?P<note>\S.*)$", re.I)
PERFORMED = re.compile(r"Performed at\s++(?P<lab>[A-Za-z0-9][A-Za-z0-9 .&'-]*+)\s*+(?:\(\w\))?$")
# A flag in a column after the value: a code, bracketed or starred as labs mark it
# ("H", "[L]", "*H", "HH*"), or a word.
FLAG_CODE = re.compile(r"[\[{(|*]{0,2}+(?P<code>HH|LL|H|L|A)[\]})|*]{0,2}+")
FLAG_WORDS = {
    "high": "H",
    "low": "L",
    "abnormal": "A",
    "critical high": "HH",
    "critical low": "LL",
}

# "> OR = 40", as Quest prints ">=40".
OR_EQUAL = re.compile(r"^(?P<cmp>[<>])\s*+or\s*+=", re.I)
DATE_LIKE = re.compile(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}")

# The card layout (see the module's docstring). A line's columns are split at gaps of
# three spaces or more, and only the first is read: a portal's sidebar ("Message your
# provider ...") or a button printed beside a card is not part of it.
CARD_COLUMN = re.compile(r"\s{3,}")
CARD_RANGE = re.compile(
    r"^(?:expected|reference|normal|standard|ref\.?)\s*+(?:range|interval|values?)\s*+:?\s*+"
    r"(?P<range>\S.*+)$",
    re.I,
)
# The flag in words, on a line of its own.
CARD_STATUS = {
    "normal": "",
    "in range": "",
    "abnormal": "A",
    "out of range": "A",
    "high": "H",
    "above range": "H",
    "above normal": "H",
    "low": "L",
    "below range": "L",
    "below normal": "L",
    "critical": "A",
    "critical high": "HH",
    "critical low": "LL",
}
CARD_VALUE = re.compile(
    r"^(?P<cmp>[<>]=?)?\s?+(?P<value>-?\d++(?:[.,]\d++)*+)\s*+"
    r"(?P<unit>[A-Za-z%/\u00b5\u03bc]\S*+)?(?:\s++(?P<flag>\S++))?$"
)
# The range drawn as a scale under the value: its two ends, and nothing else.
CARD_SCALE = re.compile(r"^-?\d++(?:\.\d++)?+(?:\s++-?\d++(?:\.\d++)?+)++$")
CARD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9 .,'/%#()+&*\-]{0,59}")
# A comment from the lab starts with a sentence's worth of words: OCR's reading of a
# drawn scale ("a sey,") does not.
COMMENT_WORDS = 3
# How many lines before a card's first part its name is looked for in.
NAME_LINES = 4
# Lines no report's content is on: a browser's print header (it carries the page's
# address) and footer ("1 of 5   12/21/26, 8:15 PM"), page numbers.
PRINT_FOOTER = re.compile(r"\d++\s++of\s++\d++\s++\d{1,2}/\d{1,2}/\d{2,4}\b")
PAGE_NUMBER = re.compile(r"page\s++\d++\s++of\s++\d++", re.I)


def number_text(text: str) -> str:
    """A printed number with OCR's stray commas sorted out ("5,.120" -> "5.120")."""
    text = re.sub(r",+(?=\.)|(?<=\.),+", "", text)
    if "," in text and "." not in text:
        head, _, tail = text.rpartition(",")
        text = f"{head.replace(',', '')}{'' if len(tail) == 3 else '.'}{tail}"
    return text.replace(",", "")


@dataclass(frozen=True)
class Reading:
    """One results line, as one reading of the report has it."""

    panel: int
    name: str
    flag: str  # "", "L", "H", "LL", "HH", "A", "N"
    comparator: str
    value: str
    unit: str
    low: str
    high: str
    range_text: str
    line: str
    comment: str = ""  # what the lab wrote under a card's value


@dataclass
class Report:
    """One reading of a whole report."""

    panels: dict[int, str] = field(default_factory=dict)
    readings: list[Reading] = field(default_factory=list)
    collected: tuple[str, str] | None = None  # ("01/15/2025", "8:25 AM")
    notes: list[str] = field(default_factory=list)
    performer: str = ""


def _range(text: str) -> tuple[str, str]:
    text = text.strip().removeprefix("(").removesuffix(")").strip()
    text = number_text(OR_EQUAL.sub(r"\g<cmp>=", text))
    for pattern in (RANGE, BELOW, ABOVE):
        match = pattern.match(text)
        if match:
            parts = match.groupdict()
            return parts.get("low") or "", parts.get("high") or ""
    return "", ""


def _panel_name(rest: str) -> str:
    """The panel's name in what follows "Tests: (N)", without the code in brackets
    after it ("Lipid Panel (80061)")."""
    name = rest.strip()
    if not name:
        return rest[-1]  # only spaces: the last of them, as the name has always been
    head, _, code = name.rpartition("(")
    if head and code.endswith(")") and ")" not in code[:-1]:
        return head.rstrip()
    return name


def _row_end(line: str, pos: int) -> dict[str, str | None] | None:
    """The flag, value, unit and range of a results line, when they start at ``pos``.
    The flag may be printed before the value, or after it with no space ("212H")."""
    flag = ROW_FLAG.match(line, pos)
    value = ROW_VALUE.match(line, flag.end() if flag else pos)
    if not value:
        return None
    glued = None if flag else ROW_GLUED_FLAG.match(line, value.end())
    end = ROW_END.match(line, glued.end() if glued else value.end())
    if not end:
        return None
    marked = flag["flag"] if flag else (glued and glued["flag"])
    return {"flag": marked, **value.groupdict(), **end.groupdict()}


def _row(line: str) -> dict[str, str | None] | None:
    """The parts of a results line: the name, then those after the first gap that
    leaves a result."""
    start = len(line) - len(line.lstrip())
    for gap in ROW_GAP.finditer(line, start):
        if not ROW_NAME.fullmatch(line, start, gap.start()):
            return None  # a longer name would hold the same thing no name has
        row = _row_end(line, gap.end())
        if row:
            return {"name": line[start : gap.start()], **row}
    return None


def _flag_word(text: str) -> str:
    """The flag a column holds ("H", "[L]", "*H", "High"), else ""."""
    match = FLAG_CODE.fullmatch(text)
    return match["code"] if match else FLAG_WORDS.get(text.lower(), "")


def _unit_token(text: str) -> bool:
    """Whether a column holds a unit and nothing else: one a lab prints, or one with a
    slash UCUM reads. (UCUM alone would read a lab's code, "EN", as a unit.)"""
    if norm_unit(text) in UNITS:
        return True
    if not text[:1].isalpha() or any(c.isspace() for c in text):
        return False  # "02/01/2024", a previous result's date, is no unit
    return "/" in text and ucum.parse(text) is not None


def _tail(flag: str, unit: str, rest: str) -> tuple[str, str, str]:
    """The flag, unit and range text of what follows a value.

    Most labs print the unit, then the range after a gap (``mg/dL  70-99``). Others
    put the flag in a column of its own (``215 H  <200``), the unit in a column before
    the range (``%  4.8-5.6``) or after it (``65-99 mg/dL``), a previous result and its
    date before the unit, and their own code last (``EN``). Of several columns, the
    range is the first that reads as one.
    """
    if word := _flag_word(unit):  # a flag where the unit goes: never a unit
        flag, unit = flag or word, ""
    columns: list[str] = []
    for column in ROW_GAP.split(rest.strip()):
        if not flag and (word := _flag_word(column)):
            flag = word
        elif not unit and _unit_token(column):
            unit = column
        elif column:
            columns.append(column)
    # A previous result's date ("02-01-2024") is no range.
    ranged = next((c for c in columns if any(_range(c)) and not DATE_LIKE.search(c)), "")
    words = ranged.split()
    if not unit and len(words) > 1 and _unit_token(words[-1]):
        unit = words[-1]
    return flag, unit, ranged or "  ".join(columns)


def _name(printed: str) -> str:
    """A results line's name without a lab's footnote or site code ("WBC 01"), when
    only the name without it is a test."""
    bare, _, code = printed.rpartition(" ")
    # Not "is the name with the code a test?": a near spelling would say yes
    # ("Hemoglobin 01" is close to "Hemoglobin A1c").
    if code.isdigit() and len(code) <= 2 and find_test(bare):
        return bare.rstrip()
    return printed


def _reading(line: str, panel: int) -> Reading | None:
    row = _row(line)
    if row is None:
        return None
    name = row["name"].strip()
    if ":" in name:  # "ID: EXAMPLE  000123", "Patient:  Jane  Doe"
        return None
    flag = re.sub(r"[^LHAN]", "", (row["flag"] or "").upper())
    flag, unit, range_text = _tail(flag, row["unit"] or "", row["range"] or "")
    low, high = _range(range_text)
    return Reading(
        panel=panel,
        name=_name(name),
        flag=flag,
        comparator=row["cmp"] or "",
        value=number_text(row["value"]),
        unit=unit,
        low=low,
        high=high,
        range_text=range_text,
        line=line.strip(),
    )


def _detail(report: Report, line: str) -> bool:
    """Take the collection date, a patient note or the performing lab off ``line``,
    if it is one of those."""
    if report.collected is None and (when := COLLECTED.search(line)):
        report.collected = (when["date"], when["time"] or "")
        return True
    if note := PATIENT_NOTE.match(line):
        report.notes.append(note["note"].rstrip())
        return True
    if performed := PERFORMED.search(line):
        report.performer = performed["lab"].rstrip()
        return True
    return False


@dataclass
class _Card:
    """A card being read: its name, then its parts as they come."""

    name: str
    panel: int
    lines: list[str]
    flag: str | None = None  # from the flag in words; None: not printed
    range_text: str = ""
    value: re.Match[str] | None = None
    comment: list[str] = field(default_factory=list)
    closed: bool = False  # a blank line has ended the comment


class _Cards:
    """The card layout's results, read a line at a time (see the module's docstring).

    A card starts at its flag in words, or at its range or value once the card before
    has its value; its name is one of the few lines just before. A portal's sidebar
    ("Message your provider ...") can fall between a card's name and its parts, so of
    those lines the name is the latest that names a test the code table knows, else
    the latest that could be a name. A card is a result once it has its value and its
    flag in words or its range; words under the value are the lab's comment, up to a
    blank line or the next card.
    """

    def __init__(self, report: Report, noise: Iterable[str]) -> None:
        self.report = report
        self.quiet = {n.lower() for n in noise}
        self.card: _Card | None = None
        self.names: list[str] = []  # lines since the last card part that could be a name

    def step(self, line: str, panel: int) -> None:
        # A scale's two ends are columns apart: the whole line says it is one, not its
        # first column (which would read as a value).
        if CARD_SCALE.match(line.strip()):
            return
        text, card = first_column(line, self.quiet), self.card
        kind = _card_kind(text) if text else ""
        if not text:
            if card and card.comment:
                card.closed = True
        elif kind:
            self._part(kind, text, panel)
        else:
            if card and card.value and not card.closed and self._comment(card, text):
                card.comment.append(text)
            if CARD_NAME.fullmatch(text):
                self.names = [*self.names[-(NAME_LINES - 1) :], text]

    def _part(self, kind: str, text: str, panel: int) -> None:
        """A card's part: on the card being read, or the start of the next."""
        card, names = self.card, self.names
        self.names = []
        if names and (card is None or card.value is not None or kind == "status"):
            name = next((n for n in reversed(names) if find_test(n)), names[-1])
            if card and name in card.comment:  # the comment ran into the next card
                del card.comment[card.comment.index(name) :]
            self.flush()
            card = self.card = _Card(name.rstrip(" ."), panel, [name])
        if card is not None:
            _take(card, kind, text)

    @staticmethod
    def _comment(card: _Card, text: str) -> bool:
        """Whether a line under a card's value goes on its comment."""
        return bool(card.comment) or len(text.split()) >= COMMENT_WORDS

    def flush(self) -> None:
        """The card being read, as a result if it is one."""
        card, self.card = self.card, None
        if card is None or card.value is None or (card.flag is None and not card.range_text):
            return
        value = card.value
        marked, unit = value["flag"] or "", value["unit"] or ""
        if not marked and _flag_word(unit):  # "6.0 H": a flag where a unit would be
            marked, unit = unit, ""
        flag = card.flag or _flag_word(marked)
        words = card.range_text.split()
        if not unit and len(words) > 1 and _unit_token(words[-1]):
            unit = words[-1]
        low, high = _range(card.range_text)
        self.report.readings.append(
            Reading(
                panel=card.panel,
                name=card.name,
                flag=flag,
                comparator=value["cmp"] or "",
                value=number_text(value["value"]),
                unit=unit,
                low=low,
                high=high,
                range_text=card.range_text,
                line="  ".join(card.lines),
                comment=" ".join(card.comment),
            )
        )


def first_column(line: str, quiet: Iterable[str] = ()) -> str:
    """The first column of a line ("" for a browser's header or footer, or a line in
    ``quiet``, lower case)."""
    line = line.strip()
    if "://" in line or PRINT_FOOTER.match(line) or PAGE_NUMBER.fullmatch(line):
        return ""
    first = CARD_COLUMN.split(line, maxsplit=1)[0]
    return "" if first.lower() in quiet else first


def _card_value(text: str) -> re.Match[str] | None:
    match = CARD_VALUE.match(text)
    if match and match["flag"] and not _flag_word(match["flag"]):
        return None  # "1 of 5": words after the number that are not a flag
    return match


def _card_kind(text: str) -> str:
    """Which part of a card a line is: "status", "range", "value", or ""."""
    if text.lower() in CARD_STATUS:
        return "status"
    if CARD_RANGE.match(text):
        return "range"
    return "value" if _card_value(text) else ""


def _take(card: _Card, kind: str, text: str) -> None:
    """Put a part on the card, unless it has it already (or has its value, after
    which only a range printed under the value is still taken)."""
    if kind == "status" and card.flag is None and card.value is None:
        card.flag = CARD_STATUS[text.lower()]
    elif kind == "range" and not card.range_text:
        card.range_text = CARD_RANGE.sub(r"\g<range>", text).strip()
    elif kind == "value" and card.value is None:
        card.value = _card_value(text)
    else:
        return
    card.lines.append(text)


def parse(text: str, noise: Iterable[str] = ()) -> Report:
    """Every result of one reading of a report, results lines and cards.

    Panels are numbered in the order they appear (1, 2, 3, ...), not by the number
    printed in "Tests: (N)": OCR misreads that digit too ("(3)" as "(8)"), and a pass
    whose panel numbers differ would put its lines in panels the others do not have.

    ``noise``: lines a reader knows are not the report's (a portal's buttons), in any
    case; they end a card's comment as a blank line does.
    """
    report = Report()
    lines = text.split("\n")
    panel = 0
    if not any(PANEL.match(line) for line in lines):
        panel = 1
        report.panels[1] = "Results"
    cards = _Cards(report, noise)
    for line in lines:
        head = PANEL.match(line)
        if head:
            cards.flush()
            panel += 1
            report.panels[panel] = _panel_name(head["rest"]).strip(" .")
        elif _detail(report, line) or not panel:
            continue
        elif reading := _reading(line, panel):
            cards.flush()
            report.readings.append(reading)
        else:
            cards.step(line, panel)
    cards.flush()
    return report


def panel_names(reports: list[Report]) -> dict[int, str]:
    """Each panel's name as most readings have it ("Hemoglobin A1c" over one pass's
    "Hemoglobin Aic"); on a tie, the earliest reading's."""
    names: dict[int, Counter[str]] = {}
    for report in reports:
        for n, name in report.panels.items():
            names.setdefault(n, Counter())[name] += 1
    return {n: counts.most_common(1)[0][0] for n, counts in sorted(names.items())}


@dataclass
class Result:
    """One results line, agreed across the readings (or not)."""

    panel: int
    panel_name: str
    key: str  # the test (or printed name) + which occurrence in the panel
    test: Test | None
    name: str
    value: str
    comparator: str
    flag: str
    unit: Unit | None
    unit_raw: str
    low: str
    high: str
    range_text: str
    line: str
    issues: list[Issue] = field(default_factory=list)
    read_as: list[str] = field(default_factory=list)  # every distinct value read
    comment: str = ""  # the lab's comment on it, as the readings agree on it

    @property
    def display(self) -> str:
        return self.test.display if self.test else self.name


def _key(reading: Reading) -> str:
    test = find_test(reading.name)
    return test.key if test else norm_name(reading.name)


Slot = tuple[int, str, int]  # (panel, test key or printed name, occurrence in the panel)


def _closest(
    reading: Reading, open_slots: list[Slot], groups: dict[Slot, list[Reading]]
) -> Slot | None:
    """The open slot of the same panel whose name ``reading``'s is a misreading of
    ("BUM" for BUN, "Coz" for CO2), if one is close enough: to the slot's test, or to
    the name as another pass printed it ("e0%" for "eo%", whose test is eosinophils)."""
    name = norm_name(reading.name)
    best, score = None, 0.5
    for slot in open_slots:
        if slot[0] != reading.panel:
            continue
        printed = {slot[1], *(norm_name(r.name) for r in groups[slot])}
        ratio = max(difflib.SequenceMatcher(None, name, p).ratio() for p in printed)
        if ratio > score:
            best, score = slot, ratio
    return best


def _aligned(reports: list[Report]) -> tuple[list[Slot], dict[Slot, list[Reading]]]:
    """Each results line's slot, in report order, and its readings (one per pass at most)."""
    groups: dict[Slot, list[Reading]] = {}
    order: list[Slot] = []
    # The reading with the most lines sets the slots; the others are fitted into them.
    ranked = sorted(range(len(reports)), key=lambda i: -len(reports[i].readings))
    for n, i in enumerate(ranked):
        seen: Counter = Counter()
        filled: set[Slot] = set()
        for reading in reports[i].readings:
            key = _key(reading)
            seen[(reading.panel, key)] += 1
            slot: Slot = (reading.panel, key, seen[(reading.panel, key)])
            if n and slot not in groups and find_test(reading.name) is None:
                open_slots = [s for s in order if s not in filled]
                slot = _closest(reading, open_slots, groups) or slot
            if slot not in groups:
                groups[slot] = []
                order.append(slot)
            if slot in filled:
                continue  # a pass reads each line once; a second match is a misreading
            filled.add(slot)
            groups[slot].append(reading)
    position = {slot: i for i, slot in enumerate(order)}
    order.sort(key=lambda s: (s[0], position[s]))
    return order, groups


def _agree(
    what: str,
    values: list[list[str]],
    passes: int,
    issues: list[Issue],
    ocr: bool,
    *,
    optional: bool = False,
) -> tuple[list[str], list[str]]:
    """The most common reading of a field (one or more parts, like a range's two
    ends). With OCR it must have been read the same way at least twice, and more
    often than any other reading, or an error says the passes disagree.

    ``optional``: a pass that read nothing for the field (a range it could not make
    out) does not vote, unless no pass read anything.
    """
    if optional and any(any(v) for v in values):
        values = [v for v in values if any(v)]
    counts = Counter("\x1f".join(v) for v in values).most_common()
    top, n = counts[0]
    runner_up = counts[1][1] if len(counts) > 1 else 0
    distinct = [d for d, _ in counts]
    if ocr and passes >= 2 and (n < 2 or n <= runner_up):
        shown = " / ".join(
            f"{d.replace(chr(31), '-').strip('-') or 'none'} (x{c})" for d, c in counts
        )
        issues.append(Issue("error", f"OCR passes disagree on the {what}: {shown}"))
    return top.split("\x1f"), distinct


def _check(result: Result, ocr: bool) -> None:
    """The checks a value read off a document must pass."""
    value = float(result.value)
    test = result.test
    if test and not test.plausible[0] <= value <= test.plausible[1]:
        result.issues.append(
            Issue(
                "error",
                f"{result.value} is outside anything a lab reports for {test.display}: "
                "a misread decimal point?",
            )
        )
    if result.comparator or not (result.low or result.high) or result.flag not in ("", "L", "H"):
        return
    low = float(result.low) if result.low else None
    high = float(result.high) if result.high else None
    expected = "L" if low is not None and value < low else ""
    expected = "H" if high is not None and value > high else expected
    if expected != result.flag:
        said = fhir.FLAGS.get(result.flag, "normal").lower()
        is_ = fhir.FLAGS.get(expected, "normal").lower()
        result.issues.append(
            Issue(
                "error" if ocr else "warning",
                f"the report marks it {said}, but {result.value} against "
                f"{result.range_text or 'its range'} is {is_}",
            )
        )


def _found(readings: int, passes: int, ocr: bool) -> list[Issue]:
    """What to say about how many OCR passes found a line."""
    if ocr and passes >= 2 and readings < 2:
        return [Issue("error", f"only {readings} of {passes} OCR passes found this line")]
    if ocr and passes == 1:
        return [Issue("warning", "read once by OCR, with nothing to compare: check it")]
    return []


def _unit(unit_raw: str, test: Test | None, issues: list[Issue], ocr: bool) -> Unit | None:
    """The unit as printed, if it is one the table knows, and what is wrong with it."""
    if not unit_raw:
        return None
    unit, exact = find_unit(unit_raw, test.units if test else ())
    if unit is None:
        issues.append(Issue("warning", f"unit {unit_raw!r} not recognised: kept as printed"))
    elif test and not test.reports_in(unit):
        issues.append(
            Issue("warning", f"{unit.display} is not a unit {test.display} is reported in")
        )
    elif not exact and not ocr:
        issues.append(Issue("info", f"unit {unit_raw!r} read as {unit.display}"))
    return unit


def _result(slot: Slot, readings: list[Reading], panel_name: str, passes: int, ocr: bool) -> Result:
    """One results line, agreed across its readings."""
    issues = _found(len(readings), passes, ocr)
    (value_cmp,), read_as = _agree(
        "value", [[f"{r.comparator}{r.value}"] for r in readings], passes, issues, ocr
    )
    (flag,), _ = _agree("flag", [[r.flag] for r in readings], passes, issues, ocr)
    (low, high), _ = _agree(
        "range", [[r.low, r.high] for r in readings], passes, issues, ocr, optional=True
    )
    units = [r.unit for r in readings if r.unit]
    unit_raw = Counter(units).most_common(1)[0][0] if units else ""
    rep = next((r for r in readings if f"{r.comparator}{r.value}" == value_cmp), readings[0])
    ranged = next((r for r in readings if (r.low, r.high) == (low, high)), rep)
    printed = Counter(r.name for r in readings).most_common(1)[0][0]
    test = find_test(printed)
    unit = _unit(unit_raw, test, issues, ocr)
    if test is None:
        issues.append(
            Issue(
                "info",
                "not in the code table: imported under its printed name, without a LOINC code",
            )
        )
    value = value_cmp.lstrip("<>=")
    # A comment is words, not a number to check: with OCR it is kept when two passes
    # read it the same way, else left out (the document still has it).
    comments = Counter(r.comment for r in readings if r.comment).most_common(1)
    comment = next((c for c, n in comments if n >= 2 or not ocr or passes < 2), "")
    return Result(
        panel=slot[0],
        panel_name=panel_name,
        key=f"{slot[1]}#{slot[2]}",
        test=test,
        name=printed if test is None else test.display,
        value=value,
        comparator=value_cmp[: len(value_cmp) - len(value)],
        flag=flag,
        unit=unit,
        unit_raw=unit_raw,
        low=low,
        high=high,
        range_text=ranged.range_text,
        line=rep.line,
        issues=issues,
        read_as=read_as,
        comment=comment,
    )


def confident(result: Result) -> bool:
    """Whether a result is plainly a lab result, to tell a lab report from any other
    document: a test the code table knows, a value it passes the checks with, and its
    range or a unit the test is reported in."""
    test = result.test
    if test is None or any(i.level == "error" for i in result.issues):
        return False
    return bool(result.low or result.high) or bool(result.unit and test.reports_in(result.unit))


def consensus(reports: list[Report], *, ocr: bool) -> list[Result]:
    """The results lines of a report, each checked across ``reports`` (several OCR
    passes, or the one text layer)."""
    passes = len(reports)
    attrs = {"ha_importer.ocr": ocr, "ha_importer.ocr.passes": passes}
    with telemetry.span("ocr consensus", **attrs) as current:
        names = panel_names(reports)
        order, groups = _aligned(reports)
        out = []
        for slot in order:
            result = _result(slot, groups[slot], names.get(slot[0], "Results"), passes, ocr)
            if not any(i.level == "error" for i in result.issues):
                _check(result, ocr)
            out.append(result)
        levels = Counter(i.level for r in out for i in r.issues)
        current.set_attribute("ha_importer.results", len(out))
        current.set_attributes(telemetry.counts("issues", dict(levels)))
        return out


def _range_json(result: Result) -> list[dict[str, Any]] | None:
    if not (result.low or result.high or result.range_text):
        return None
    out: dict[str, Any] = {}
    if result.low:
        out["low"] = fhir.quantity(fhir.number(result.low), result.unit, result.unit_raw)
    if result.high:
        out["high"] = fhir.quantity(fhir.number(result.high), result.unit, result.unit_raw)
    if result.range_text:
        out["text"] = result.range_text
    return [out]


def describe(value: str, comparator: str, unit: str, flag: str, range_text: str) -> str:
    parts = [f"{comparator}{value} {unit}".strip()]
    if flag in fhir.FLAGS and flag != "N":
        parts.append(fhir.FLAGS[flag].lower())
    if range_text:
        parts.append(f"range {range_text}")
    return " · ".join(parts)


def observation(rid: str, result: Result, *, when: str, notes: list[str]) -> dict[str, Any]:
    test = result.test
    code = (
        fhir.concept(test.display, LOINC, test.loinc, test.display)
        if test and test.loinc
        else fhir.concept(result.display)
    )
    obs: dict[str, Any] = {
        "resourceType": "Observation",
        "id": rid,
        "status": "final",
        "category": fhir.category(fhir.OBSERVATION_CATEGORY, "laboratory", "Laboratory"),
        "code": code,
        # No date: the record is held back (the reader says why), never sent undated.
        **({"effectiveDateTime": when} if when else {}),
        "valueQuantity": fhir.quantity(
            fhir.number(result.value), result.unit, result.unit_raw, result.comparator
        ),
    }
    if "T" in when:
        obs["issued"] = when
    interp = fhir.interpretation(result.flag)
    if interp:
        obs["interpretation"] = interp
    ranges = _range_json(result)
    if ranges:
        obs["referenceRange"] = ranges
    if notes:
        obs["note"] = [{"text": n} for n in notes]
    return obs


def item(
    rid: str, result: Result, *, when: str, notes: list[str], ocr: bool, correctable: bool = True
) -> Item:
    """The record of one result. ``correctable``: whether the person can fix its value
    on the confirmation screen (False when what holds it back is not the value)."""
    unit = result.unit.display if result.unit else result.unit_raw
    notes = [*notes, result.comment] if result.comment else notes
    return Item(
        section=f"Lab results: {result.panel_name}",
        label=result.display,
        value=describe(result.value, result.comparator, unit, result.flag, result.range_text),
        resource=observation(rid, result, when=when, notes=notes),
        issues=list(result.issues),
        source=result.line,
        correctable=correctable,
        meta={
            "read_as": result.read_as,
            "unit": unit,
            "range_text": result.range_text,
            "document_flag": result.flag,
            "plausible": list(result.test.plausible) if result.test else None,
            "known": result.test is not None,
            "ocr": ocr,
        },
    )


_ENTERED = re.compile(r"^\s*+(?P<cmp>[<>]=?)?\s*+(?P<value>-?\d++(?:\.\d++)?+)\s*+$")


def _flag(ranges: list[dict[str, Any]], value: str, comparator: str, document_flag: str) -> str:
    """The flag for an entered value: worked out from the range when there is one to
    compare with, else the document's own."""
    low = (ranges[0].get("low") or {}).get("value")
    high = (ranges[0].get("high") or {}).get("value")
    if (low is None and high is None) or comparator:
        return document_flag
    v = float(value)
    flag = "L" if low is not None and v < low else ""
    return "H" if high is not None and v > high else flag


def _entered_issues(target: Item, value: str) -> list[Issue]:
    """What to say about a value a person entered for ``target``."""
    meta = target.meta
    read = " / ".join(meta["read_as"]) or "nothing"
    issues = [Issue("info", f"entered by you (the document was read as {read})")]
    plausible = meta.get("plausible")
    if plausible and not plausible[0] <= float(value) <= plausible[1]:
        issues.append(
            Issue("error", f"{value} is outside anything a lab reports for {target.label}")
        )
    if not meta.get("known"):
        issues.append(
            Issue(
                "info",
                "not in the code table: imported under its printed name, without a LOINC code",
            )
        )
    return issues


def correct(target: Item, text: str) -> None:
    """Put the value a person read off the document on a lab result, and check it again.

    Raises ValueError when ``text`` is not a number. The flag is worked out again
    from the value and the range; the document's own flag is kept when there is no
    range to compare with.
    """
    match = _ENTERED.match(text)
    if not match:
        raise ValueError(f"{text!r} is not a number")
    value, comparator = match["value"], match["cmp"] or ""
    res = target.resource
    quantity = res["valueQuantity"]
    quantity["value"] = fhir.number(value)
    if comparator:
        quantity["comparator"] = comparator
    else:
        quantity.pop("comparator", None)
    meta = target.meta
    ranges = res.get("referenceRange") or [{}]
    flag = _flag(ranges, value, comparator, meta["document_flag"])
    interp = fhir.interpretation(flag)
    if interp:
        res["interpretation"] = interp
    else:
        res.pop("interpretation", None)
    target.issues = _entered_issues(target, value)
    target.value = describe(value, comparator, meta["unit"], flag, meta["range_text"])
    target.meta["entered"] = text.strip()
