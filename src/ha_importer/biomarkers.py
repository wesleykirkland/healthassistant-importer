"""What a Health Assistant biomarker for a LOINC code should look like: its name, its
category, and which other codes measure the same thing.

Shared by the catalog cleanup (``ha-importer catalog``, ha_importer.catalog) and the
import, which creates a reading's biomarker itself when Health Assistant would
otherwise make an unnamed-category one (ha_importer.importer). Pure functions of a
:class:`ha_importer.loinc.Term`; nothing here talks to Health Assistant.

**Names.** The importer's own display name when the code is one of its curated
tests (codes.TESTS, codes.VITALS); else LOINC's component in plain words, with the
specimen when it is not blood, serum or plasma: "Creatinine (urine)" (and its
property when the component alone names nothing: "Erythrocyte sedimentation rate",
"Color (urine)"). The catalog cleanup renames to these only where they beat what a
chart calls the test (:func:`renamable`). Not LOINC's
DisplayName: it carries the property in brackets ("Sodium [Moles/Vol]") and the
method ("Albumin BCG dye"), which is not how a person looks a test up.

**Categories.** Health Assistant files a biomarker under a concept; the seeded
catalog uses the examination categories below. :data:`CATEGORY_RULES` is the one
table that picks one from LOINC's class, class type and system.

**Same test.** Two codes measure the same thing when LOINC's component, property,
timing, system (serum, plasma and "serum, plasma or blood" taken as one) and scale
agree; the method is ignored (a lab's "albumin by BCG dye" is albumin). LOINC calls a
few analytes by two names that labs use for one result: see :data:`SAME_ANALYTE`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from ha_importer import codes
from ha_importer.loinc import Term

# Health Assistant's examination-category concepts (its seeded slugs and names).
CATEGORIES = {
    "blood-laboratory": "Blood Laboratory",
    "urine-laboratory": "Urine Laboratory",
    "vital-signs": "Vital Signs",
    "laboratory-tests": "Laboratory Tests",
}

# LOINC CLASS roots of vital signs (BDYWGT.ATOM, BP.MOLEC, ...).
_VITAL_CLASSES = frozenset(
    {"BDYWGT", "BDYHGT", "BP", "BDYTMP", "HRTRATE", "BDYSURF", "RESP", "BDYCRC"}
)
# Serum, plasma and blood in their LOINC spellings (blood cells and fractions too).
_SERUM_PLASMA = frozenset({"Ser", "Plas", "Ser/Plas", "Ser/Plas/Bld"})
_BLOOD = _SERUM_PLASMA | frozenset(
    {"Bld", "BldA", "BldV", "BldC", "BldCo", "BldMV", "Bld.dot", "RBC", "WBC", "PPP", "PRP"}
)
# A specimen worth naming (a test on blood, serum or plasma is the default).
SPECIMENS = {
    "Urine": "urine",
    "Urine sed": "urine sediment",
    "Stool": "stool",
    "CSF": "CSF",
    "Saliva": "saliva",
    "Sweat": "sweat",
    "Semen": "semen",
    "Hair": "hair",
    "Body fld": "body fluid",
    "Synv fld": "synovial fluid",
    "Plr fld": "pleural fluid",
    "Periton fld": "peritoneal fluid",
    "Amnio fld": "amniotic fluid",
    "BldA": "arterial blood",
    "BldV": "venous blood",
    "BldC": "capillary blood",
    "BldCo": "cord blood",
}
# Components LOINC names apart that a lab reports as one result: a metabolic panel's
# "CO2" is total CO2 and "bicarbonate" the same number (codes.TESTS maps both names to
# 2028-9). A merge across these names is proposed, never ticked by default.
SAME_ANALYTE = {"bicarbonate": "carbon dioxide"}


def _is_urine(t: Term) -> bool:
    return t.system.startswith("Urine") or t.system == "Ur"


def _is_vital_class(t: Term) -> bool:
    return t.klass.split(".")[0] in _VITAL_CLASSES or t.klass == "PANEL.VITALS"


def _is_curated_vital(t: Term) -> bool:
    return t.code in _CURATED_VITALS


_CURATED_VITALS = frozenset(
    {v.loinc for v in codes.VITALS.values()}
    | {codes.BLOOD_PRESSURE[0], codes.SYSTOLIC[0], codes.DIASTOLIC[0]}
)

# (why, does it apply, category slug): the first that applies wins. CLASSTYPE 1 is
# laboratory, 2 clinical. The importer's own vital signs come first: 2708-6, its SpO2
# code, is filed by LOINC as arterial blood chemistry.
CATEGORY_RULES: tuple[tuple[str, Callable[[Term], bool], str], ...] = (
    ("a vital sign in the importer's tables", _is_curated_vital, "vital-signs"),
    ("LOINC files it with the vital signs", _is_vital_class, "vital-signs"),
    (
        "pulse oximetry",
        lambda t: t.klass == "PULM" and t.component.startswith("Oxygen saturation"),
        "vital-signs",
    ),
    ("a laboratory test on urine", lambda t: t.classtype == 1 and _is_urine(t), "urine-laboratory"),
    (
        "a laboratory test on blood, serum or plasma",
        lambda t: t.classtype == 1 and t.system in _BLOOD,
        "blood-laboratory",
    ),
    ("another laboratory test", lambda t: t.classtype == 1, "laboratory-tests"),
)


def category(term: Term) -> tuple[str, str] | None:
    """(category slug, why) for a code, or None when no rule files it."""
    for why, applies, slug in CATEGORY_RULES:
        if applies(term):
            return slug, why
    return None


def _curated_name(code: str) -> str:
    for test in codes.TESTS:
        if test.loinc == code:
            return test.display
    for vital in codes.VITALS.values():
        if vital.loinc == code:
            return vital.display
    for known, name in (codes.BLOOD_PRESSURE, codes.SYSTOLIC, codes.DIASTOLIC):
        if known == code:
            return name
    return ""


def curated_aliases(code: str) -> tuple[str, ...]:
    """The other names the importer reads the curated test ``code`` by."""
    return next((t.aliases for t in codes.TESTS if t.loinc == code), ())


def is_curated(code: str) -> bool:
    return bool(_curated_name(code))


def component_words(component: str) -> str:
    """LOINC's component in plain words: "Calcium^^corrected for albumin" ->
    "Calcium, corrected for albumin"; "Cholesterol.in LDL" -> "Cholesterol in LDL";
    "Bilirubin.direct" -> "Bilirubin, direct"."""
    text = component.replace("^^", ", ").replace("^", " ")
    text = re.sub(r"\.(?=in )", " ", text)
    text = re.sub(r"(?<=[A-Za-z)])\.(?=[A-Za-z])", ", ", text)
    return " ".join(text.split())


def specimen(term: Term) -> str:
    """The specimen in words when it is worth naming: "urine", "24-hour urine"."""
    word = SPECIMENS.get(term.system, "")
    if word and term.time == "24H":
        word = f"24-hour {word}"
    return word


# LOINC's properties are short codes (MCnc, NFr, Pres); one in words ("Sedimentation
# Rate") is part of what the test is called.
_PROPERTY_CODE = re.compile(r"^[A-Za-z]{1,8}$")


def _base_name(term: Term) -> str:
    words = component_words(term.component)
    prop = term.property.strip()
    if words == "Observation" and prop:
        return prop  # urine "Observation" of property "Color": its color
    if words and prop and not _PROPERTY_CODE.match(prop):
        return f"{words} {prop.lower()}"
    return words


def renamable(term: Term) -> bool:
    """Whether a biomarker of ``term`` should take :func:`good_name` in place of its
    own: a curated test's always; else only a laboratory test's (a vital sign's,
    history's or questionnaire item's own name reads better than LOINC's parts:
    "Pulse", not "Heart rate", "Are you sexually active?") whose component is not a
    ratio, which a source may have coded the wrong way round ("chol/HDL" under HDL /
    total cholesterol)."""
    if is_curated(term.code):
        return True
    return term.classtype == 1 and "/" not in term.component


def good_name(term: Term) -> str:
    """The name a biomarker for ``term`` should have (see the module docstring)."""
    curated = _curated_name(term.code)
    if curated:
        return curated
    base = term.consumer.strip() or _base_name(term) or term.name
    where = specimen(term)
    return f"{base} ({where})" if where else base


def qualifier(term: Term) -> str:
    """What tells a test from another of its name: its specimen, else its method."""
    plain = {"Bld": "blood", "Ser": "serum", "Plas": "plasma"}
    return specimen(term) or plain.get(term.system, "") or term.method


def _without_bracket(display: str) -> str:
    """A display name without its trailing bracketed part: "TSH [Units/volume]" is
    "TSH". Not a regex: one ending in a long run of spaces would backtrack."""
    body = display.removesuffix("\n")
    if body.endswith("]"):
        last = len(body) - 1
        start = body.find("[", body.rfind("]", 0, last) + 1, last)
        if start >= 0:
            return body[:start].strip()
    return display.strip()


def short_forms(term: Term) -> list[str]:
    """Other names a lab prints for the test: the importer's own aliases for it, and
    LOINC's DisplayName without its bracketed property ("ALT", "TSH Qn")."""
    out = list(curated_aliases(term.code))
    display = _without_bracket(term.display)
    if display and len(display) <= 40:
        out.append(display)
    return out


@dataclass(frozen=True)
class Key:
    """What makes two codes the same test (see the module docstring)."""

    parts: tuple[str, ...]
    value_type: str


def system_group(system: str) -> str:
    return "Ser/Plas" if system in _SERUM_PLASMA else system


def analyte(component: str) -> str:
    folded = component.casefold()
    return SAME_ANALYTE.get(folded, folded)


def same_test_key(term: Term, value_type: str) -> Key:
    """Codes with equal keys measure the same thing. A term without LOINC's parts
    (none in a built table) is keyed by its code alone."""
    if not term.component:
        return Key(("code", term.code), value_type)
    return Key(
        (
            analyte(term.component),
            term.property,
            term.time,
            system_group(term.system),
            term.scale,
        ),
        value_type,
    )


def fold(text: str) -> str:
    return " ".join(str(text or "").split()).casefold()


def merged_aliases(current: list[str], add: list[str], name: str) -> list[str]:
    """``current`` aliases plus ``add``, each once (case folded), never the name
    itself, and never one dropped: Health Assistant links a reading by an alias."""
    out = list(current)  # as they are, whatever they are
    seen = {fold(name), *(fold(a) for a in current)}
    for alias in add:
        text = " ".join(str(alias or "").split())
        if text and fold(text) not in seen:
            seen.add(fold(text))
            out.append(text)
    return out
