"""What a lab report of any layout says about itself: who it is for, when the samples
were collected, when it was reported, who ordered it.

Labs print these as labelled fields ("Patient: ...", "DOB: ...", "Collected: ..."),
often several to a line in columns. A field is a label at the start of a line or of
a column (after a gap of two spaces or more), then its value, up to the next gap.
Dates are read in the forms US labs print them: ``01/14/2025``, ``01/14/25``,
``2025-01-14``, ``Jan 14, 2025``, ``January 14, 2025`` and ``14-Jan-2025``.

With OCR the fields are read from every pass and each is taken as most passes read
it (:func:`agreed`): a date misread in one pass is outvoted, and a field no two
passes agree on is reported, not guessed.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, fields, replace
from datetime import date, datetime
from zoneinfo import ZoneInfo

_MONTHS = {
    m: n
    for n, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        1,
    )
    for m in names
}
_MONTH = r"(?P<month>[A-Za-z]{3,9})\.?"
DATE = re.compile(
    r"(?P<us>(?P<m>\d{1,2})[/-](?P<d>\d{1,2})[/-](?P<y>\d{4}|\d{2}))(?![\d/-])"
    r"|(?P<iso>(?P<iy>\d{4})-(?P<im>\d{2})-(?P<id>\d{2}))(?!\d)"
    rf"|(?P<long>{_MONTH}\s++(?P<ld>\d{{1,2}}),?\s++(?P<ly>\d{{4}}))"
    rf"|(?P<euro>(?P<ed>\d{{1,2}})[ -](?P<emonth>[A-Za-z]{{3,9}})\.?[ -](?P<ey>\d{{4}}))"
)
TIME = re.compile(r"(?P<h>\d{1,2}):(?P<min>\d{2})(?::\d{2})?+(?:\s*+(?P<ampm>[AaPp])\.?[Mm]\.?)?")

# Labels, as a lab prints them (any case). A label is matched at the start of a line or
# of a column, so "Physician Name:" is not a patient's "Name:".
_COLLECTED = (
    r"date\s*+(?:/\s*+time\s*+)?collected|collection\s*+date(?:\s*+/\s*+time)?"
    r"|collected(?:\s++on)?|specimen\s++collected|date\s++drawn|drawn"
)
_REPORTED = (
    r"date\s++reported|report(?:ed)?\s++date|reported|result(?:ed)?\s++date|resulted"
    r"|date\s++of\s++service|service\s++date|dos"
)
_BIRTH = r"dob|d\.o\.b\.?|date\s++of\s++birth|birth\s*+date"
_PATIENT = r"patient\s++name|patient|name"
_CHART = r"mrn|medical\s++record\s*+(?:number|no\.?|#)|patient\s++id|chart\s*+(?:number|no\.?|#)"
_ORDERED = r"ordered\s++by|ordering\s++(?:physician|provider|doctor|clinician)"
_START = r"(?:^|(?<=\s\s)|(?<=\|))\s*+"
_VALUE = r"(?P<value>\S++(?: \S++)*+)"


def _field(labels: str, sep: str = r"\s*+[:#]?\s*+", start: str = _START) -> re.Pattern[str]:
    return re.compile(rf"{start}(?:{labels})(?:{sep}){_VALUE}", re.I)


COLLECTED = _field(_COLLECTED)
REPORTED = _field(_REPORTED)
# A birth date's label is plain enough to be found anywhere ("Age: 40 DOB 7/4/85").
BIRTH = _field(_BIRTH, start=r"\b")
# A name or a number needs its colon: "Patient Note" and "Name of test" are not fields.
PATIENT = _field(_PATIENT, r"\s*+:\s*+")
CHART = _field(_CHART, r"\s*+[:#]\s*+|\s++(?=[^\s\d]*+\d)")
ORDERED = _field(_ORDERED, r"\s*+:?\s*+")
CHART_NUMBER = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*+")
# A line about the person's birth: its date is never the report's.
_BIRTH_LINE = re.compile(rf"(?:{_BIRTH})\b|\bage\b|\bborn\b", re.I)


def _year(text: str) -> int:
    """A year as printed: two digits are this century's up to this year, else the last."""
    year = int(text)
    if len(text) == 2:
        now = date.today().year
        year += 2000 if 2000 + year <= now else 1900
    return year


def _month(text: str) -> int:
    return _MONTHS.get(text.lower(), 0)


def _ymd(match: re.Match[str]) -> tuple[int, int, int]:
    if match["us"]:
        return _year(match["y"]), int(match["m"]), int(match["d"])
    if match["iso"]:
        return int(match["iy"]), int(match["im"]), int(match["id"])
    if match["long"]:
        return int(match["ly"]), _month(match["month"]), int(match["ld"])
    return int(match["ey"]), _month(match["emonth"]), int(match["ed"])


def as_date(match: re.Match[str]) -> str:
    """The date a :data:`DATE` match is, as YYYY-MM-DD ("" when no such day)."""
    try:
        return date(*_ymd(match)).isoformat()
    except ValueError:
        return ""


def find_date(text: str) -> str:
    """The first date in ``text``, as YYYY-MM-DD ("" for none)."""
    return next((d for m in DATE.finditer(text) if (d := as_date(m))), "")


def as_time(text: str) -> str:
    """The time at the start of ``text`` as HH:MM, 24-hour ("" for none): after a date,
    labs print it after a space, a comma, a slash or "at"."""
    match = TIME.match(re.sub(r"^[\s,/@]*+(?:at\s++)?", "", text, flags=re.I))
    if not match:
        return ""
    hour, minute = int(match["h"]), int(match["min"])
    ampm = (match["ampm"] or "").lower()
    if ampm and 1 <= hour <= 12:
        hour = hour % 12 + (12 if ampm == "p" else 0)
    if hour > 23 or minute > 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


@dataclass(frozen=True)
class Details:
    """The fields of one reading of a report ("" for each not found)."""

    patient: str = ""
    birth_date: str = ""  # YYYY-MM-DD
    chart: str = ""
    collected: str = ""  # YYYY-MM-DD
    collected_time: str = ""  # HH:MM
    reported: str = ""  # YYYY-MM-DD
    first_date: str = ""  # the first date printed anywhere but by a birth date
    orderer: str = ""


def _dated(pattern: re.Pattern[str], line: str) -> tuple[str, str]:
    """The date (and time after it) a labelled field on ``line`` holds."""
    for match in pattern.finditer(line):
        when = DATE.match(match["value"])
        if when and (day := as_date(when)):
            return day, as_time(match["value"][when.end() :])
    return "", ""


def _first_date(line: str) -> str:
    """The first date on a line that is not about a birth, with its year in full: a
    browser's print footer dates the print, not the report, with two digits."""
    if _BIRTH_LINE.search(line):
        return ""
    for match in DATE.finditer(line):
        if (match["y"] is None or len(match["y"]) == 4) and (day := as_date(match)):
            return day
    return ""


def _text(pattern: re.Pattern[str], line: str) -> str:
    match = pattern.search(line)
    return match["value"].strip(" ,;") if match else ""


def details(text: str) -> Details:
    """The fields one reading of a report has (the first of each)."""
    found: dict[str, str] = {}

    def put(name: str, value: str) -> None:
        if value and not found.get(name):
            found[name] = value

    for line in text.split("\n"):
        if "://" in line:  # a browser's print header
            continue
        collected, at = _dated(COLLECTED, line)
        if collected and not found.get("collected"):
            found["collected"], found["collected_time"] = collected, at
        put("reported", _dated(REPORTED, line)[0])
        put("birth_date", _dated(BIRTH, line)[0])
        put("patient", _text(PATIENT, line))
        chart = CHART_NUMBER.match(_text(CHART, line))
        put("chart", chart.group() if chart else "")
        put("orderer", _text(ORDERED, line))
        put("first_date", _first_date(line))
    return Details(**found)


def agreed(readings: list[Details], *, ocr: bool) -> tuple[Details, list[str]]:
    """Each field as most readings have it, and the fields OCR passes disagree on.

    With OCR a field is taken when at least two passes read it the same way and more
    often than any other way; one no two passes agree on is left empty and named.
    """
    out: dict[str, str] = {}
    disagree: list[str] = []
    for f in fields(Details):
        counts = Counter(v for d in readings if (v := getattr(d, f.name))).most_common(2)
        if not counts:
            continue
        (top, n), runner_up = counts[0], (counts[1][1] if len(counts) > 1 else 0)
        if ocr and len(readings) >= 2 and (n < 2 or n <= runner_up):
            disagree.append(f.name)
            continue
        out[f.name] = top
    return replace(Details(), **out), disagree


def collected_at(found: Details, zone: ZoneInfo) -> str:
    """When the samples were collected, as an ISO dateTime in ``zone`` when the report
    gives the time, else the day ("" when it gives no collection date)."""
    if not found.collected:
        return ""
    if not found.collected_time:
        return found.collected
    moment = datetime.fromisoformat(f"{found.collected}T{found.collected_time}")
    return moment.replace(tzinfo=zone).isoformat()
