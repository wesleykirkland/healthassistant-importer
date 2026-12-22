"""labinfo: what a lab report of any layout says about itself (made-up reports)."""

from __future__ import annotations

from datetime import date
from unittest import mock
from zoneinfo import ZoneInfo

import pytest

from ha_importer import labinfo
from ha_importer.labinfo import Details


class _Today(date):
    @classmethod
    def today(cls) -> _Today:
        return cls(2025, 6, 1)


@pytest.mark.parametrize(
    ("text", "day"),
    [
        ("01/14/2025", "2025-01-14"),
        ("1/4/2025", "2025-01-04"),
        ("01-14-2025", "2025-01-14"),
        ("01/14/25", "2025-01-14"),  # two digits: this century, up to this year
        ("01/14/26", "1926-01-14"),  # after this year: the last century
        ("2025-01-14", "2025-01-14"),
        ("Jan 14, 2025", "2025-01-14"),
        ("January 14 2025", "2025-01-14"),
        ("Sept. 4, 2025", "2025-09-04"),
        ("14-Jan-2025", "2025-01-14"),
        ("14 Jan. 2025", "2025-01-14"),
        ("seen 2/30/2025, then 3/1/2025", "2025-03-01"),  # no February 30th
        ("Smarch 4, 2025", ""),  # no such month
        ("2025-13-01", ""),
        ("01/14/2025/3", ""),  # not a date on its own
        ("no date", ""),
    ],
)
def test_find_date(text: str, day: str) -> None:
    with mock.patch.object(labinfo, "date", _Today):
        assert labinfo.find_date(text) == day


@pytest.mark.parametrize(
    ("text", "time"),
    [
        (" 07:50", "07:50"),
        (" / 07:50 EST", "07:50"),
        (", 3:05 pm", "15:05"),
        (" at 12:00 AM", "00:00"),
        (" 12:30 p.m.", "12:30"),
        (" 13:06:59", "13:06"),
        (" 13:06 PM", "13:06"),  # a 24-hour time with a stray PM
        (" 25:00", ""),
        (" 10:75", ""),
        (" 0750", ""),
        ("", ""),
    ],
)
def test_as_time(text: str, time: str) -> None:
    assert labinfo.as_time(text) == time


REPORT = "\n".join(
    [
        "Patient: EXAMPLE, ROBIN T        DOB: 07/04/1985         Patient ID: 900001",
        "Ordering Physician: SAM OKAFOR DO     Physician Name: Someone Else",
        "Collected: 03/03/2025 / 07:50    Received: 03/03/2025    Reported: 03/04/2025",
        "Patient Note: fasting",
    ]
)


def test_details() -> None:
    assert labinfo.details(REPORT) == Details(
        patient="EXAMPLE, ROBIN T",
        birth_date="1985-07-04",
        chart="900001",
        collected="2025-03-03",
        collected_time="07:50",
        reported="2025-03-04",
        first_date="2025-03-03",  # the birth date's line is passed over
        orderer="SAM OKAFOR DO",
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The first of each field; a birth date's label anywhere on the line.
        (
            "Name: Robin Example  Age: 40 DOB 7/4/1985\nName: Someone Else",
            Details(patient="Robin Example", birth_date="1985-07-04"),
        ),
        # A number without a colon needs a digit in it.
        ("MRN 12-AB", Details(chart="12-AB")),
        ("Chart # A1;x", Details(chart="A1")),
        ("Patient ID pending", Details()),
        # "Ordered by" with no colon, as a portal prints it.
        ("Ordered by Sam Okafor, DO", Details(orderer="Sam Okafor, DO")),
        # A collection date that is no date, then one that is.
        (
            "Collected: pending  Collected: 3/3/2025",
            Details(collected="2025-03-03", first_date="2025-03-03"),
        ),
        ("Date Collected: 2/30/2025", Details()),
        # Only the first collection date (and its time) is taken.
        (
            "Collected 3/3/2025 08:00\nCollected 3/4/2025 09:00",
            Details(collected="2025-03-03", collected_time="08:00", first_date="2025-03-03"),
        ),
        # A browser's print header and footer date the print, not the report.
        ("Results  https://portal.example.test 01/02/2025\n1 of 2   12/21/26, 8:15 PM", Details()),
        ("Printed March 3, 2025", Details(first_date="2025-03-03")),
    ],
)
def test_details_fields(text: str, expected: Details) -> None:
    assert labinfo.details(text) == expected


def test_agreed_text_layer_takes_the_one_reading() -> None:
    one = Details(patient="A", collected="2025-03-03")
    assert labinfo.agreed([one], ocr=False) == (one, [])


def test_agreed_ocr_needs_two_passes_to_agree() -> None:
    passes = [
        Details(patient="EXAMPLE", birth_date="1985-07-04", collected="2025-03-03"),
        Details(patient="EXAMPLE", birth_date="1985-07-04", collected="2025-03-08"),
        Details(patient="EXAMPIE", birth_date="1985-07-01", collected="2025-03-03"),
        Details(patient="EXAMPLE", birth_date="1985-07-01", collected="2025-03-08"),
    ]
    found, disagree = labinfo.agreed(passes, ocr=True)
    assert found == Details(patient="EXAMPLE")
    assert disagree == ["birth_date", "collected"]  # ties
    # One pass alone, of several, is not enough either.
    found, disagree = labinfo.agreed([Details(chart="1"), Details()], ocr=True)
    assert (found, disagree) == (Details(), ["chart"])
    # A single OCR pass has nothing to compare: its reading is taken.
    assert labinfo.agreed([Details(chart="1")], ocr=True) == (Details(chart="1"), [])


def test_collected_at() -> None:
    zone = ZoneInfo("America/New_York")
    assert labinfo.collected_at(Details(), zone) == ""
    assert labinfo.collected_at(Details(collected="2025-03-03"), zone) == "2025-03-03"
    at = Details(collected="2025-07-03", collected_time="07:50")
    assert labinfo.collected_at(at, zone) == "2025-07-03T07:50:00-04:00"
