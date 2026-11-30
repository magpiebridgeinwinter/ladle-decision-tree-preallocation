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
from .model import (
    GRADE_LEVEL, DayPlan, damage_ladle, degrade_ladle, delay_heat, disable_ladle,
    grade_level, load_day_plan, set_grade_rule,
)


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
    kind: str = "delay"
    target: str = ""
    ejected: int = 0

    def as_dict(self) -> dict:
        return {"index": self.index, "heat_id": self.heat_id, "kind": self.kind,
                "target": self.target, "delta_minutes": self.delta_seconds // 60,
                "snapshot_at": self.snapshot_at, "feasible": self.feasible,
                "changed": self.changed, "scope": self.heats_scope, "violations": self.violations,
                "ejected": self.ejected}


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


def _downgrades_breaking(plan: DayPlan, ladle_id: str) -> list[tuple[str, str]]:
    """(new code, old code) downgrades of ``ladle_id`` that break a later heat."""
    heats = plan.by_id()
    old = grade_level(plan.grade_of(ladle_id))
    if old is None:
        return []
    original = str(plan.grade_of(ladle_id)).strip().upper()
    suffix = original[len(str(old)):]
    out = []
    for drop in (1, 2):
        new = old - drop
        if new < 1:
            continue
        hit = any(
            (need := grade_level(heats[heat_id].required_grade)) is not None
            and new < need <= old
            and heats[heat_id].blow_at >= plan.snapshot_at
            for heat_id, lid in plan.baseline.items() if lid == ladle_id and heat_id in heats
        )
        if hit:
            out.append((f"{new}{suffix}", original))
    return out


def build_ladle_events(plan: DayPlan, rng: random.Random, *, count: int, start_at: int,
                       kinds=("delay", "disable", "damage", "degrade")) -> list[tuple[str, str, int, int]]:
    """Mixed-disturbance events as ``(kind, target, amount, snapshot_at)``.

    Layered over :func:`build_events`: delays keep their original shape, and a
    ladle-side event always picks a ladle that still serves something after the
    event, so no event is a no-op.
    """
    heats = sorted((h for h in plan.heats if h.blow_at >= start_at), key=lambda h: h.blow_at)
    if not heats:
        return []
    span = (heats[-1].blow_at - start_at) or 1
    events: list[tuple[str, str, int, int]] = []
    used_heats: set[str] = set()
    used_ladles: set[str] = set()
    for index in range(count):
        moment = start_at + int(span * (index + 1) / (count + 1))
        later = [h for h in heats if h.blow_at >= moment and h.heat_id not in used_heats]
        if not later:
            break
        busy = sorted({plan.baseline.get(h.heat_id) for h in later} - {None} - used_ladles)
        choices = [k for k in kinds if k == "delay" or busy]
        kind = rng.choice(choices)
        if kind == "delay":
            heat = rng.choice(later[: max(1, len(later) // 3)])
            used_heats.add(heat.heat_id)
            events.append(("delay", heat.heat_id, rng.choice((900, 1800, 3600)), moment))
            continue
        ladle_id = rng.choice(busy)
        if kind == "disable":
            events.append(("disable", ladle_id, rng.choice((3600, 10800)), moment))
            used_ladles.add(ladle_id)
        elif kind == "damage":
            events.append(("damage", ladle_id, 0, moment))
            used_ladles.add(ladle_id)
        else:
            options = _downgrades_breaking(plan, ladle_id)
            if options:
                new_grade, _ = rng.choice(options)
                events.append(("degrade", ladle_id, 0, moment))
                used_ladles.add(ladle_id)
            else:
                heat = rng.choice(later[: max(1, len(later) // 3)])
                used_heats.add(heat.heat_id)
                events.append(("delay", heat.heat_id, rng.choice((900, 1800, 3600)), moment))
    return events


def _apply_event(plan: DayPlan, kind: str, target: str, amount: int, moment: int) -> DayPlan:
    if kind == "delay":
        return delay_heat(plan, target, amount)
    if kind == "disable":
        return disable_ladle(plan, target, moment, moment + amount, note="序列注入")
    if kind == "damage":
        return damage_ladle(plan, target, moment, note="序列注入")
    downgrades = _downgrades_breaking(plan, target)
    if not downgrades:
        return plan
    new_grade, _ = downgrades[0]
    return set_grade_rule(degrade_ladle(plan, target, new_grade, at=moment), GRADE_LEVEL)


def run_sequence(day: str, score_code: str, *, event_count: int, seed: int,
                 start_at: int = 4 * 3600, deltas=(900, 1800, 3600),
                 allow_moves: bool = False, ladle_events: bool = False) -> SequenceResult:
    rng = random.Random(f"{day}-{seed}")
    plan = load_day_plan(_plan_path(), day, snapshot_at=start_at)
    result = SequenceResult(day=day, seed=seed)
    score = load_rule(score_code, "ladle")
    current = dict(plan.baseline)
    if ladle_events:
        schedule = build_ladle_events(plan, rng, count=event_count, start_at=start_at)
    else:
        schedule = [("delay", heat_id, delta, moment)
                    for heat_id, delta, moment in build_events(
                        plan, rng, count=event_count, start_at=start_at, deltas=deltas)]
    for index, (kind, target, amount, moment) in enumerate(schedule):
        stepped = _plan_with_baseline(plan, current, moment)
        stepped = _apply_event(stepped, kind, target, amount, moment)
        report = analyze_impact(stepped)
        locked = stepped.locked()
        scope = widen_scope(stepped, report.scope, locked, level=1)
        instance = Instance(f"{day}-{seed}-{index}", day, stepped, scope, locked)
        log: list = []
        try:
            assignments = (repair_with_score(instance, score, allow_moves=True, log=log)
                           if allow_moves else repair_with_score(instance, score))
        except (ValueError, TypeError, FloatingPointError):
            result.steps.append(Step(index, target, amount, moment, False, 0, len(scope),
                                     kind=kind, target=target))
            break
        if assignments is None:
            result.steps.append(Step(index, target, amount, moment, False, 0, len(scope),
                                     kind=kind, target=target))
            break
        problems = replay(stepped, assignments)
        changed = changed_heats(current, assignments)
        # Only violations the repairer is responsible for decide feasibility.
        # A heat already blowing when its ladle goes out is a fact, not a
        # repairable defect: it is reported for human review and charged to no
        # rule. Folding it into "violations" would make every rule look broken
        # and hide the ones that genuinely failed.
        residual = [p for p in problems if p.heat_id not in locked]
        result.steps.append(Step(index, target, amount, moment, not residual, len(changed),
                                 len(scope), len(residual), kind=kind, target=target,
                                 ejected=sum(len(e.moves) for e in log)))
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
