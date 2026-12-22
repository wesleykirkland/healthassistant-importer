"""A reading's printed reference range, as a biomarker's own range in Health Assistant.

Health Assistant 0.17.1 picks the range a reading is judged by in this order
(services/biomarkers/reference_ranges.py, ``pick_reference_range``): the range the lab
printed on that reading (the FHIR ``referenceRange`` the importer sends, which always
wins); else the biomarker's stratified ranges (rows by sex, age and unit, ``POST
/biomarkers/{id}/reference-ranges``); else the biomarker's one global min/max, which
has no unit. A biomarker Health Assistant made from a reading has none of the last
two, so a reading entered by hand, or charted against the biomarker, has no range.

The importer gives such a biomarker one stratified row from a printed range: low and
high (or the text alone, "<5", "Negative", when the lab printed no bounds), in the
unit the reading was printed in (Health Assistant matches a row to a reading by unit
id, so a unit it does not know is added to it first: ``new_unit``), for one sex only
when the range itself says so (FHIR ``appliesTo``; never inferred from the patient),
with no age bounds. A range printed with no unit (an INR's, a titer's) gets a row
with no unit, which Health Assistant applies to a reading in any unit: only for a
biomarker none of whose readings has a unit. The
global min/max is left alone: it has no unit to be read in.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from ha_importer import codes, ucum

_SEXES = {"male": "MALE", "female": "FEMALE"}


@dataclass(frozen=True)
class Printed:
    """A printed range and the unit of the reading it was printed with."""

    low: float | None = None
    high: float | None = None
    text: str = ""
    unit: str = ""  # as the reading carries it ("mg/dL", "x10E3/uL")
    ucum: str = ""  # its UCUM code, when it has one
    sex: str = ""  # MALE / FEMALE when the range is for one sex only

    @property
    def bounds(self) -> bool:
        return self.low is not None or self.high is not None

    def same(self) -> tuple[Any, ...]:
        """What two readings must share to have printed the same range."""
        return (self.low, self.high, "" if self.bounds else self.text, self.sex)

    def shown(self) -> str:
        """As the review shows it: "8.4-10.2 mg/dL", "<5 mg/dL", "Negative"."""
        if self.text:
            what = self.text
        elif self.low is not None and self.high is not None:
            what = f"{self.low:g}-{self.high:g}"
        elif self.low is not None:
            what = f">={self.low:g}"
        else:
            what = f"<={self.high:g}"
        for_sex = f" ({self.sex.lower()})" if self.sex else ""
        return f"{what} {self.unit}".strip() + for_sex

    def body(self, unit_id: str | None) -> dict[str, Any]:
        """``POST /biomarkers/{id}/reference-ranges``: no age bounds, no conditions.
        No unit id (a range printed with no unit): the row is for a reading in any
        unit, which is right only for a biomarker whose readings have none."""
        out: dict[str, Any] = {"unit_id": unit_id or None}
        if self.bounds:
            out |= {"low": self.low, "high": self.high}
        else:
            out["text"] = self.text
        if self.sex:
            out["sex"] = self.sex
        return out


def _number(bound: Any) -> float | None:
    value = bound.get("value") if isinstance(bound, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _sex(entry: dict[str, Any]) -> str:
    """MALE / FEMALE when the range's ``appliesTo`` names one sex (FHIR's
    administrative-gender codes), else ""."""
    codings = [
        coding
        for concept in _list(entry.get("appliesTo") or entry.get("applies_to"))
        if isinstance(concept, dict)
        for coding in _list(concept.get("coding"))
        if isinstance(coding, dict)
    ]
    found = (_SEXES.get(str(c.get("code") or "").lower(), "") for c in codings)
    return next((sex for sex in found if sex), "")


_NUMBER = r"-?\d+(?:\.\d+)?"
_TEXT_RANGE = re.compile(
    rf"^(?:(?P<low>{_NUMBER})\s*-\s*(?P<high>{_NUMBER})"
    rf"|(?:<=?|\u2264)\s*(?P<below>{_NUMBER})"
    rf"|(?:>=?|\u2265)\s*(?P<above>{_NUMBER}))"
    r"(?:\s+(?P<unit>\S.*?))?\s*$"
)


def text_bounds(text: str, unit: str) -> tuple[float | None, float | None] | None:
    """The bounds a range printed as text alone spells, the way a lab report's are
    read: "1.0-2.5", "<100" (high 100), ">=60" (low 60), each perhaps followed by
    the reading's own unit. None for anything else ("negative", "CT neg", "< 10
    mg/L" with a reading in another unit or none)."""
    match = _TEXT_RANGE.match(text.strip())
    if match is None:
        return None
    m = match.groupdict()
    if m["unit"] and ucum_of(m["unit"]) != ucum_of(unit):
        return None
    if m["low"] is not None:
        low, high = float(m["low"]), float(m["high"])
        return (low, high) if low <= high else None
    if m["below"] is not None:
        return None, float(m["below"])
    return float(m["above"]), None


def of(quantity: Any, ranges: Any) -> Printed | None:
    """The printed range of a reading: its quantity and its FHIR ``referenceRange``
    (the first entry that has bounds or text; text alone that spells bounds is read
    as them: ``text_bounds``). None when it has none, or bounds that contradict each
    other."""
    quantity = quantity if isinstance(quantity, dict) else {}
    entry = next((e for e in _list(ranges) if _has_range(e)), None)
    return None if entry is None else _printed(entry, quantity)


def _has_range(entry: Any) -> bool:
    """A referenceRange entry with bounds or text."""
    if not isinstance(entry, dict):
        return False
    bounds = (_number(entry.get("low")), _number(entry.get("high")))
    return bounds != (None, None) or bool(str(entry.get("text") or "").strip())


def _printed(entry: dict[str, Any], quantity: dict[str, Any]) -> Printed | None:
    low, high = _number(entry.get("low")), _number(entry.get("high"))
    if low is not None and high is not None and low > high:
        return None
    text = str(entry.get("text") or "").strip()
    unit = str(quantity.get("unit") or quantity.get("code") or "").strip()
    if low is None and high is None:
        low, high = text_bounds(text, unit) or (None, None)
    return Printed(low, high, text, unit, unit_code(quantity), _sex(entry))


def of_resource(r: dict[str, Any]) -> Printed | None:
    """A FHIR Observation's, as the importer sends it."""
    return of(r.get("valueQuantity"), r.get("referenceRange"))


def of_observation(o: dict[str, Any]) -> Printed | None:
    """A reading as Health Assistant's API lists it."""
    return of(o.get("value_quantity"), o.get("reference_range"))


def ucum_of(text: str) -> str:
    """UCUM's code for a unit, read as UCUM reads it (case matters: "g/L" is not
    "G/L"), else as the importer reads a printed one, else the text as it is."""
    text = text.strip()
    if not text:
        return ""
    parsed = ucum.parse(text)
    if parsed:
        return parsed
    found, _ = codes.find_unit(text)
    return found.ucum if found else text


def unit_code(quantity: dict[str, Any]) -> str:
    """A quantity's unit as its UCUM code (its ``code`` when it carries one)."""
    return ucum_of(str(quantity.get("code") or quantity.get("unit") or ""))


def has_range(biomarker: dict[str, Any]) -> bool:
    """Whether a biomarker (as ``GET /biomarkers/`` lists it) has a range of its own:
    any stratified row, or a global min/max."""
    return bool(biomarker.get("reference_ranges")) or any(
        biomarker.get(k) is not None for k in ("reference_range_min", "reference_range_max")
    )


def unit_ids(units: Any) -> dict[str, str]:
    """``GET /biomarkers/units`` as symbol (lower case, as Health Assistant compares
    them) -> id."""
    out: dict[str, str] = {}
    for u in _list(units):
        if isinstance(u, dict) and u.get("symbol") and u.get("id"):
            out.setdefault(str(u["symbol"]).lower(), str(u["id"]))
    return out


def unit_id(p: Printed, ids: dict[str, str]) -> str:
    """Health Assistant's id for the range's unit: the unit as the reading carries it
    (what Health Assistant itself matches a reading's unit by), else its UCUM code;
    "" when it knows neither."""
    for symbol in (p.unit, p.ucum):
        if symbol and symbol.lower() in ids:
            return ids[symbol.lower()]
    return ""


# Health Assistant's names for the units a lab prints, by UCUM code; one it lacks is
# added with its symbol as its name, as Health Assistant names those it adds itself.
_UNIT_NAMES = {
    "U/L": "Units per liter",
    "[IU]/L": "International units per liter",
    "m[IU]/mL": "Milli-international units per milliliter",
    "u[IU]/mL": "Micro-international units per milliliter",
    "meq/L": "Milliequivalents per liter",
    "g/dL": "Grams per deciliter",
    "mg/L": "Milligrams per liter",
    "ug/dL": "Micrograms per deciliter",
    "ug/L": "Micrograms per liter",
    "ng/mL": "Nanograms per milliliter",
    "ng/dL": "Nanograms per deciliter",
    "pg/mL": "Picograms per milliliter",
    "nmol/L": "Nanomoles per liter",
    "pmol/L": "Picomoles per liter",
    "10*3/uL": "Thousand per microliter",
    "10*3/mm3": "Thousand per cubic millimeter",
    "10*6/uL": "Million per microliter",
    "10*12/L": "Trillion cells per liter",
    "fL": "Femtoliters",
    "um3": "Cubic micrometers",
    "pg": "Picograms",
    "s": "Seconds",
    "mm[Hg]": "Millimeters of mercury",
    "Cel": "Degrees Celsius",
    "[degF]": "Degrees Fahrenheit",
    "mg/g": "Milligrams per gram",
    "mL/min/1.(73.m2)": "Milliliters per minute per 1.73 m\u00b2",
    "{ratio}": "Ratio",
    "/min": "Per minute",
    "{beats}/min": "Beats per minute",
    "cm": "Centimeters",
    "mm/h": "Millimeters per hour",
}
_KINDS = (
    (re.compile(r"^%$"), "PERCENTAGE"),
    (re.compile(r"mol/"), "MOLAR_CONCENTRATION"),
    (re.compile(r"^[munpk]?g/[dm]?L$"), "MASS_CONCENTRATION"),
    (re.compile(r"^(10\*\d+)?/[um]?L$|^10\*\d+/mm3$"), "NUMBER_CONCENTRATION"),
    (re.compile(r"^(mm\[Hg\]|kPa)$"), "PRESSURE"),
    (re.compile(r"^(Cel|\[degF\])$"), "TEMPERATURE"),
    (re.compile(r"^([munf]?L|um3)$"), "VOLUME"),
    (re.compile(r"^[munpk]?g$"), "MASS"),
    (re.compile(r"^(s|min|h|d|ms)$"), "TIME"),
    (re.compile(r"^(\{ratio\}|mg/g)$"), "RATIO"),
)


def new_unit(p: Printed) -> dict[str, str] | None:
    """The unit to add to Health Assistant for a range printed in one it lacks, as
    ``POST /biomarkers/units`` takes it; ``None`` when no unit was printed. Its symbol
    is the reading's unit (Health Assistant links a reading to the unit whose symbol
    it is, case aside), in the importer's spelling when that differs only in case
    ("NG/mL" -> "ng/mL")."""
    printed = p.unit.strip()
    if not printed:
        return None
    code = p.ucum or ucum_of(printed)
    known = codes.UNITS.get(codes.norm_unit(printed))
    symbol = known.display if known and known.display.lower() == printed.lower() else printed
    kind = next((k for rx, k in _KINDS if rx.search(code)), "OTHER")
    return {"symbol": symbol, "name": _UNIT_NAMES.get(code, symbol), "quantity_type": kind}
