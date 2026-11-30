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


@dataclass
class DayPlan:
    day: str
    heats: list[HeatRecord]
    ladles: list[LadleRecord]
    baseline: dict[str, str]           # heat_id -> ladle_id
    turnaround_seconds: int = 1800
    snapshot_at: int = 0
    confirmed: dict[str, str] = field(default_factory=dict)

    def by_id(self) -> dict[str, HeatRecord]:
        return {heat.heat_id: heat for heat in self.heats}

    def ladle_ids(self) -> list[str]:
        return [ladle.ladle_id for ladle in self.ladles]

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
    )


def load_pla(day: str = "2026-03-06", **kwargs) -> DayPlan:
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    return load_day_plan(root / "data/PLAN(1)_预配包输入.xlsx", day, **kwargs)
