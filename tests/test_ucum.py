"""ucum: units as reports print them, read by UCUM's own table and grammar."""

from __future__ import annotations

import pytest

from ha_importer import ucum


@pytest.mark.parametrize(
    ("printed", "code", "shown"),
    [
        # UCUM as it is
        ("mg/dL", "mg/dL", "mg/dL"),
        ("mmol/L", "mmol/L", "mmol/L"),
        ("10*3/uL", "10*3/uL", "10^3/uL"),
        ("m.s-2", "m.s-2", "m.s-2"),
        ("10*-3", "10*-3", "10^-3"),
        ("m+2", "m+2", "m+2"),
        ("/min", "/min", "/min"),
        ("1", "1", "1"),
        ("/100{WBCs}", "/100{WBCs}", "/100 WBCs"),
        ("g/(24.h)", "g/(24.h)", "g/24 h"),
        ("[fur_us]", "[fur_us]", "fur"),
        ("{RBCs}/uL", "{RBCs}/uL", "RBCs/uL"),
        ("mg/g{creat}", "mg/g{creat}", "mg/g creat"),
        ("kg.m2{body}", "kg.m2{body}", "kg.m2 body"),
        ("mL/min/{1.73_m2}", "mL/min/{1.73_m2}", "mL/min/1.73_m2"),
        ("mo/dl", "mo/dL", "mo/dL"),  # months: valid UCUM, which is why codes asks first
        # lowercase liter, written L
        ("mg/dl", "mg/dL", "mg/dL"),
        ("[iU]/l", "[IU]/L", "IU/L"),
        # the way labs spell it
        ("mcg/dL", "ug/dL", "ug/dL"),
        ("µg/L", "ug/L", "ug/L"),
        ("IU/L", "[IU]/L", "IU/L"),
        ("mIU/mL", "m[IU]/mL", "mIU/mL"),
        ("uIU/mL", "u[IU]/mL", "uIU/mL"),
        ("u/l", "U/L", "U/L"),
        ("AU/mL", "[arb'U]/mL", "AU/mL"),
        ("x10E3/uL", "10*3/uL", "10^3/uL"),
        ("x 10^9 / L", "10*9/L", "10^9/L"),
        ("\u00d710e6/µL", "10*6/uL", "10^6/uL"),
        ("K/uL", "10*3/uL", "10^3/uL"),
        ("cells/uL", "{cells}/uL", "cells/uL"),
        ("/HPF", "/[HPF]", "/HPF"),
        ("mm/hr", "mm/h", "mm/h"),
        ("ng/mL/hr", "ng/mL/h", "ng/mL/h"),
        ("seconds", "s", "s"),
        ("mg/24 hr", "mg/(24.h)", "mg/24 h"),
        ("kg/m²", "kg/m2", "kg/m2"),
        ("m^2", "m2", "m2"),
        ("°F", "[degF]", "degF"),
        ("°C", "Cel", "Cel"),
        ("lbs", "[lb_av]", "lb"),
        ("in", "[in_i]", "in"),
        ("mmHg", "mm[Hg]", "mmHg"),
        # capitals: UCUM's case-insensitive codes (MG is milligrams, not megagrams)
        ("MG/DL", "mg/dL", "mg/dL"),
        ("MEQ/L", "meq/L", "meq/L"),
        ("NG/ML/HR", "ng/mL/h", "ng/mL/h"),
        ("%", "%", "%"),
        ("Mg/Dl", "mg/dL", "mg/dL"),  # not case-sensitive UCUM: read the other way
    ],
)
def test_parse(printed: str, code: str, shown: str) -> None:
    assert ucum.parse(printed) == code
    assert ucum.display(code) == shown


@pytest.mark.parametrize(
    "printed",
    ["", "  ", "furlongs", "ulU/ML", "/", "mg/", "mg//dL", "(mg", "mg)", "()", "24x", "-1", "m-"],
)
def test_not_a_unit(printed: str) -> None:
    assert ucum.parse(printed) is None


def test_lab_spellings_are_lower_case_and_valid_ucum() -> None:
    for spelling, code in ucum.LAB_ATOMS.items():
        assert spelling == spelling.lower()
        assert ucum.parse(code) == code, spelling


def test_version() -> None:
    assert ucum.version().startswith("2.")
