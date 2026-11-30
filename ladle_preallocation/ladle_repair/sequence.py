"""Consecutive-disturbance sequences: does a rule that preserves slack win over time?

One disturbance per scenario cannot distinguish "minimise changes now" from
"leave room for the next disturbance". This module injects a sequence of delays
into one shift, repairs after each one with the same rule, and carries the
repaired plan forward. Snapshot advances with the clock, so earlier heats become
executed facts exactly as they would on the shop floor.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from ..research.rules import load_rule
from .evolve import Instance, evaluate, repair_with_score
from .impact import analyze_impact, changed_heats, replay, widen_scope
from .model import DayPlan, delay_heat, load_day_plan


@dataclass
class Step:
    index: int
    heat_id: str
    delta_seconds: int
    snapshot_at: int
    feasible: bool
    changed: int
    heats_scope: int
    violations: int = 0

    def as_dict(self) -> dict:
        return {"index": self.index, "heat_id": self.heat_id, "delta_minutes": self.delta_seconds // 60,
                "snapshot_at": self.snapshot_at, "feasible": self.feasible,
                "changed": self.changed, "scope": self.heats_scope, "violations": self.violations}


@dataclass
class SequenceResult:
    day: str
    seed: int
    steps: list[Step] = field(default_factory=list)

    @property
    def feasible(self) -> bool:
        return all(step.feasible and not step.violations for step in self.steps)

    @property
    def total_changed(self) -> int:
        return sum(step.changed for step in self.steps)

    @property
    def total_scope(self) -> int:
        return sum(step.heats_scope for step in self.steps)

    def as_dict(self) -> dict:
        return {"day": self.day, "seed": self.seed, "feasible": self.feasible,
                "total_changed": self.total_changed, "total_scope": self.total_scope,
                "steps": [s.as_dict() for s in self.steps]}


def _plan_with_baseline(plan: DayPlan, baseline: dict[str, str], snapshot_at: int) -> DayPlan:
    from dataclasses import replace

    return replace(plan, baseline=dict(baseline), snapshot_at=snapshot_at, confirmed={})


def build_events(plan: DayPlan, rng: random.Random, *, count: int, start_at: int,
                 deltas=(900, 1800, 3600)) -> list[tuple[str, int, int]]:
    """(heat_id, delta_seconds, snapshot_at) events, in shift order.

    Only heats that have not yet blown at that moment can still be postponed, and
    each event starts from the converter-ordered plan so the delays compound the
    way repeated upstream updates do.
    """
    heats = sorted((h for h in plan.heats if h.blow_at >= start_at), key=lambda h: h.blow_at)
    if not heats:
        return []
    span = (heats[-1].blow_at - start_at) or 1
    chosen, used = [], set()
    for index in range(count):
        moment = start_at + int(span * (index + 1) / (count + 1))
        later = [h for h in heats if h.blow_at >= moment and h.heat_id not in used]
        if not later:
            break
        heat = rng.choice(later[: max(1, len(later) // 3)])
        used.add(heat.heat_id)
        chosen.append((heat.heat_id, rng.choice(deltas), moment))
    return chosen


def run_sequence(day: str, score_code: str, *, event_count: int, seed: int,
                 start_at: int = 4 * 3600, deltas=(900, 1800, 3600)) -> SequenceResult:
    rng = random.Random(f"{day}-{seed}")
    plan = load_day_plan(_plan_path(), day, snapshot_at=start_at)
    events = build_events(plan, rng, count=event_count, start_at=start_at, deltas=deltas)
    result = SequenceResult(day=day, seed=seed)
    score = load_rule(score_code, "ladle")
    current = dict(plan.baseline)
    for index, (heat_id, delta, moment) in enumerate(events):
        stepped = _plan_with_baseline(plan, current, moment)
        stepped = delay_heat(stepped, heat_id, delta)
        report = analyze_impact(stepped)
        locked = stepped.locked()
        scope = widen_scope(stepped, report.scope, locked, level=1)
        instance = Instance(f"{day}-{seed}-{index}", day, stepped, scope, locked)
        try:
            assignments = repair_with_score(instance, score)
        except (ValueError, TypeError, FloatingPointError):
            result.steps.append(Step(index, heat_id, delta, moment, False, 0, len(scope)))
            break
        if assignments is None:
            result.steps.append(Step(index, heat_id, delta, moment, False, 0, len(scope)))
            break
        problems = replay(stepped, assignments)
        changed = changed_heats(current, assignments)
        result.steps.append(Step(index, heat_id, delta, moment, not problems, len(changed),
                                 len(scope), len(problems)))
        current = assignments
    return result


def _plan_path():
    from pathlib import Path

    return Path(__file__).resolve().parents[2] / "data/PLAN(1)_预配包输入.xlsx"


def evaluate_sequence(codes: dict[str, str], days: tuple[str, ...], *, event_count: int,
                      seeds: tuple[int, ...] = (0, 1)) -> dict:
    out: dict[str, list[SequenceResult]] = {}
    for name, code in codes.items():
        out[name] = [run_sequence(day, code, event_count=event_count, seed=seed)
                     for day in days for seed in seeds]
    return {name: [r.as_dict() for r in results] for name, results in out.items()}
