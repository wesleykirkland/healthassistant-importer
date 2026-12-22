"""UCUM: a unit as a report prints it -> its UCUM code (https://ucum.org).

Any unit UCUM can express is read, not only the spellings ``codes.UNITS`` lists. The
atoms and prefixes come from UCUM's own table, ``data/ucum-essence.xml``, shipped
unmodified under the UCUM license (``data/UCUM-LICENSE.md``: Copyright Regenstrief
Institute, Inc., https://unitsofmeasure.org/license). The grammar is UCUM's:
components joined by ``.`` and ``/``, each an atom with an optional prefix and
exponent and an optional ``{annotation}``, an integer, or a ``(term)``.

Reports do not always spell units the way UCUM does, so a component is first read
the way a lab means it (``LAB_ATOMS``): mcg is ug, IU is [IU], hr is h, mmHg is
mm[Hg], and u is the enzyme unit U, never UCUM's atomic mass unit. x10E3, 10^3 and
10e3 are all 10*3. A unit printed in capitals is read with UCUM's case-insensitive
codes, so MG/DL is mg/dL and not megagrams per deciliter.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # parses only the package's own file
from dataclasses import dataclass
from functools import cache
from importlib.resources import files

_NS = "{http://unitsofmeasure.org/ucum-essence}"

# UCUM -> how labs spell it (lower case). Checked before UCUM's own atoms, so these
# win where UCUM reads the letters another way (u, AU, K, in).
_LAB_SPELLINGS: dict[str, tuple[str, ...]] = {
    "ug": ("mcg",),
    "uL": ("mcl",),
    "umol": ("mcmol",),
    "[IU]": ("iu",),
    "k[IU]": ("kiu",),
    "m[IU]": ("miu",),
    "u[IU]": ("uiu", "mciu"),
    "U": ("u",),
    "kU": ("ku",),
    "mU": ("mu",),
    "[arb'U]": ("au",),
    "[EU]": ("eu",),
    "[ELU]": ("elu",),
    "[GPL'U]": ("gpl",),
    "[MPL'U]": ("mpl",),
    "[APL'U]": ("apl",),
    "[CFU]": ("cfu",),
    "[ppm]": ("ppm",),
    "[ppb]": ("ppb",),
    "[pH]": ("ph",),
    "h": ("hr", "hrs", "hour", "hours"),
    "s": ("sec", "secs", "second", "seconds"),
    "min": ("mins", "minute", "minutes"),
    "d": ("day", "days"),
    "wk": ("week", "weeks", "wks"),
    "mo": ("month", "months", "mos"),
    "a": ("yr", "yrs", "year", "years"),
    "mm[Hg]": ("mmhg",),
    "cm[H2O]": ("cmh2o",),
    "[lb_av]": ("lb", "lbs", "pound", "pounds"),
    "[oz_av]": ("oz", "ounce", "ounces"),
    "[in_i]": ("in", "inch", "inches"),
    "[ft_i]": ("ft", "foot", "feet"),
    "[degF]": ("degf",),
    "Cel": ("degc",),
    "[HPF]": ("hpf",),
    "[LPF]": ("lpf",),
    "{cells}": ("cell", "cells"),
    "{copies}": ("copies",),
    "{ratio}": ("ratio",),
    "{index}": ("index",),
    "{titer}": ("titer",),
    "{beats}": ("beats",),
    "{breaths}": ("breaths",),
    "10*3": ("k", "thou"),
    "10*6": ("mil", "mill"),
    "mL": ("cc",),
    "g": ("gm", "gms", "gram", "grams"),
    "kg": ("kgs",),
}
# A lab's spelling of an atom -> the UCUM it means.
LAB_ATOMS: dict[str, str] = {
    spelling: code for code, spellings in _LAB_SPELLINGS.items() for spelling in spellings
}

# Of two UCUM codes for one unit, the one written.
_PREFERRED = {"l": "L", "[iU]": "[IU]"}

_POWER = re.compile(r"[x\u00d7*]?10[\^*eE]([+-]?\d++)")
_NOTES = re.compile(r"\{[^{}]*+\}")
# An integer, which LOINC also annotates: "/100{WBCs}".
_FACTOR = re.compile(r"\d++(?:\{[^{}]*+\})?")
_PER_COUNT = re.compile(r"(\d++)([A-Za-z\[].*+)")


@dataclass(frozen=True)
class _Table:
    """One way of spelling UCUM: case-sensitive codes, or case-insensitive ones."""

    upper: bool  # the case-insensitive codes, which are all capitals
    atoms: dict[str, str]  # code -> the case-sensitive code to write
    metric: frozenset[str]  # codes that take a prefix
    prefixes: tuple[tuple[str, str], ...]  # (code, case-sensitive code), longest first


@cache
def _root() -> ET.Element:
    return ET.fromstring((files("ha_importer") / "data" / "ucum-essence.xml").read_bytes())


@cache
def _tables() -> tuple[_Table, _Table]:
    root = _root()
    cs: dict[str, str] = {}
    ci: dict[str, str] = {}
    cs_metric: set[str] = set()
    ci_metric: set[str] = set()
    for el in [*root.iter(f"{_NS}base-unit"), *root.iter(f"{_NS}unit")]:
        code, code_ci = el.get("Code", ""), el.get("CODE", "")
        write = _PREFERRED.get(code, code)
        cs[code] = write
        ci.setdefault(code_ci, write)
        if el.get("isMetric", "yes") == "yes":  # base units have no isMetric: all are
            cs_metric.add(code)
            ci_metric.add(code_ci)
    prefixes = [(p.get("Code", ""), p.get("CODE", "")) for p in root.iter(f"{_NS}prefix")]
    by_length = sorted(prefixes, key=lambda p: -len(p[0]))
    return (
        _Table(False, cs, frozenset(cs_metric), tuple((c, c) for c, _ in by_length)),
        _Table(True, ci, frozenset(ci_metric), tuple((i, c) for c, i in by_length)),
    )


def _atom(symbol: str, table: _Table) -> str | None:
    """An atom, with any prefix, as UCUM writes it."""
    lab = LAB_ATOMS.get(symbol.lower())
    if lab:
        return lab
    key = symbol.upper() if table.upper else symbol
    if key in table.atoms:
        return table.atoms[key]
    for prefix, write in table.prefixes:
        rest = key[len(prefix) :]
        if key.startswith(prefix) and rest in table.metric:
            return write + table.atoms[rest]
    return None


def _split(term: str) -> list[str]:
    """Components and the operators between them: "/min" is ["", "/", "min"]."""
    parts: list[str] = []
    depth = start = 0
    for i, ch in enumerate(term):
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        elif ch in "./" and depth == 0:
            parts += [term[start:i], ch]
            start = i + 1
    parts.append(term[start:])
    return parts


def _component(text: str, table: _Table) -> str | None:
    if text.startswith("(") and text.endswith(")"):
        inner = _term(text[1:-1], table)
        return f"({inner})" if inner else None
    if _FACTOR.fullmatch(text) or _NOTES.fullmatch(text):
        return text
    per = _PER_COUNT.fullmatch(text)
    if per:  # "24h" in mg/24h: UCUM's mg/(24.h)
        inner = _component(per[2], table)
        return f"({per[1]}.{inner})" if inner else None
    symbol, exponent, note = _pieces(text)
    atom = _atom(symbol, table)
    return None if atom is None else atom + exponent + note


def _pieces(text: str) -> tuple[str, str, str]:
    """A component's atom, exponent and annotation: "m2{body}" is m, 2, {body}."""
    note = ""
    if text.endswith("}") and "{" in text:
        text, note = text[: text.rindex("{")], text[text.rindex("{") :]
    end = len(text)
    while end > 1 and text[end - 1].isdigit():
        end -= 1
    if len(text) > end > 1 and text[end - 1] in "+-":
        end -= 1
    return text[:end], text[end:], note


def _term(term: str, table: _Table) -> str | None:
    parts = _split(term)
    out: list[str] = []
    for i, part in enumerate(parts):
        if i % 2:
            out.append(part)
            continue
        if not part and i == 0 and len(parts) > 1 and parts[1] == "/":
            continue  # a leading "/": "/min" is per minute
        code = _component(part, table) if part else None
        if code is None:
            return None
        out.append(code)
    return "".join(out)


def _rewrite(text: str) -> str:
    """A printed unit with the spellings UCUM has no grammar for made into UCUM's."""
    t = re.sub(r"\s+", "", text)
    for a, b in (("µ", "u"), ("μ", "u"), ("²", "2"), ("³", "3"), ("°", "deg")):
        t = t.replace(a, b)
    t = _POWER.sub(r"10*\1", t)
    return t.replace("^", "")


def parse(text: str) -> str | None:
    """The UCUM code of a unit as printed, or None when it is not a unit."""
    t = _rewrite(text)
    if not t:
        return None
    cs, ci = _tables()
    capitals = not any(ch.islower() for ch in _NOTES.sub("", t))
    for table in (ci, cs) if capitals else (cs, ci):
        code = _term(t, table)
        if code:
            return code
    return None


def display(code: str) -> str:
    """A UCUM code as a person reads it: 10*3/uL as 10^3/uL, [IU]/L as IU/L, mm[Hg]
    as mmHg, [lb_av] as lb, {cells}/uL as cells/uL, mg/g{creat} as mg/g creat."""
    shown = code.replace("10*", "10^").replace("[arb'U]", "AU")
    shown = re.sub(r"\[([^\]_']++)[^\]]*+\]", r"\1", shown)
    shown = re.sub(r"(?<=[^./(])\{", " ", shown)  # mg/g{creat}: "mg/g creat"
    shown = re.sub(r"\((\d++)\.([^()]++)\)", r"\1 \2", shown)  # mg/(24.h): "mg/24 h"
    return shown.replace("{", "").replace("}", "")


def version() -> str:
    """The UCUM table's version, for ``ha-importer check``."""
    root = _root()
    return f"{root.get('version')} ({root.get('revision-date')})"
