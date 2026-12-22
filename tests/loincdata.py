"""A made-up LOINC table for the tests and the e2e run: never LOINC's own file.

``loinc-synthetic.csv`` holds hand-written rows in the shape of LOINC's Loinc.csv
(the columns the importer reads, values invented to exercise its rules). Every code
the importer's own tables use and that file lacks gets a plain generated row here,
so ``ha-importer check`` finds them all, as it would in LOINC's real table.

    python tests/loincdata.py OUT.csv
"""

from __future__ import annotations

import csv
import sys
from pathlib import Path

from ha_importer import loinc

HERE = Path(__file__).parent / "data"
ROWS = HERE / "loinc-synthetic.csv"


def write(out: Path) -> Path:
    """The hand-written rows plus generated ones, written to ``out``."""
    with ROWS.open(encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        header = list(reader.fieldnames or ())
        rows = list(reader)
    have = {r["LOINC_NUM"] for r in rows}
    for code, name in loinc._our_codes():
        if code in have:
            continue
        have.add(code)
        rows.append(
            dict.fromkeys(header, "")
            | {
                "LOINC_NUM": code,
                "COMPONENT": name,
                "PROPERTY": "MCnc",
                "TIME_ASPCT": "Pt",
                "SYSTEM": "Ser/Plas",
                "SCALE_TYP": "Qn",
                "CLASS": "CHEM",
                "VersionLastChanged": "9.1",
                "STATUS": "ACTIVE",
                "CLASSTYPE": "1",
                "LONG_COMMON_NAME": f"{name} (synthetic test row)",
                "COMMON_TEST_RANK": "0",
            }
        )
    with out.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, header, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
    return out


if __name__ == "__main__":
    print(write(Path(sys.argv[1])))
