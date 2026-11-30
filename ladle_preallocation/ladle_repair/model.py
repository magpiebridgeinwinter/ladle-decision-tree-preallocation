"""Data model for delay-triggered ladle repair.

Times are integer seconds since the day anchor. The day anchor is midnight of
the plan day in the source workbook's local time.

Interval convention matches ``ladle_only``: a service occupies
``[blow_at, release_at + turnaround_seconds)`` as a half-open interval, so a
successor may start exactly when the predecessor becomes ready again.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from ..real_data.reader import parse_production_time

# Binding status values. Only PREALLOCATED may be changed by a repair.
EXECUTED = "executed"          # started before the snapshot: a fact
CONFIRMED = "confirmed"        # human-confirmed or inside the freeze fence
PREALLOCATED = "preallocated"  # system proposal, still changeable
UNASSIGNED = "unassigned"

CHANGEABLE = frozenset({PREALLOCATED, UNASSIGNED})

# Ladle-side disturbance kinds. A damaged ladle is an outage that ends at the
# end of the day; "repaired and back early" is the same outage with an earlier
# ``end_at``, so the two business readings share one data path.
UNAVAILABLE = "unavailable"
DAMAGED = "damage"

DAY_SECONDS = 86400

# Grade compatibility rules. ``off`` is the default and matches the historical
# behaviour of ``replay``: no grade check at all.
GRADE_OFF = "off"
GRADE_EQUALITY = "equality"
GRADE_LEVEL = "level"


def _seconds(value: Any) -> int | None:
    stamp, invalid = parse_production_time(value)
    return None if invalid or stamp is None else int(round(stamp))


@dataclass(frozen=True)
class HeatRecord:
    heat_id: str
    converter: str
    cast_id: str
    blow_at: int
    tap_at: int
    pour_start_at: int
    release_at: int
    required_grade: str

    def with_times(self, *, blow_at: int | None = None, release_at: int | None = None,
                   pour_start_at: int | None = None) -> "HeatRecord":
        shifted = replace(self, blow_at=self.blow_at, release_at=self.release_at,
                          pour_start_at=self.pour_start_at)
        if blow_at is not None:
            shifted = replace(shifted, blow_at=blow_at)
        if pour_start_at is not None:
            shifted = replace(shifted, pour_start_at=pour_start_at)
        if release_at is not None:
            shifted = replace(shifted, release_at=release_at)
        return shifted


@dataclass(frozen=True)
class LadleRecord:
    ladle_id: str
    grade: str


@dataclass(frozen=True)
class Outage:
    """A half-open window ``[start_at, end_at)`` in which a ladle cannot serve.

    Times are integer seconds since the day anchor, like every other interval in
    this package. Open-ended sickness is expressed as ``end_at == day_end(plan)``
    rather than a sentinel, so occupancy and outage overlap share one comparison.
    """

    ladle_id: str
    start_at: int
    end_at: int
    kind: str = UNAVAILABLE
    note: str = ""

    def overlaps(self, start_at: int, end_at: int) -> bool:
        return self.start_at < end_at and start_at < self.end_at

    def as_dict(self) -> dict[str, object]:
        return {"ladle_id": self.ladle_id, "start_at": self.start_at,
                "end_at": self.end_at, "kind": self.kind, "note": self.note}


@dataclass
class DayPlan:
    day: str
    heats: list[HeatRecord]
    ladles: list[LadleRecord]
    baseline: dict[str, str]           # heat_id -> ladle_id
    turnaround_seconds: int = 1800
    snapshot_at: int = 0
    confirmed: dict[str, str] = field(default_factory=dict)
    outages: tuple[Outage, ...] = ()                       # empty means all ladles usable
    degraded: dict[str, str] = field(default_factory=dict)  # ladle_id -> downgraded condition code
    # ladle_id -> moment the downgrade takes effect. Heats that blew earlier were
    # served under the old condition and are never re-judged; absent means 0.
    degraded_at: dict[str, int] = field(default_factory=dict)
    grade_rule: str = GRADE_OFF

    def by_id(self) -> dict[str, HeatRecord]:
        return {heat.heat_id: heat for heat in self.heats}

    def ladle_ids(self) -> list[str]:
        return [ladle.ladle_id for ladle in self.ladles]

    def degraded_for(self, ladle_id: str, blow_at: int | None = None) -> bool:
        """True when a downgrade on this ladle applies to a service starting at ``blow_at``."""
        if ladle_id not in self.degraded:
            return False
        return blow_at is None or blow_at >= self.degraded_at.get(ladle_id, 0)

    def grade_of(self, ladle_id: str, blow_at: int | None = None) -> str | None:
        """Condition code in force for a service starting at ``blow_at`` (None = now)."""
        if self.degraded_for(ladle_id, blow_at):
            return self.degraded[ladle_id]
        for ladle in self.ladles:
            if ladle.ladle_id == ladle_id:
                return ladle.grade
        return None

    def day_end(self) -> int:
        """End of the plan horizon, never earlier than the last release of the day."""
        latest = max((heat.release_at + self.turnaround_seconds for heat in self.heats), default=0)
        return max(DAY_SECONDS, latest)

    def unavailable(self, ladle_id: str, start_at: int, end_at: int) -> bool:
        return any(outage.ladle_id == ladle_id and outage.overlaps(start_at, end_at)
                   for outage in self.outages)

    def outages_of(self, ladle_id: str) -> list[Outage]:
        return [outage for outage in self.outages if outage.ladle_id == ladle_id]

    def usable_at(self, ladle_id: str, heat: HeatRecord) -> bool:
        """Convenience predicate over the heat's occupation interval."""
        return not self.unavailable(ladle_id, heat.blow_at, heat.release_at + self.turnaround_seconds)

    def binding_status(self, heat_id: str) -> str:
        heat = self.by_id()[heat_id]
        if heat.blow_at < self.snapshot_at:
            return EXECUTED
        if heat_id in self.confirmed:
            return CONFIRMED
        return PREALLOCATED if heat_id in self.baseline else UNASSIGNED

    def locked(self) -> dict[str, str]:
        """Bindings a repair may not touch, with their current ladle."""
        out: dict[str, str] = {}
        for heat_id, ladle_id in self.baseline.items():
            if self.binding_status(heat_id) in {EXECUTED, CONFIRMED}:
                out[heat_id] = ladle_id
        out.update(self.confirmed)
        return out

    def with_heats(self, heats: Iterable[HeatRecord], *, snapshot_at: int | None = None) -> "DayPlan":
        return replace(self, heats=list(heats), snapshot_at=self.snapshot_at if snapshot_at is None else snapshot_at)


# ---------------------------------------------------------------------------
# Grade compatibility (assumption A1, see the P1 requirements)
# ---------------------------------------------------------------------------


def grade_level(code: object) -> int | None:
    """Level of a ``<digits><letters>`` condition code such as ``23A``, else None.

    Pure numeric requirement codes (``0``/``4``/``5``) sit on a different scale
    from the ladle condition codes (``21A``..``29A``) and are treated as
    unbounded; so are codes without a leading integer such as ``W3A``.
    """
    text = str(code or "").strip().upper()
    digits = ""
    for char in text:
        if not char.isdigit():
            break
        digits += char
    suffix = text[len(digits):]
    if not digits or not suffix or not suffix.isalpha():
        return None
    value = int(digits)
    return value or None


def grade_allows(plan: DayPlan, ladle_id: str, required_grade: object, *,
                 blow_at: int | None = None) -> bool:
    """True when the ladle's condition may serve a heat requiring ``required_grade``.

    ``level`` mode is the *degradation band* rule (assumption A1): only a
    degraded ladle is constrained, and it loses exactly the heats whose
    requirement lies in ``(new_level, old_level]``. A global ``ladle >= required``
    rule is contradicted by the real plan (8-24 such pairs per day are served in
    practice), so heats outside the lost band keep whatever compatibility the
    dispatcher already relied on. A service blowing before the downgrade took
    effect (``blow_at`` earlier than ``degraded_at``) is judged on the old code.
    """
    if plan.grade_rule == GRADE_OFF:
        return True
    required = str(required_grade or "").strip()
    if plan.grade_rule == GRADE_EQUALITY:
        have = str(plan.grade_of(ladle_id, blow_at) or "").strip()
        return not required or required in {"0", "1", "4", "5"} or required == have
    if not plan.degraded_for(ladle_id, blow_at):
        return True
    need = grade_level(required)
    new = grade_level(plan.degraded[ladle_id])
    if need is None or new is None:
        return True
    original = next((ladle.grade for ladle in plan.ladles if ladle.ladle_id == ladle_id), None)
    old = grade_level(original)
    if old is None:
        return need <= new
    return not (new < need <= old)


def usability_violation(plan: DayPlan, ladle_id: str, heat: HeatRecord) -> str | None:
    """Violation code for using ``ladle_id`` on ``heat``, or None when usable.

    Single entry point for every feasibility consumer (replay, baselines, the
    evolution executor and CP-SAT), so a new ladle-side constraint only has to be
    added here to reach all of them.
    """
    if plan.unavailable(ladle_id, heat.blow_at, heat.release_at + plan.turnaround_seconds):
        return "ladle_unavailable"
    if not grade_allows(plan, ladle_id, heat.required_grade, blow_at=heat.blow_at):
        return "grade_mismatch"
    return None


def load_day_plan(path, day: str, *, turnaround_seconds: int = 1800,
                  snapshot_at: int | None = None, only_assigned: bool = True) -> DayPlan:
    """Build one day's plan from the real PLAN workbook.

    The real workbook carries no shifts or mid-day snapshot; the snapshot is
    reconstructed as ``day 00:00 + snapshot_at`` and every heat blowing before
    it is treated as executed fact, exactly as it would be on the shop floor.
    """
    from ..real_data.reader import read_plan

    records = read_plan(path)
    midnight = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    anchor = int(midnight.timestamp())
    heats: list[HeatRecord] = []
    ladles: dict[str, LadleRecord] = {}
    baseline: dict[str, str] = {}
    for row in records:
        blow, tap = _seconds(row.get("decarb_blow_start_at")), _seconds(row.get("tap_finish_at"))
        pour_start, release = _seconds(row.get("ladle_pour_start_at")), _seconds(row.get("ladle_pour_finish_at"))
        ladle_id = row.get("decarb_ladle_id")
        if None in (blow, tap, release) or pour_start is None or not ladle_id:
            continue
        if not anchor <= blow < anchor + 86400:
            continue
        # The workbook reuses ``heat_id`` across rows (66 duplicated ids, up to
        # 36 occurrences), so the plan sequence must be part of the identity.
        raw_id = str(row.get("heat_id"))
        sequence = row.get("plan_sequence")
        heat_id = f"{raw_id}-{sequence}" if sequence not in (None, "") else raw_id
        heats.append(HeatRecord(
            heat_id=heat_id,
            converter=str(row.get("converter_furnace")),
            cast_id=str(row.get("cast_id")),
            blow_at=blow - anchor,
            tap_at=tap - anchor,
            pour_start_at=pour_start - anchor,
            release_at=release - anchor,
            required_grade=str(row.get("required_grade") or "").strip(),
        ))
        ladles.setdefault(ladle_id, LadleRecord(str(ladle_id), str(row.get("current_ladle_grade") or "").strip()))
        baseline[heat_id] = str(ladle_id)
    heats.sort(key=lambda heat: (heat.blow_at, heat.heat_id))
    if only_assigned:
        heats = [heat for heat in heats if heat.heat_id in baseline]
    return DayPlan(
        day=day,
        heats=heats,
        ladles=sorted(ladles.values(), key=lambda ladle: ladle.ladle_id),
        baseline=baseline,
        turnaround_seconds=turnaround_seconds,
        snapshot_at=0 if snapshot_at is None else snapshot_at,
    )


def seconds_to_hms(seconds: int) -> str:
    seconds = int(seconds)
    sign = "-" if seconds < 0 else ""
    seconds = abs(seconds)
    return f"{sign}{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# ---------------------------------------------------------------------------
# Delay injection
# ---------------------------------------------------------------------------


def delay_heat(plan: DayPlan, heat_id: str, delta_seconds: int, *,
               propagate_converter: bool = True) -> DayPlan:
    """Postpone one heat, and by construction its converter's later heats.

    ``blow_at`` of a heat is derived from the previous heat on the same
    converter, so a genuine upstream postponement shifts every later heat on
    that converter by the same amount. The heat's own duration is unchanged.
    """
    heats = plan.by_id()
    target = heats[heat_id]
    updated: list[HeatRecord] = []
    for heat in plan.heats:
        shift = 0
        if propagate_converter and heat.converter == target.converter and heat.blow_at >= target.blow_at:
            shift = delta_seconds
        elif heat.heat_id == heat_id:
            shift = delta_seconds
        if shift:
            heat = heat.with_times(blow_at=heat.blow_at + shift,
                                   pour_start_at=heat.pour_start_at + shift,
                                   release_at=heat.release_at + shift)
        updated.append(heat)
    return plan.with_heats(updated)


def extend_release(plan: DayPlan, heat_id: str, delta_seconds: int) -> DayPlan:
    """Delay one ladle's release (slower casting) without moving the next heat."""
    updated = [
        heat.with_times(release_at=heat.release_at + delta_seconds) if heat.heat_id == heat_id else heat
        for heat in plan.heats
    ]
    return plan.with_heats(updated)


# ---------------------------------------------------------------------------
# Ladle-side disturbance injection
# ---------------------------------------------------------------------------


def disable_ladle(plan: DayPlan, ladle_id: str, start_at: int, end_at: int, *,
                  kind: str = UNAVAILABLE, note: str = "") -> DayPlan:
    """Append one half-open unusable window for a ladle."""
    if end_at <= start_at:
        raise ValueError("empty_outage")
    if all(ladle.ladle_id != ladle_id for ladle in plan.ladles):
        raise ValueError("unknown_ladle")
    outage = Outage(ladle_id=ladle_id, start_at=int(start_at), end_at=int(end_at),
                    kind=kind, note=note)
    return replace(plan, outages=plan.outages + (outage,))


def damage_ladle(plan: DayPlan, ladle_id: str, at: int, *, note: str = "") -> DayPlan:
    """Damaged at ``at``: unusable until the end of the plan horizon.

    "Repaired and back early" is expressed by shortening the outage with
    :func:`return_ladle`, so permanent exit and temporary repair share one path.
    """
    return disable_ladle(plan, ladle_id, at, plan.day_end(), kind=DAMAGED, note=note)


def return_ladle(plan: DayPlan, ladle_id: str, at: int) -> DayPlan:
    """Shorten the earliest still-open outage of a ladle to end at ``at``."""
    candidates = [index for index, outage in enumerate(plan.outages)
                  if outage.ladle_id == ladle_id and outage.end_at > at]
    if not candidates:
        return plan
    index = min(candidates, key=lambda i: (plan.outages[i].end_at, plan.outages[i].start_at))
    outage = plan.outages[index]
    remaining = plan.outages[:index] + plan.outages[index + 1:]
    if at <= outage.start_at:
        return replace(plan, outages=remaining)
    shortened = replace(outage, end_at=int(at))
    return replace(plan, outages=remaining[:index] + (shortened,) + remaining[index:])


def degrade_ladle(plan: DayPlan, ladle_id: str, grade: str, *, at: int | None = None) -> DayPlan:
    """Lower a ladle's condition code from ``at`` on (default: the plan snapshot).

    Services that blew before ``at`` keep the old condition: a downgrade found
    now does not retroactively invalidate heats already poured.
    """
    if all(ladle.ladle_id != ladle_id for ladle in plan.ladles):
        raise ValueError("unknown_ladle")
    degraded = dict(plan.degraded)
    degraded[ladle_id] = str(grade).strip()
    degraded_at = dict(plan.degraded_at)
    degraded_at[ladle_id] = int(plan.snapshot_at if at is None else at)
    return replace(plan, degraded=degraded, degraded_at=degraded_at)


def set_grade_rule(plan: DayPlan, rule: str) -> DayPlan:
    if rule not in {GRADE_OFF, GRADE_EQUALITY, GRADE_LEVEL}:
        raise ValueError("unknown_grade_rule")
    return replace(plan, grade_rule=rule)


def load_json_snapshot(path) -> DayPlan:
    """Load a hand-written scenario file (used by tests and offline demos)."""
    import json

    payload = json.loads(open(path, encoding="utf-8-sig").read())
    heats = [HeatRecord(**row) for row in payload["heats"]]
    ladles = [LadleRecord(**row) for row in payload["ladles"]]
    return DayPlan(
        day=payload.get("day", "synthetic"),
        heats=heats,
        ladles=ladles,
        baseline=payload.get("baseline", {}),
        turnaround_seconds=payload.get("turnaround_seconds", 1800),
        snapshot_at=payload.get("snapshot_at", 0),
        confirmed=payload.get("confirmed", {}),
        outages=tuple(Outage(**row) for row in payload.get("outages", ())),
        degraded=dict(payload.get("degraded", {})),
        degraded_at={k: int(v) for k, v in payload.get("degraded_at", {}).items()},
        grade_rule=payload.get("grade_rule", GRADE_OFF),
    )


def load_pla(day: str = "2026-03-06", **kwargs) -> DayPlan:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    return load_day_plan(root / "data/PLAN(1)_预配包输入.xlsx", day, **kwargs)
