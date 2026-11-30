"""Deterministic repair baselines over the affected scope.

All of them share the same candidate construction and the same independent
replay check; only the ordering preference differs. This is what makes the
comparison honest and reusable as an evolution fitness function.
"""

from __future__ import annotations

from typing import Callable

from .escape import apply_ejection, find_ejection
from .impact import apply_assignments, changed_heats, replay
from .model import DayPlan, HeatRecord, usability_violation


def _busy_intervals(plan: DayPlan, assignments: dict[str, str], *, skip: str | None = None) -> dict[str, list[tuple[int, int, str]]]:
    intervals: dict[str, list[tuple[int, int, str]]] = {}
    for heat in plan.heats:
        if heat.heat_id == skip:
            continue
        ladle_id = assignments.get(heat.heat_id)
        if ladle_id:
            intervals.setdefault(ladle_id, []).append(
                (heat.blow_at, heat.release_at + plan.turnaround_seconds, heat.heat_id))
    return intervals


def feasible(plan: DayPlan, assignments: dict[str, str], heat: HeatRecord, ladle_id: str) -> bool:
    # Ladle-side state (outage, degradation) first: a ladle that cannot serve the
    # heat at all is never a candidate, whatever its occupancy looks like.
    if usability_violation(plan, ladle_id, heat):
        return False
    start, ready_end = heat.blow_at, heat.release_at + plan.turnaround_seconds
    for other in plan.heats:
        if other.heat_id == heat.heat_id or assignments.get(other.heat_id) != ladle_id:
            continue
        other_start, other_ready = other.blow_at, other.release_at + plan.turnaround_seconds
        if other_start < ready_end and start < other_ready:
            return False
    return True


def _order(plan: DayPlan, scope: list[str]) -> list[HeatRecord]:
    heats = plan.by_id()
    return sorted((heats[h] for h in scope), key=lambda heat: (heat.blow_at, heat.heat_id))


def _repair(plan: DayPlan, scope: list[str], locked: dict[str, str],
            choose: Callable[[HeatRecord, list[str], dict[str, str]], str | None], *,
            allow_moves: bool = False,
            log: list | None = None) -> dict[str, str] | None:
    """Assign the scope in time order, widening the scope when it is cramped.

    A heat outside the current scope keeps its original ladle; if that leaves no
    feasible candidate, the caller widens the neighbourhood instead of failing.
    Heats that are already legal on their original ladle are not re-decided, so
    "leave it alone unless it is broken" is preserved.

    ``allow_moves`` enables ejection (see ``escape.py``): when a heat has no free
    ladle, occupants of a candidate ladle are relocated, recursively if needed.
    The relocations count as changes, because the caller scores against
    ``plan.baseline``.
    """
    working = apply_assignments(plan, {}, locked)
    for heat in _order(plan, [h for h in scope if h not in locked]):
        original = plan.baseline.get(heat.heat_id)
        if original is not None and feasible(plan, working, heat, original):
            working[heat.heat_id] = original
            continue
        ladle_ids = [ladle.ladle_id for ladle in plan.ladles
                     if feasible(plan, working, heat, ladle.ladle_id)]
        if not ladle_ids:
            if not allow_moves:
                return None
            ejection = find_ejection(plan, working, heat, locked=locked)
            if ejection is None:
                return None
            working = apply_ejection(working, ejection)
            if log is not None:
                log.append(ejection)
            ladle_ids = [ladle.ladle_id for ladle in plan.ladles
                         if feasible(plan, working, heat, ladle.ladle_id)]
            if not ladle_ids:
                return None
        choice = choose(heat, ladle_ids, working)
        if choice is None:
            return None
        working[heat.heat_id] = choice
    return working


def _original(heat: HeatRecord, plan: DayPlan) -> str | None:
    return plan.baseline.get(heat.heat_id)


def _slack_for(plan: DayPlan, assignments: dict[str, str], heat: HeatRecord, ladle_id: str) -> int:
    """Roomy candidates first: gap before and after the new service."""
    before = [other for other in plan.heats
              if other.heat_id != heat.heat_id and assignments.get(other.heat_id) == ladle_id
              and other.blow_at + 0 < heat.blow_at]
    after = [other for other in plan.heats
             if other.heat_id != heat.heat_id and assignments.get(other.heat_id) == ladle_id
             and other.blow_at > heat.blow_at]
    gap_before = heat.blow_at - max(other.release_at + plan.turnaround_seconds for other in before) if before else heat.blow_at
    gap_after = min(other.blow_at for other in after) - (heat.release_at + plan.turnaround_seconds) if after else 4 * 3600
    return min(gap_before, gap_after)


def repair_keep_first(plan: DayPlan, scope: list[str], locked: dict[str, str], *,
                      allow_moves: bool = False, log: list | None = None) -> dict[str, str] | None:
    """Human baseline 1: keep each heat on its original ladle whenever legal."""
    def choose(heat, options, working):
        original = _original(heat, plan)
        return original if original in options else options[0]
    return _repair(plan, scope, locked, choose, allow_moves=allow_moves, log=log)


def repair_max_slack(plan: DayPlan, scope: list[str], locked: dict[str, str], *,
                     allow_moves: bool = False, log: list | None = None) -> dict[str, str] | None:
    """Human baseline 2: keep the original ladle if legal, else the roomiest one."""
    def choose(heat, options, working):
        ranked = sorted(options, key=lambda ladle_id: (
            0 if ladle_id == _original(heat, plan) else 1,
            -_slack_for(plan, working, heat, ladle_id),
            ladle_id))
        return ranked[0]
    return _repair(plan, scope, locked, choose, allow_moves=allow_moves, log=log)


def repair_greedy(plan: DayPlan, scope: list[str], locked: dict[str, str], *,
                  allow_moves: bool = False, log: list | None = None) -> dict[str, str] | None:
    """Human baseline 3: least busy ladle first (spreads load, may churn)."""
    def choose(heat, options, working):
        counts = {ladle_id: sum(1 for value in working.values() if value == ladle_id) for ladle_id in options}
        return sorted(options, key=lambda ladle_id: (counts[ladle_id], ladle_id))[0]
    return _repair(plan, scope, locked, choose, allow_moves=allow_moves, log=log)


def score_repair(plan: DayPlan, before: dict[str, str], assignments: dict[str, str], *,
                 assume_grade_rule: bool = False) -> dict[str, object]:
    """Lexicographic report used by every baseline and by the evolution loop."""
    violations = replay(plan, assignments, assume_grade_rule=assume_grade_rule)
    changed = changed_heats(before, assignments)
    used_before = len(set(before.values()))
    used_after = len(set(value for value in assignments.values() if value))
    return {
        "feasible": not violations,
        "violations": [v.as_dict() for v in violations],
        "changed": changed,
        "changed_count": len(changed),
        "unassigned": sum(1 for h in plan.heats if assignments.get(h.heat_id) is None),
        "distinct_ladles": used_after,
        "extra_ladles": max(0, used_after - used_before),
    }
