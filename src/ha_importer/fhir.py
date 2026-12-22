"""Small builders for the FHIR R4 resources readers make.

No resource names its patient: Health Assistant's import puts every record on the
chart picked on the confirmation screen (phr_sync.transform adds the reference).
"""

from __future__ import annotations

import base64
import re
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ha_importer.codes import UCUM, Unit

OBSERVATION_CATEGORY = "http://terminology.hl7.org/CodeSystem/observation-category"
INTERPRETATION = "http://terminology.hl7.org/CodeSystem/v3-ObservationInterpretation"
V2_0074 = "http://terminology.hl7.org/CodeSystem/v2-0074"
CONDITION_CATEGORY = "http://terminology.hl7.org/CodeSystem/condition-category"
CONDITION_CLINICAL = "http://terminology.hl7.org/CodeSystem/condition-clinical"
ACT_CODE = "http://terminology.hl7.org/CodeSystem/v3-ActCode"
ROLE_CODE = "http://terminology.hl7.org/CodeSystem/v3-RoleCode"

FLAGS = {
    "L": "Low",
    "H": "High",
    "LL": "Critical low",
    "HH": "Critical high",
    "A": "Abnormal",
    "N": "Normal",
}

# Credentials written after a clinician's name.
_CREDENTIALS = re.compile(
    r"(?:,?\s+(?:MD|DO|NP|PA|PA-C|FNP|FNP-C|FNP-BC|APRN|CNP|RN|LPN|PhD|PharmD|DPM|DC|OD|"
    r"MBBS|DDS|DMD|CRNP|ANP|ACNP|AGNP))+\.?\s*$",
    re.IGNORECASE,
)


def concept(
    text: str, system: str | None = None, code: str | None = None, display: str | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {"text": text}
    if system and code:
        out["coding"] = [{"system": system, "code": code, "display": display or text}]
    return out


def category(system: str, code: str, display: str) -> list[dict[str, Any]]:
    return [{"coding": [{"system": system, "code": code, "display": display}]}]


def number(text: str) -> int | float:
    """A printed number, an int when it has no decimals ("138" -> 138, "1.05" -> 1.05)."""
    return float(text) if "." in text else int(text)


def quantity(value: float, unit: Unit | None, raw_unit: str = "", comparator: str = "") -> dict:
    out: dict[str, Any] = {"value": value}
    if comparator:
        out["comparator"] = comparator
    if unit is not None:
        out.update({"unit": unit.display, "system": UCUM, "code": unit.ucum})
    elif raw_unit:
        out["unit"] = raw_unit
    return out


def ref(resource: dict[str, Any], display: str = "") -> dict[str, Any]:
    out = {"reference": f"{resource['resourceType']}/{resource['id']}"}
    if display:
        out["display"] = display
    return out


def us_date(text: str) -> str:
    """MM/DD/YYYY -> YYYY-MM-DD ("" when it is not a date)."""
    try:
        return datetime.strptime(text.strip(), "%m/%d/%Y").date().isoformat()
    except ValueError:
        return ""


def us_datetime(date: str, time: str, zone: ZoneInfo) -> str:
    """MM/DD/YYYY and "8:25 AM" (or "13:06") -> an ISO dateTime in ``zone``
    ("" when it cannot be read)."""
    for fmt in ("%m/%d/%Y %I:%M %p", "%m/%d/%Y %H:%M"):
        try:
            parsed = datetime.strptime(f"{date.strip()} {time.strip().upper()}", fmt)
        except ValueError:
            continue
        return parsed.replace(tzinfo=zone).isoformat()
    return ""


# dateTime fields that may hold a bare date. Health Assistant reads a bare date as
# midnight UTC, which is the evening before in the Americas: a visit's readings and
# events then show on the previous day. (Encounter.period.start is kept as a date
# there, but from the same parse, so it moves too.)
_DATE_FIELDS = (
    "effectiveDateTime",
    "issued",
    "onsetDateTime",
    "abatementDateTime",
    "recordedDate",
    "dateAsserted",
    "performedDateTime",
    "authoredOn",
    "occurrenceDateTime",
    "date",
)
_PERIODS = ("period", "effectivePeriod", "performedPeriod")
_BARE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# document_reference() writes a bare day as UTC midnight (its date is an instant).
_UTC_MIDNIGHT = re.compile(r"^(\d{4}-\d{2}-\d{2})T00:00:00(?:\.0+)?Z$")


def local_day(day: str, zone: ZoneInfo) -> str:
    """YYYY-MM-DD -> the start of that day in ``zone`` ("2025-01-15T00:00:00-05:00")."""
    return datetime.fromisoformat(day).replace(tzinfo=zone).isoformat()


def _localized(value: Any, zone: ZoneInfo, *, instant: bool = False) -> Any:
    if not isinstance(value, str):
        return value
    if _BARE_DATE.match(value):
        return local_day(value, zone)
    if instant and (m := _UTC_MIDNIGHT.match(value)):
        return local_day(m[1], zone)
    return value


def _localize_period(period: Any, zone: ZoneInfo) -> None:
    if not isinstance(period, dict):
        return
    for end in ("start", "end"):
        if end in period:
            period[end] = _localized(period[end], zone)


def _localize_one(resource: dict[str, Any], zone: ZoneInfo) -> None:
    instant = resource.get("resourceType") == "DocumentReference"
    for name in _DATE_FIELDS:
        if name in resource:
            resource[name] = _localized(resource[name], zone, instant=instant and name == "date")
    for name in _PERIODS:
        _localize_period(resource.get(name), zone)


def localize_dates(resources: list[dict[str, Any]], zone: ZoneInfo) -> list[dict[str, Any]]:
    """The resources with each bare date (a day, no time) as the start of that day in
    ``zone``, so Health Assistant keeps it on the same day. Changes them in place."""
    for r in resources:
        _localize_one(r, zone)
    return resources


def split_credentials(name: str) -> tuple[str, list[str]]:
    """("Alex Rivera MD") -> ("Alex Rivera", ["MD"])."""
    match = _CREDENTIALS.search(name)
    if not match:
        return name.strip(), []
    creds = [c for c in re.split(r"[\s,]+", match.group(0).strip(" .,")) if c]
    return name[: match.start()].strip(" ,"), creds


def practitioner(rid: str, written: str) -> dict[str, Any]:
    """A clinician from a name as written ("Alex Rivera MD")."""
    name, creds = split_credentials(written)
    words = name.split()
    human: dict[str, Any] = {"text": name}
    if len(words) >= 2:
        human["family"] = words[-1]
        human["given"] = words[:-1]
    if creds:
        human["suffix"] = creds
    return {"resourceType": "Practitioner", "id": rid, "name": [human]}


def organization(rid: str, name: str, alias: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"resourceType": "Organization", "id": rid, "name": name}
    if alias:
        out["alias"] = [alias]
    return out


def attachment(data: bytes, content_type: str, title: str) -> dict[str, Any]:
    return {
        "contentType": content_type,
        "data": base64.b64encode(data).decode("ascii"),
        "title": title,
    }


def document_reference(
    rid: str,
    *,
    kind: str,
    when: str,
    content: dict[str, Any],
    encounter: dict[str, Any] | None = None,
    author: str = "",
) -> dict[str, Any]:
    """A note (text/plain content) or a file (PDF, image) with what it belongs to."""
    out: dict[str, Any] = {
        "resourceType": "DocumentReference",
        "id": rid,
        "status": "current",
        "type": {"text": kind},
        "content": [{"attachment": content}],
    }
    if when:
        out["date"] = when if "T" in when else f"{when}T00:00:00Z"
    if author:
        out["author"] = [{"display": author}]
    if encounter is not None:
        out["context"] = {"encounter": [ref(encounter)]}
    return out


def note(rid: str, *, kind: str, when: str, text: str, encounter=None, author="") -> dict:
    content = attachment(text.encode("utf-8"), "text/plain", kind)
    return document_reference(
        rid, kind=kind, when=when, content=content, encounter=encounter, author=author
    )


def interpretation(flag: str) -> list[dict[str, Any]] | None:
    if flag not in FLAGS:
        return None
    return [{"coding": [{"system": INTERPRETATION, "code": flag, "display": FLAGS[flag]}]}]
