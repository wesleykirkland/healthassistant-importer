"""Tidying Health Assistant's biomarker catalog: plan, review, apply.

Health Assistant adds a household biomarker for every test name it has not seen, named
as the lab printed it ("Na", "alb", "bili, tot") and in no category, and a biomarker
in no category is hard to find. The same test also ends up under two names when two
labs code it differently ("alb" 61151-7 by BCG dye, "Albumin" 1751-7). This module
works out what each LOINC-coded household biomarker should be, from LOINC's table
(ha_importer.loinc) and the rules in ha_importer.biomarkers, and changes only what
the person ticked:

- **rename** to a proper name, keeping the old one (and the lab's short forms) as
  aliases: Health Assistant links a future reading by name or alias, so no alias is
  ever dropped;
- **categorize** one that has no category;
- **merge** biomarkers that measure the same test into one: the target gets the
  duplicate's name and its readings' names as aliases, the duplicate is deleted
  (Health Assistant then leaves its readings unlinked), and its readings are linked
  to the target (``remap``, by the name each reading carries);
- **relink** readings Health Assistant holds with no biomarker to the one their code
  or name belongs to (what a merge interrupted halfway leaves);
- **code** a biomarker with no LOINC code whose name is exactly one of the
  importer's own tests (codes.TESTS): it gets that test's code, and is then named,
  filed and merged by it in the same plan.

System biomarkers (Health Assistant's own catalog) are never changed: that needs a
system admin. Biomarkers with no LOINC code are listed, and left alone.

:func:`plan` is pure: the catalog, the readings and the table in, the changes out.
:func:`apply` runs the ticked ones against Health Assistant, re-reading the catalog
first: a change whose biomarker no longer looks as planned is refused (re-plan), one
already done is skipped, so running it again after a failure finishes the job.
``ha-importer catalog plan`` / ``apply`` (ha_importer.__main__) drive both and keep
the plan in a TOML file the person can edit between the two.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime
from typing import Any

import httpx
from phr_sync.clients import HealthAssistant, SyncError

from ha_importer import biomarkers as rules
from ha_importer import codes, loinc, ranges, telemetry
from ha_importer.biomarkers import fold
from ha_importer.loinc import Term

KINDS = ("code", "rename", "categorize", "merge", "relink", "range")
OUTCOMES = ("done", "already", "stale", "failed", "mismatch", "skipped")
telemetry.redact.allow("change_kind", KINDS)
telemetry.redact.allow("change_outcome", OUTCOMES)
PAGE = 500
_LOINC_SYSTEMS = ("loinc", codes.LOINC)


# ---- what Health Assistant has ------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    """One catalog entry, as ``GET /biomarkers/`` lists it."""

    id: str
    name: str
    code: str = ""
    coding_system: str = ""
    aliases: tuple[str, ...] = ()
    value_type: str = "quantity"
    class_id: str = ""
    class_name: str = ""
    unit: str = ""
    tenant: bool = True
    # Its stratified ranges, as (low, high, text, unit id, sex); and whether it has a
    # global min/max.
    ranges: tuple[tuple[Any, ...], ...] = ()
    has_default: bool = False

    @property
    def has_range(self) -> bool:
        return bool(self.ranges) or self.has_default

    def coded(self, code: str) -> Row:
        """This entry with a LOINC code."""
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        return Row(**{**values, "code": code, "coding_system": "loinc"})

    @classmethod
    def of(cls, raw: dict[str, Any]) -> Row:
        return cls(
            id=str(raw.get("id") or ""),
            name=str(raw.get("name") or raw.get("slug") or ""),
            code=str(raw.get("code") or ""),
            coding_system=str(raw.get("coding_system") or "").lower(),
            aliases=tuple(str(a) for a in raw.get("aliases") or [] if a),
            value_type=str(raw.get("value_type") or "quantity").lower(),
            class_id=str(raw.get("class_concept_id") or ""),
            class_name=str(raw.get("class_concept_name") or raw.get("class_concept_slug") or ""),
            unit=str(raw.get("preferred_unit_symbol") or ""),
            tenant=raw.get("tenant_id") is not None,
            ranges=tuple(
                tuple(r.get(k) for k in ("low", "high", "text", "unit_id", "sex"))
                for r in raw.get("reference_ranges") or []
                if isinstance(r, dict)
            ),
            has_default=raw.get("reference_range_min") is not None
            or raw.get("reference_range_max") is not None,
        )

    @property
    def loinc(self) -> str:
        """Its LOINC code, or "" (a custom code, or none)."""
        if self.coding_system in _LOINC_SYSTEMS and loinc.check_digit_ok(self.code):
            return self.code
        return ""

    def shown(self) -> str:
        if self.loinc:
            return f"{self.name} (LOINC {self.loinc})"
        return f"{self.name} (code {self.code})" if self.code else self.name


def _text(o: dict[str, Any]) -> str:
    """A reading's name as stored: Health Assistant's remap compares it whole."""
    return str((o.get("code") or {}).get("text") or "")


def _reading_loinc(o: dict[str, Any]) -> str:
    for coding in (o.get("code") or {}).get("coding") or []:
        if isinstance(coding, dict) and "loinc.org" in str(coding.get("system") or ""):
            return str(coding.get("code") or "")
    return ""


def _unit(o: dict[str, Any]) -> str:
    """A reading's unit as its UCUM code (spellings compared as the same unit)."""
    return ranges.unit_code(o.get("value_quantity") or {})


def _date(o: dict[str, Any]) -> str:
    return str(o.get("effective_datetime") or "")[:10]


@dataclass
class Readings:
    """What the household's readings say about the catalog. ``counted`` is False when
    they could not be read: counts are then unknown (-1)."""

    counted: bool = True
    count: Counter[str] = field(default_factory=Counter)
    texts: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    units: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    unlinked: list[dict[str, Any]] = field(default_factory=list)
    nameless: Counter[str] = field(default_factory=Counter)  # no name: cannot be relinked
    # Each biomarker's readings that printed a range: (date, range), newest first.
    printed: dict[str, list[tuple[str, ranges.Printed]]] = field(
        default_factory=lambda: defaultdict(list)
    )

    @classmethod
    def of(cls, observations: Iterable[dict[str, Any]] | None) -> Readings:
        if observations is None:
            return cls(counted=False)
        out = cls()
        for o in observations:
            bid = str(o.get("biomarker_id") or "")
            if not bid:
                out.unlinked.append(o)
                continue
            out.count[bid] += 1
            if _text(o).strip():
                out.texts[bid].add(_text(o))
            else:
                out.nameless[bid] += 1
            if _unit(o):
                out.units[bid].add(_unit(o))
            printed = ranges.of_observation(o)
            if printed is not None:
                out.printed[bid].append((_date(o), printed))
        for found in out.printed.values():
            found.sort(key=lambda dated: dated[0], reverse=True)
        return out

    def of_row(self, bid: str) -> int:
        return self.count[bid] if self.counted else -1


# ---- the plan -------------------------------------------------------------------------------


@dataclass
class Change:
    """One proposed change. ``apply`` is the person's tick. The ``expect_*`` fields
    are what the biomarker looked like when planned: apply refuses a change whose
    biomarker has changed since (the plan is stale)."""

    id: str
    kind: str
    apply: bool
    biomarker: str  # its id (the duplicate, for a merge)
    before: str
    after: str
    why: str
    readings: int = -1  # readings affected; -1 when they could not be counted
    category: str = ""  # the category it ends up in, by name
    warnings: list[str] = field(default_factory=list)
    expect_name: str = ""
    expect_code: str = ""
    name: str = ""  # rename: the new name
    aliases: list[str] = field(default_factory=list)  # rename / merge: aliases to add
    category_slug: str = ""
    category_id: str = ""
    code: str = ""  # code: the LOINC code to set
    target: str = ""  # merge / relink: the biomarker readings go to
    texts: list[str] = field(default_factory=list)  # merge / relink: names to relink by
    # range: the row to add (see ha_importer.ranges)
    low: float | None = None
    high: float | None = None
    range_text: str = ""
    unit: str = ""
    unit_id: str = ""
    sex: str = ""

    def printed(self) -> ranges.Printed:
        code = ranges.ucum_of(self.unit)
        return ranges.Printed(self.low, self.high, self.range_text, self.unit, code, self.sex)


@dataclass
class Plan:
    changes: list[Change]
    # Household biomarkers left as they are, by why: {reason: [names]}.
    left_alone: dict[str, list[str]] = field(default_factory=dict)
    fingerprint: str = ""
    loinc: str = ""
    counted: bool = True
    created: str = ""


def fingerprint(rows: Iterable[Row]) -> str:
    """A digest of the household catalog, to tell whether it changed since a plan."""
    body = sorted((r.id, r.name, r.code, sorted(r.aliases), r.class_id) for r in rows if r.tenant)
    return hashlib.sha256(json.dumps(body).encode()).hexdigest()[:16]


@dataclass
class _Planner:
    rows: list[Row]
    readings: Readings
    table: Any  # loinc.Table (anything with get(code) -> Term | None)
    concepts: dict[str, str]  # category slug -> concept id
    units: dict[str, str] = field(default_factory=dict)  # unit symbol (lower) -> id
    # Signed in as a system admin: Health Assistant's own biomarkers can be merged into.
    system_admin: bool = False
    changes: list[Change] = field(default_factory=list)
    left: dict[str, list[str]] = field(default_factory=lambda: defaultdict(list))
    terms: dict[str, Term] = field(default_factory=dict)
    merged_away: set[str] = field(default_factory=set)
    unfit: set[str] = field(default_factory=set)  # named as a test, in other units
    uncoded: dict[str, Row] = field(default_factory=dict)  # coded in this plan: as it was
    # A merge target's name: its group's plain test, not its own method's ("Albumin",
    # not "Albumin (BCG)", when the method-less albumin merges into it).
    group_names: dict[str, str] = field(default_factory=dict)

    def run(self) -> None:
        # A household biomarker named as one of the importer's tests is first given
        # that test's code, then planned with it like the others.
        self.rows = [self._coded(r) for r in self.rows]
        tenant = [r for r in self.rows if r.tenant]
        for row in self.rows:
            term = self.table.get(row.loinc) if row.loinc else None
            if term is not None:
                self.terms[row.id] = term
        for row in tenant:
            if row.id not in self.terms:
                self._leave(row)
        self._merges()
        self._moot_codes()
        kept = [r for r in tenant if r.id in self.terms and r.id not in self.merged_away]
        # A biomarker merged away gives up its name (the target may take it).
        remaining = [r for r in self.rows if r.id not in self.merged_away]
        for row, name in _final_names(kept, remaining, self.terms, self.group_names).items():
            self._rename(row, name)
        for row in kept:
            self._categorize(row)
        self._relinks()
        for row in tenant:
            if row.id not in self.merged_away:
                self._range(row)
        self._after_codes()

    def _moot_codes(self) -> None:
        """A biomarker coded by name only to be merged away needs no code: its merge
        is planned against it as it is, with the code's doubts as its own."""
        for code in [c for c in self.changes if c.kind == "code"]:
            if code.biomarker not in self.merged_away:
                continue
            self.changes.remove(code)
            for merge in (c for c in self.changes if c.biomarker == code.biomarker):
                merge.expect_code = code.expect_code
                merge.why = f"{code.why}; {merge.why}"
                merge.warnings = [*code.warnings, *merge.warnings]
                merge.apply = merge.apply and code.apply

    def _after_codes(self) -> None:
        """A change planned with a code the biomarker gets in this plan is stale
        without it: unticked with its code change."""
        unticked = {c.biomarker for c in self.changes if c.kind == "code" and not c.apply}
        for c in self.changes:
            if c.kind not in ("code", "range") and c.biomarker in unticked:
                c.apply = False
                c.warnings.append("planned with the code above, which is not ticked: tick both")

    # -- coding by the importer's own names, and what is left alone

    def _coded(self, row: Row) -> Row:
        """A household biomarker with no code at all (Health Assistant's own, made from
        a reading) named exactly as one of the importer's tests (codes.TESTS: its name
        or one of the names it is read by) gets that test's code, when its readings'
        units are ones the test is reported in. Never by a LOINC name: LOINC has
        dozens of "Hemoglobin" codes; the importer's table says which one is meant."""
        if row.code or not row.tenant:
            return row
        found = _curated_match(row)
        term = self.table.get(found[0].loinc) if found else None
        if found is None or term is None:
            return row
        test, matched, on_name = found
        allowed = {codes.UNITS[u].ucum for u in test.units}
        off = sorted(u for u in self.readings.units[row.id] if allowed and u not in allowed)
        if off:
            self.left[
                "named as one of the importer's tests, but its readings' units are not "
                "ones that test is reported in: left alone"
            ].append(f"{row.name} (\u201c{test.display}\u201d; {', '.join(off)})")
            self.unfit.add(row.id)
            return row
        how = "name" if on_name else "alias"
        warnings = [] if on_name else ["matched by one of its aliases only"]
        system = [r.shown() for r in self.rows if not r.tenant and r.loinc == test.loinc]
        if system and not self.system_admin:
            warnings.append(
                f"Health Assistant's own {', '.join(system)} has this code: coded, this one "
                "would take the readings that go there now (Health Assistant looks for the "
                "household's first), and only a system admin can merge the two"
            )
        if not self.readings.counted:
            warnings.append("its readings could not be read: their units are not checked")
        self.changes.append(
            Change(
                id=f"code:{row.id}",
                kind="code",
                apply=not warnings,
                biomarker=row.id,
                before=f"{row.shown()}: no LOINC code",
                after=f"{row.name} (LOINC {test.loinc})",
                why=f"its {how} \u201c{matched}\u201d is the importer's test "
                f"\u201c{test.display}\u201d: LOINC {test.loinc}, {term.name}",
                readings=self.readings.of_row(row.id),
                category=row.class_name,
                warnings=warnings,
                expect_name=row.name,
                expect_code=row.code,
                code=test.loinc or "",
            )
        )
        self.uncoded[row.id] = row
        return row.coded(test.loinc or "")

    def _leave(self, row: Row) -> None:
        if row.id in self.unfit:
            return
        if row.loinc:
            self.left["LOINC code not in LOINC's table: left alone"].append(row.shown())
            return
        if row.code:
            self.left["a code of its own, not LOINC: left alone"].append(row.shown())
            return
        has = "with readings" if self.readings.of_row(row.id) else "with no readings"
        self.left[f"no LOINC code and no curated match, {has}: left alone"].append(row.shown())

    # -- merges

    def _merges(self) -> None:
        groups: dict[rules.Key, list[Row]] = defaultdict(list)
        for row in self.rows:
            if row.id in self.terms:
                groups[rules.same_test_key(self.terms[row.id], row.value_type)].append(row)
        for group in groups.values():
            for cluster in self._same_method(group):
                if len(cluster) > 1 and any(r.tenant for r in cluster):
                    self._merge_group(cluster)

    def _same_method(self, group: list[Row]) -> list[list[Row]]:
        """Split one analyte's biomarkers by LOINC method: a method can be the whole
        difference (an aerobic and an anaerobic culture, eGFR from creatinine or from
        cystatin C, a measured and a calculated body surface), so only the same method
        merges. One exception: the method-less code joins a single chemistry assay's
        (albumin, and albumin by bromocresol green), and nothing else."""
        by_method: dict[str, list[Row]] = defaultdict(list)
        for row in group:
            by_method[self.terms[row.id].method].append(row)
        plain = by_method.pop("", [])
        clusters = list(by_method.values())
        if plain and len(clusters) == 1 and all(self._assay(r) for r in clusters[0]):
            clusters[0] = plain + clusters[0]
        elif plain:
            clusters.append(plain)
        return clusters

    def _assay(self, row: Row) -> bool:
        """A chemistry test whose method is how the lab measured it, not a formula."""
        term = self.terms[row.id]
        return term.klass == "CHEM" and not _formula(term)

    def _target(self, group: list[Row]) -> Row:
        """The household biomarker the others merge into: the one with the most
        readings, else the importer's own test, else LOINC's most common code."""

        def rank(r: Row) -> tuple[Any, ...]:
            term = self.terms[r.id]
            return (
                -max(self.readings.of_row(r.id), 0),
                not rules.is_curated(r.loinc),
                term.rank == 0,
                term.rank,
                fold(r.name),
                r.id,
            )

        return min(group, key=rank)

    def _merge_group(self, group: list[Row]) -> None:
        """Household biomarkers of one test merge into one of them, or into Health
        Assistant's own biomarker of the test when signed in as a system admin (it
        lets only one relink readings to a system biomarker)."""
        tenant = [r for r in group if r.tenant]
        system = [r for r in group if not r.tenant]
        if system and not self.system_admin:
            names = ", ".join(r.shown() for r in tenant)
            twins = ", ".join(r.shown() for r in system)
            self.left[
                "the same test as Health Assistant's own biomarker; only a system admin "
                "can merge into that: kept apart"
            ].append(f"{names} (system: {twins})")
        if system and self.system_admin:
            target = self._target(system)
        elif len(tenant) > 1:
            target = self._target(tenant)
        else:
            return
        plain = [r for r in group if not self.terms[r.id].method]
        if plain and self.terms[target.id].method:
            self.group_names[target.id] = rules.good_name(self.terms[self._target(plain).id])
        for dup in tenant:
            if dup is not target:
                self.merged_away.add(dup.id)
                self.changes.append(self._merge(dup, target))

    def _merge(self, dup: Row, target: Row) -> Change:
        t_term, d_term = self.terms[target.id], self.terms[dup.id]
        units = self.readings.units[dup.id] | self.readings.units[target.id]
        units |= {u for u in (ranges.ucum_of(dup.unit), ranges.ucum_of(target.unit)) if u}
        same_units = len(units) <= 1
        renamed = rules.analyte(d_term.component) != fold(d_term.component) or rules.analyte(
            t_term.component
        ) != fold(t_term.component)
        warnings = []
        if not same_units:
            warnings.append(f"units differ: {', '.join(sorted(units))}")
        if self.readings.nameless[dup.id]:
            warnings.append(
                f"{self.readings.nameless[dup.id]} of its readings have no name: Health "
                "Assistant can relink a reading only by its name, so they would be left "
                "with no biomarker"
            )
        if renamed:
            warnings.append(f"LOINC names these apart: {d_term.component} / {t_term.component}")
        texts = sorted(self.readings.texts[dup.id], key=fold)
        return Change(
            id=f"merge:{dup.id}",
            kind="merge",
            apply=not warnings,
            biomarker=dup.id,
            before=dup.shown(),
            after=f"merged into {target.shown()}",
            why=_same_test_why(d_term, t_term),
            readings=self.readings.of_row(dup.id),
            category=target.class_name,
            warnings=warnings,
            expect_name=dup.name,
            expect_code=dup.code,
            aliases=rules.merged_aliases([], [dup.name, *dup.aliases, *texts], target.name),
            target=target.id,
            texts=texts,
        )

    # -- renames and categories

    def _rename(self, row: Row, name: str) -> None:
        if name == row.name:
            return
        term = self.terms[row.id]
        self.changes.append(
            Change(
                id=f"rename:{row.id}",
                kind="rename",
                apply=True,
                biomarker=row.id,
                before=row.shown(),
                after=f"{name} (LOINC {row.loinc})",
                why=f"LOINC {row.loinc} is {term.name}",
                readings=self.readings.of_row(row.id),
                category=row.class_name,
                expect_name=row.name,
                expect_code=row.code,
                name=name,
                aliases=rules.merged_aliases([], [row.name, *rules.short_forms(term)], name),
            )
        )

    def _categorize(self, row: Row) -> None:
        if row.class_id:
            return
        found = rules.category(self.terms[row.id])
        if found is None:
            self.left["no category rule for its LOINC class: left uncategorized"].append(
                row.shown()
            )
            return
        slug, why = found
        name = rules.CATEGORIES[slug]
        self.changes.append(
            Change(
                id=f"categorize:{row.id}",
                kind="categorize",
                apply=True,
                biomarker=row.id,
                before=f"{row.shown()}: no category",
                after=f"{row.shown()}: {name}",
                why=why,
                readings=self.readings.of_row(row.id),
                category=name,
                expect_name=row.name,
                expect_code=row.code,
                category_slug=slug,
                category_id=self.concepts.get(slug, ""),
            )
        )

    # -- reference ranges

    def _range(self, row: Row) -> None:
        """One range row for a household biomarker that has none at all, from what its
        readings printed: the newest printed range among readings in the unit most of
        them were printed in (see ha_importer.ranges)."""
        dated = self.readings.printed[row.id]
        if row.has_range or row.value_type != "quantity" or not dated:
            return
        by_unit = Counter(p.ucum or p.unit for _, p in dated)
        unit = by_unit.most_common(1)[0][0]
        in_unit = [(day, p) for day, p in dated if (p.ucum or p.unit) == unit]
        day, chosen = in_unit[0]
        was = self.uncoded.get(row.id, row)  # applied first: as it is now
        unit_id = ranges.unit_id(chosen, self.units)
        if not chosen.unit and self.readings.units[row.id]:
            self.left["readings print a range with no unit, but others have one: no range"].append(
                row.shown()
            )
            return
        agree = sum(1 for _, p in in_unit if p.same() == chosen.same())
        others = len(dated) - len(in_unit)
        why = f"printed on its reading of {day or 'an undated day'}; {agree} of {len(in_unit)}"
        why += f" readings in {chosen.unit or 'no unit'} printed it"
        if others:
            why += f" ({others} in other units not counted)"
        if not chosen.unit:
            why += "; with no unit, as none of its readings has one"
        elif not unit_id:
            why += f"; adds the unit \u201c{chosen.unit}\u201d to Health Assistant"
        warnings = (
            []
            if agree == len(in_unit)
            else [f"{len(in_unit) - agree} of its readings printed another range"]
        )
        self.changes.append(
            Change(
                id=f"range:{row.id}",
                kind="range",
                apply=not warnings,
                biomarker=row.id,
                before=f"{was.shown()}: no reference range",
                after=f"{was.shown()}: range {chosen.shown()}",
                why=why,
                readings=len(in_unit),
                category=row.class_name,
                warnings=warnings,
                expect_name=was.name,
                expect_code=was.code,
                low=chosen.low,
                high=chosen.high,
                range_text="" if chosen.bounds else chosen.text,
                unit=chosen.unit,
                unit_id=unit_id,
                sex=chosen.sex,
            )
        )

    # -- readings with no biomarker

    def _relinks(self) -> None:
        by_text: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for o in self.readings.unlinked:
            if _text(o).strip():
                by_text[fold(_text(o))].append(o)
        # Only household biomarkers: Health Assistant refuses a remap into a system one.
        live = [r for r in self.rows if r.tenant and r.id not in self.merged_away]
        for group in by_text.values():
            target = self._relink_target(group, live)
            text = _text(group[0])
            if target is None:
                self.left["readings with no biomarker, none to link them to"].append(text)
                continue
            misfit = [o for o in group if _misfit(target.value_type, o)]
            if misfit:
                self.left["readings with no biomarker whose values do not fit one"].append(text)
                continue
            self.changes.append(
                Change(
                    id=f"relink:{target.id}:{fold(text)}",
                    kind="relink",
                    apply=True,
                    biomarker=target.id,
                    before=f"{len(group)} readings named \u201c{text}\u201d with no biomarker",
                    after=f"linked to {target.shown()}",
                    why="their LOINC code or name belongs to it",
                    readings=len(group),
                    category=target.class_name,
                    target=target.id,
                    texts=[text],
                )
            )

    def _relink_target(self, group: list[dict[str, Any]], live: list[Row]) -> Row | None:
        ordered = sorted(live, key=lambda r: r.id)
        code = next((c for o in group if (c := _reading_loinc(o))), "")
        text = fold(_text(group[0]))
        tiers: list[Callable[[Row], bool]] = [
            lambda r: bool(code) and r.code == code,
            lambda r: fold(r.name) == text,
            lambda r: text in {fold(a) for a in r.aliases},
        ]
        found = next((r for tier in tiers for r in ordered if tier(r)), None)
        if found is not None or not code:
            return found
        term = self.table.get(code)
        if term is None:
            return None
        key = rules.same_test_key(term, "quantity" if _quantity(group[0]) else "")
        same = [r for r in live if r.id in self.terms]
        same = [r for r in same if rules.same_test_key(self.terms[r.id], r.value_type) == key]
        return self._target(same) if same else None


def _curated_match(row: Row) -> tuple[codes.Test, str, bool] | None:
    """The importer's test a biomarker is named as: (test, the name that matched,
    whether it was the biomarker's own name rather than one of its aliases). Exact,
    by any of the test's names (case, spacing and trailing punctuation aside), never
    by a close spelling as a printed report is read."""
    for name, on_name in ((row.name, True), *((a, False) for a in row.aliases)):
        test = _CURATED.get(codes.norm_name(name))
        if test is not None and test.loinc:
            return test, name, on_name
    return None


_CURATED: dict[str, codes.Test] = {}
for _test in codes.TESTS:
    for _name in (_test.key, _test.display, *_test.aliases):
        _CURATED.setdefault(codes.norm_name(_name), _test)


def _quantity(o: dict[str, Any]) -> bool:
    return o.get("value_quantity") is not None


def _misfit(value_type: str, o: dict[str, Any]) -> bool:
    """A reading whose value does not fit the biomarker's kind (Health Assistant would
    not link it, and must not be made to)."""
    coded = o.get("value_codeable_concept") is not None
    if value_type == "quantity":
        return coded and not _quantity(o)
    return _quantity(o) or o.get("value_string") is not None


def _wanted(body: dict[str, Any]) -> tuple[Any, ...]:
    """A range row as Row.ranges holds it."""
    return tuple(body.get(k) for k in ("low", "high", "text", "unit_id", "sex"))


def _formula(term: Term) -> bool:
    return any(w in term.method.lower() for w in ("formula", "calculated", "estimated"))


def _same_test_why(dup: Term, target: Term) -> str:
    parts = f"{dup.component}, {dup.property}, {dup.system}, {dup.scale}"
    why = f"the same test in LOINC ({parts})"
    if dup.method != target.method:
        methods = f"{dup.method or 'no method'} vs {target.method or 'no method'}"
        why += f"; only the method differs ({methods})"
    return why


def _final_names(
    kept: list[Row],
    rows: list[Row],
    terms: dict[str, Term],
    group_names: dict[str, str] | None = None,
) -> dict[Row, str]:
    """The name each kept household biomarker should have, made distinct from every
    other biomarker's (a system one, or another household one): two "Sodium"s, one
    on serum and one on blood, become "Sodium" and "Sodium (blood)". A merge target
    takes its group's plain name (``group_names``)."""
    names = group_names or {}
    wanted = {
        r: names.get(r.id)
        or (rules.good_name(terms[r.id]) if rules.renamable(terms[r.id]) else r.name)
        for r in kept
    }
    taken: dict[str, str] = {fold(r.name): r.id for r in rows if not r.tenant}
    for r in rows:
        if r.tenant and r not in wanted:
            taken.setdefault(fold(r.name), r.id)
    # Curated and common tests keep the plain name; the rest are qualified on a clash.
    order = sorted(
        kept,
        key=lambda r: (
            not rules.is_curated(r.loinc),
            terms[r.id].rank == 0,
            terms[r.id].rank,
            r.id,
        ),
    )
    out: dict[Row, str] = {}
    for r in order:
        qualifier = rules.qualifier(terms[r.id])
        candidates = [wanted[r], *([f"{wanted[r]} ({qualifier})"] if qualifier else [])]
        # Nothing distinct: it keeps its own name (distinct already, or not ours to fix).
        name = next((c for c in candidates if taken.get(fold(c), r.id) == r.id), r.name)
        taken[fold(name)] = r.id
        out[r] = name
    return out


def plan(
    catalog: list[dict[str, Any]],
    observations: list[dict[str, Any]] | None,
    table: Any,
    concepts: dict[str, str] | None = None,
    units: dict[str, str] | None = None,
    system_admin: bool = False,
) -> Plan:
    """The changes that would tidy ``catalog`` (``GET /biomarkers/``), given the
    household's readings (``None``: they could not be read), LOINC's table, the
    category concepts' ids and Health Assistant's units (symbol -> id)."""
    rows = [Row.of(b) for b in catalog if isinstance(b, dict) and b.get("id")]
    planner = _Planner(
        rows, Readings.of(observations), table, concepts or {}, units or {}, system_admin
    )
    with telemetry.span("catalog plan") as current:
        planner.run()
        kinds = Counter(c.kind for c in planner.changes)
        current.set_attributes(
            {
                "ha_importer.biomarkers": sum(1 for r in rows if r.tenant),
                "ha_importer.readings_counted": observations is not None,
                **telemetry.counts("change", {k: kinds[k] for k in KINDS}),
            }
        )
    order = {k: i for i, k in enumerate(KINDS)}
    return Plan(
        changes=sorted(planner.changes, key=lambda c: (order[c.kind], fold(c.before))),
        left_alone={k: sorted(v, key=fold) for k, v in sorted(planner.left.items())},
        fingerprint=fingerprint(rows),
        loinc=getattr(table, "label", ""),
        counted=observations is not None,
        created=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )


# ---- Health Assistant's API -----------------------------------------------------------------


class Refused(SyncError):
    """Health Assistant answered with an HTTP error."""

    def __init__(self, what: str, status: int) -> None:
        super().__init__(f"Health Assistant {what}: HTTP {status}")
        self.status = status


def _ok(r: Any, what: str) -> Any:
    if r.status_code >= 400:
        raise Refused(what, r.status_code)
    return r.json() if r.content else {}


def _write(ha: HealthAssistant, method: str, url: str, what: str, body: Any = None) -> Any:
    """A catalog write, on a connection of its own. Health Assistant 0.17.1 answers a
    write it fails on with a 500 and then drops the connection (the error escapes
    to its server), so a kept-alive connection would fail the next request too,
    the import itself included."""
    try:
        r = ha.http.request(method, url, json=body, headers={"Connection": "close"})
    except httpx.HTTPError as exc:
        raise SyncError(f"Health Assistant {what}: {type(exc).__name__}") from None
    return r if what == "" else _ok(r, what)


def read_catalog(ha: HealthAssistant) -> list[dict[str, Any]]:
    data = _ok(ha.http.get("/api/v1/biomarkers/"), "biomarkers")
    return [b for b in data if isinstance(b, dict)] if isinstance(data, list) else []


def read_concepts(ha: HealthAssistant) -> dict[str, str]:
    """Category slug -> concept id. By id, not slug: Health Assistant resolves a
    biomarker's ``class_concept_slug`` only among biomarker-class concepts, which
    "urine-laboratory" and "laboratory-tests" are not."""
    params = {"kind": "examination_category", "limit": 2000}
    data = _ok(ha.http.get("/api/v1/concepts", params=params), "concepts")
    rows = data if isinstance(data, list) else []
    return {
        str(c["slug"]): str(c["id"])
        for c in rows
        if isinstance(c, dict) and c.get("slug") in rules.CATEGORIES and c.get("id")
    }


def is_system_admin(ha: HealthAssistant) -> bool:
    """Whether the account is a system admin (Health Assistant's ``/users/me``)."""
    me = _ok(ha.http.get("/api/v1/users/me"), "account")
    return isinstance(me, dict) and str(me.get("role") or "").upper() == "SYSTEM_ADMIN"


def read_units(ha: HealthAssistant) -> dict[str, str]:
    """Health Assistant's units: symbol (lower case) -> id."""
    return ranges.unit_ids(_ok(ha.http.get("/api/v1/biomarkers/units"), "units"))


def ensure_unit(ha: HealthAssistant, units: dict[str, str], p: ranges.Printed) -> str:
    """Health Assistant's id for the unit ``p`` was printed in, the unit added to it
    first when it has none (``units``, symbol -> id, gains it). Health Assistant
    0.17.1 refuses to add one (as it refuses a biomarker: Refused)."""
    found = ranges.unit_id(p, units)
    if found:
        return found
    body = ranges.new_unit(p)
    assert body is not None, "a range printed with no unit needs none"
    made = _write(
        ha, "POST", "/api/v1/biomarkers/units", f"unit \u201c{body['symbol']}\u201d", body
    )
    units[str(made.get("symbol") or body["symbol"]).lower()] = str(made["id"])
    return str(made["id"])


def add_range(ha: HealthAssistant, bid: str, body: dict[str, Any]) -> dict[str, Any]:
    url = f"/api/v1/biomarkers/{bid}/reference-ranges"
    return _write(ha, "POST", url, "reference range", body)


def read_observations(ha: HealthAssistant) -> list[dict[str, Any]]:
    """Every reading in the household (a Manager sees them all without a chart)."""
    out: list[dict[str, Any]] = []
    while True:
        params = {"limit": PAGE, "offset": len(out)}
        data = _ok(ha.http.get("/api/v1/observations", params=params), "observations")
        page = data.get("items") if isinstance(data, dict) else data
        page = [o for o in page or [] if isinstance(o, dict)]
        out.extend(page)
        if len(page) < PAGE:
            return out


def like_escaped(text: str) -> str:
    """``text`` for Health Assistant's remap, which compares by SQL ILIKE: ``%`` and
    ``_`` would be wildcards (relinking readings of other names)."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def patch(ha: HealthAssistant, bid: str, body: dict[str, Any]) -> dict[str, Any]:
    return _write(ha, "PATCH", f"/api/v1/biomarkers/{bid}", "biomarker update", body)


def _remap(ha: HealthAssistant, bid: str, text: str) -> int:
    body = {"source_name": like_escaped(text)}
    data = _write(ha, "POST", f"/api/v1/biomarkers/{bid}/remap", "remap", body)
    return int(data.get("observations_remapped") or 0)


def create(ha: HealthAssistant, body: dict[str, Any]) -> dict[str, Any]:
    return _write(ha, "POST", "/api/v1/biomarkers/", "biomarker create", body)


def category_body(slug: str, concept_id: str) -> dict[str, str]:
    return {"class_concept_id": concept_id} if concept_id else {"class_concept_slug": slug}


# ---- applying ---------------------------------------------------------------------------------


@dataclass
class Result:
    change: Change
    outcome: str  # one of OUTCOMES
    detail: str = ""


@dataclass
class _Applier:
    ha: HealthAssistant
    rows: dict[str, Row]
    raw: dict[str, dict[str, Any]]
    deleted: set[str] = field(default_factory=set)
    units: dict[str, str] = field(default_factory=dict)  # symbol (lower) -> id

    def run(self, change: Change) -> Result:
        try:
            return getattr(self, f"_{change.kind}")(change)
        except SyncError as exc:
            return Result(change, "failed", str(exc))

    def _row(self, bid: str) -> Row | None:
        return None if bid in self.deleted else self.rows.get(bid)

    def _store(self, data: dict[str, Any]) -> Row:
        row = Row.of(data)
        self.rows[row.id], self.raw[row.id] = row, data
        return row

    def _stale(self, change: Change, row: Row | None) -> Result | None:
        if row is None:
            return Result(change, "stale", "the biomarker is gone: plan again")
        if (row.name, row.code) != (change.expect_name, change.expect_code):
            return Result(change, "stale", f"it is now {row.shown()}: plan again")
        return None

    def _code(self, change: Change) -> Result:
        row = self._row(change.biomarker)
        if row is not None and row.loinc == change.code:
            return Result(change, "already")
        stale = self._stale(change, row)
        if stale:
            return stale
        assert row is not None
        self._store(patch(self.ha, row.id, {"coding_system": "loinc", "code": change.code}))
        return Result(change, "done")

    def _rename(self, change: Change) -> Result:
        row = self._row(change.biomarker)
        if row is not None and row.name == change.name:
            if rules.merged_aliases(list(row.aliases), change.aliases, row.name) == list(
                row.aliases
            ):
                return Result(change, "already")
        elif (stale := self._stale(change, row)) is not None:
            return stale
        assert row is not None
        aliases = rules.merged_aliases(list(row.aliases), change.aliases, change.name)
        self._store(patch(self.ha, row.id, {"name": change.name, "aliases": aliases}))
        return Result(change, "done")

    def _categorize(self, change: Change) -> Result:
        row = self._row(change.biomarker)
        if row is None or row.code != change.expect_code:
            return Result(change, "stale", "the biomarker is gone or recoded: plan again")
        if row.class_id and row.class_id == change.category_id:
            return Result(change, "already")
        if row.class_id:
            return Result(change, "stale", f"it is now in {row.class_name or 'a category'}")
        body = category_body(change.category_slug, change.category_id)
        self._store(patch(self.ha, row.id, body))
        return Result(change, "done")

    def _merge(self, change: Change) -> Result:
        target = self._row(change.target)
        if target is None:
            return Result(change, "stale", "the target biomarker is gone: plan again")
        dup = self._row(change.biomarker)
        if dup is not None and (stale := self._stale(change, dup)) is not None:
            return stale
        # Aliases first: once the duplicate is gone, its readings' names lead here.
        add = [*change.aliases, *(dup.aliases if dup else ())]
        aliases = rules.merged_aliases(list(target.aliases), add, target.name)
        if aliases != list(target.aliases):
            self._store(patch(self.ha, target.id, {"aliases": aliases}))
        # Into a system biomarker: relink first, which Health Assistant refuses unless
        # signed in as a system admin, so a refusal leaves the duplicate (and its
        # readings) as it was rather than deleted with nowhere to relink them.
        before = (
            sum(_remap(self.ha, target.id, t) for t in change.texts) if not target.tenant else 0
        )
        if dup is not None:
            r = _write(self.ha, "DELETE", f"/api/v1/biomarkers/{dup.id}", "")
            if r.status_code != 404:
                _ok(r, "biomarker delete")
            self.deleted.add(dup.id)
        # Its readings, unlinked by the delete, go to the target by name. Once it is
        # gone (an earlier run), whatever is left of them is relinked.
        deleted = dup is not None
        return self._relinked(
            change,
            expected=max(change.readings, 0) if deleted else 0,
            deleted=deleted,
            moved=before,
        )

    def _range(self, change: Change) -> Result:
        """The range, in its unit (added to Health Assistant first when it has none:
        planned with no unit id)."""
        row = self._row(change.biomarker)
        printed = change.printed()
        unit_id = change.unit_id or ranges.unit_id(printed, self.units)
        known = bool(unit_id) or not printed.unit  # no unit printed: a row with none
        if row is not None and known and _wanted(printed.body(unit_id)) in row.ranges:
            return Result(change, "already")  # before the stale check: coded since
        stale = self._stale(change, row)
        if stale:
            return stale
        assert row is not None
        if row.has_range:
            return Result(change, "stale", "it has a range now: plan again")
        body = printed.body(unit_id if known else ensure_unit(self.ha, self.units, printed))
        add_range(self.ha, row.id, body)
        self.rows[row.id] = replace(row, ranges=(*row.ranges, _wanted(body)))
        return Result(change, "done")

    def _relink(self, change: Change) -> Result:
        if self._row(change.target) is None:
            return Result(change, "stale", "the biomarker is gone: plan again")
        return self._relinked(change, expected=0)

    def _relinked(
        self, change: Change, *, expected: int, deleted: bool = False, moved: int = 0
    ) -> Result:
        """Remap moves every unlinked reading of a name, so none moved (and nothing
        ``deleted``) means none was left: done before. Fewer than the duplicate had
        means some are still loose. ``moved``: relinked already, before a delete."""
        moved += sum(_remap(self.ha, change.target, t) for t in change.texts)
        if moved < expected:
            return Result(
                change, "mismatch", f"{moved} of {expected} readings relinked: run apply again"
            )
        if not moved and not deleted:
            return Result(change, "already")
        return Result(change, "done", f"{moved} readings relinked")


def check_unlinked(ha: HealthAssistant, results: list[Result]) -> int:
    """How many readings named as the merged or relinked ones are still unlinked."""
    texts = {
        fold(t) for r in results if r.change.kind in ("merge", "relink") for t in r.change.texts
    }
    if not texts:
        return 0
    return sum(
        1 for o in read_observations(ha) if not o.get("biomarker_id") and fold(_text(o)) in texts
    )


def apply(ha: HealthAssistant, changes: list[Change]) -> list[Result]:
    """Run ``changes`` (the ticked ones) in order: ranges, codes, merges and relinks
    (which move readings), then renames and categories. Each is checked against the catalog
    as it is now (see the module docstring)."""
    with telemetry.span("catalog apply", **{"ha_importer.changes": len(changes)}) as current:
        raw = {str(b["id"]): b for b in read_catalog(ha) if b.get("id")}
        unitless = any(c.kind == "range" and c.unit and not c.unit_id for c in changes)
        units = read_units(ha) if unitless else {}
        applier = _Applier(ha, {k: Row.of(v) for k, v in raw.items()}, raw, units=units)
        # A range first, on the biomarker as planned: it needs none of the others (and
        # Health Assistant 0.17.1 takes a range where it refuses a code or a name).
        order = {"range": 0, "code": 1, "merge": 2, "relink": 3, "rename": 4, "categorize": 5}
        results = []
        for change in sorted(changes, key=lambda c: order[c.kind]):
            with telemetry.span(
                "catalog change", **{"ha_importer.change_kind": change.kind}
            ) as span:
                result = applier.run(change)
                span.set_attribute("ha_importer.change_outcome", result.outcome)
                if result.outcome in ("failed", "mismatch"):
                    telemetry.fail(span)
            results.append(result)
        outcomes = Counter(r.outcome for r in results)
        current.set_attributes(telemetry.counts("outcome", {k: outcomes[k] for k in OUTCOMES}))
    return results


# ---- the plan file ----------------------------------------------------------------------------

_HEADER = """\
# Biomarker catalog plan, written by `ha-importer catalog plan`.
# Set `apply` to true or false on each change, then run `ha-importer catalog apply`.
# Nothing in Health Assistant changes until then. Plan again if the catalog changed.
"""


def _toml(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(str(value), ensure_ascii=False)


# The planner's rules, as a plan file records them: apply refuses a plan made by other
# rules (2: a merge only within one LOINC method; ranges add the unit they need. 3: a
# range in text that spells bounds is read as them; LOINC names only for lab tests).
PLANNER = 3


def dumps(p: Plan, ha_url: str) -> str:
    """The plan as TOML: one ``[[change]]`` per change, the left-alone lists after."""
    lines = [_HEADER]
    meta = {
        "planner": PLANNER,
        "ha_url": ha_url,
        "created": p.created,
        "fingerprint": p.fingerprint,
        "loinc": p.loinc,
        "readings_counted": p.counted,
    }
    lines += [f"{k} = {_toml(v)}" for k, v in meta.items()]
    for change in p.changes:
        lines += ["", "[[change]]"]
        fields_ = asdict(change).items()
        lines += [f"{k} = {_toml(v)}" for k, v in fields_ if v is not None and v not in ("", [])]
    lines += ["", "[left_alone]"]
    lines += [f"{_toml(k)} = {_toml(v)}" for k, v in p.left_alone.items()]
    return "\n".join(lines) + "\n"


def loads(data: dict[str, Any]) -> tuple[list[Change], dict[str, Any]]:
    """The changes in a parsed plan file, and its other keys. A plan the planner's
    rules have changed since is refused: plan again."""
    if data.get("planner") != PLANNER:
        raise ValueError("made by an older version of the planner: run catalog plan again")
    known = {f.name for f in fields(Change)}
    changes = []
    for n, raw in enumerate(data.get("change") or [], 1):
        if not isinstance(raw, dict) or raw.get("kind") not in KINDS:
            raise ValueError(f"change #{n}: not a change this version writes")
        changes.append(Change(**{k: v for k, v in raw.items() if k in known}))
    meta = {k: v for k, v in data.items() if k not in ("change", "left_alone")}
    return changes, meta
