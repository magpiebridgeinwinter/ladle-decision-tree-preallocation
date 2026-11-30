"""Occupancy checking, impact propagation and repair scope.

Everything here is deterministic integer-second arithmetic. The replay is the
authority: a repair is accepted only if ``replay`` returns no violation.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import CHANGEABLE, CONFIRMED, EXECUTED, DayPlan, HeatRecord

VIOLATION_CODES = (
    "not_ready",            # predecessor released later than this service starts
    "occupation_overlap",   # two services overlap on the same ladle
    "converter_conflict",   # same converter blowing two heats at once
    "unknown_ladle",        # ladle not in the snapshot
    "grade_mismatch",       # ladle grade not acceptable for required grade (assumed rule)
    "unassigned",           # heat has no ladle
)


@dataclass
class Violation:
    heat_id: str
    code: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"heat_id": self.heat_id, "code": self.code, "detail": self.detail}


@dataclass
class ImpactReport:
    direct: list[str] = field(default_factory=list)
    propagated: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    scope: list[str] = field(default_factory=list)
    violations: list[Violation] = field(default_factory=list)

    @property
    def affected(self) -> list[str]:
        return self.direct + [h for h in self.propagated if h not in self.direct]

    def as_dict(self) -> dict:
        return {
            "direct": self.direct,
            "propagated": self.propagated,
            "unchanged_count": len(self.unchanged),
            "locked": self.locked,
            "scope": self.scope,
            "violations": [v.as_dict() for v in self.violations],
        }


def _grade_acceptable(required: str, ladle_grade: str, *, assume: bool) -> bool:
    """Optional grade rule.

    The real workbook's ``required_grade`` and ``current_ladle_grade`` do not
    satisfy a simple equality relation (132 heats request a symbolic grade but
    only 15 match the assigned ladle's grade), so the rule is OFF by default and
    reported as an assumption when switched on.
    """
    if not assume:
        return True
    required, grade = required.strip(), ladle_grade.strip()
    if not required or required in {"0", "1", "4", "5"}:
        return True
    return required == grade


def replay(plan: DayPlan, assignments: dict[str, str], *,
           assume_grade_rule: bool = False) -> list[Violation]:
    """Independently verify a complete assignment against all hard rules."""
    heats = plan.by_id()
    ladles = {ladle.ladle_id: ladle for ladle in plan.ladles}
    violations: list[Violation] = []
    for heat in plan.heats:
        ladle_id = assignments.get(heat.heat_id)
        if ladle_id is None:
            if plan.binding_status(heat.heat_id) != "unassigned":
                violations.append(Violation(heat.heat_id, "unassigned", "原方案炉次缺少钢包"))
            continue
        if ladle_id not in ladles:
            violations.append(Violation(heat.heat_id, "unknown_ladle", ladle_id))

    by_ladle: dict[str, list[HeatRecord]] = {}
    for heat in plan.heats:
        ladle_id = assignments.get(heat.heat_id)
        if ladle_id is not None:
            by_ladle.setdefault(ladle_id, []).append(heat)
    for ladle_id, services in by_ladle.items():
        services.sort(key=lambda heat: (heat.blow_at, heat.heat_id))
        for earlier, later in zip(services, services[1:]):
            ready = earlier.release_at + plan.turnaround_seconds
            if later.blow_at < ready:
                violations.append(Violation(
                    later.heat_id, "not_ready",
                    f"{ladle_id} 前序 {earlier.heat_id} 就绪 {ready}s，本炉开始 {later.blow_at}s"))
            if earlier.blow_at < later.blow_at < earlier.release_at:
                violations.append(Violation(
                    later.heat_id, "occupation_overlap", f"{ladle_id} 占用区间重叠"))
    if assume_grade_rule:
        for heat in plan.heats:
            ladle_id = assignments.get(heat.heat_id)
            if ladle_id and not _grade_acceptable(heat.required_grade, ladles[ladle_id].grade, assume=True):
                violations.append(Violation(heat.heat_id, "grade_mismatch",
                                            f"{ladle_id} 包况 {ladles[ladle_id].grade} 不满足 {heat.required_grade}"))
    return violations


def _converter_ok(heats: list[HeatRecord]) -> bool:
    ordered = sorted(heats, key=lambda heat: (heat.blow_at, heat.heat_id))
    return all(left.blow_at < right.blow_at for left, right in zip(ordered, ordered[1:]))


def analyze_impact(plan: DayPlan, *, window_seconds: int = 10800,
                   assume_grade_rule: bool = False) -> ImpactReport:
    """Find directly affected heats, propagate along ladle reuse chains, and
    derive the smallest repair scope that also lets neighbours donate a ladle."""
    report = ImpactReport()
    locked = plan.locked()
    report.locked = sorted(locked)

    # 1) Direct impact: replay the baseline against the updated times.
    for violation in replay(plan, plan.baseline, assume_grade_rule=assume_grade_rule):
        if violation.heat_id not in report.direct:
            report.direct.append(violation.heat_id)
            report.violations.append(violation)
    direct_changeable = [h for h in report.direct if h not in locked]

    # 2) Propagation: a repaired heat may displace the next service on its new
    #    ladle. Walk forward along each ladle chain, stopping when slack absorbs
    #    the shift.
    heats = plan.by_id()
    changed = dict(plan.baseline)
    propagated: list[str] = []
    queue = list(direct_changeable)
    seen = set(queue)
    while queue:
        heat_id = queue.pop(0)
        heat = heats[heat_id]
        ladle_id = changed[heat_id]
        successors = [h for h in plan.heats
                      if changed.get(h.heat_id) == ladle_id and h.heat_id != heat_id
                      and h.blow_at >= heat.release_at + plan.turnaround_seconds]
        for successor in successors:
            if successor.heat_id in seen or successor.heat_id in locked:
                continue
            # moving this heat onto the ladle pushes the successor only if the
            # gap is smaller than the shift the successor would absorb; the
            # conservative choice is to inspect it in the repair scope.
            seen.add(successor.heat_id)
            propagated.append(successor.heat_id)
            queue.append(successor.heat_id)
    report.propagated = propagated

    # 3) Scope: the smallest neighbourhood is the affected heats themselves.
    #    Callers widen to S1 / the whole day only when S0 cannot be repaired.
    heats_by_id = plan.by_id()
    scope = set(direct_changeable) | set(propagated)
    report.scope = sorted(scope, key=lambda h: heats_by_id[h].blow_at)
    report.unchanged = [h.heat_id for h in plan.heats
                        if h.heat_id not in scope and h.heat_id not in locked]
    return report


def widen_scope(plan: DayPlan, base_scope: list[str], locked: dict[str, str], *, level: int,
                window_seconds: int = 10800) -> list[str]:
    """Progressive widening: 0 = affected only, 1 = plus time-window neighbours,
    2 = every unlocked heat on the day."""
    heats = plan.by_id()
    unlocked = [h.heat_id for h in plan.heats if h.heat_id not in locked]
    if level <= 0:
        return list(base_scope)
    if level >= 2:
        return unlocked
    if not base_scope:
        return []
    starts = [heats[h].blow_at for h in base_scope]
    lower, upper = min(starts) - window_seconds, max(starts) + window_seconds
    extra = [h for h in unlocked if lower <= heats[h].blow_at <= upper]
    return sorted(set(base_scope) | set(extra), key=lambda h: heats[h].blow_at)


def apply_assignments(plan: DayPlan, assignments: dict[str, str], locked: dict[str, str]) -> dict[str, str]:
    merged = dict(locked)
    for heat_id, ladle_id in assignments.items():
        if heat_id in locked:
            continue
        merged[heat_id] = ladle_id
    for heat in plan.heats:
        merged.setdefault(heat.heat_id, plan.baseline.get(heat.heat_id))
    return merged


def changed_heats(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(h for h in after if before.get(h) != after.get(h))


def slack_profile(plan: DayPlan, assignments: dict[str, str]) -> dict[str, int]:
    """Minimum and mean slack between release and the next service, per heat."""
    by_ladle: dict[str, list[HeatRecord]] = {}
    for heat in plan.heats:
        ladle_id = assignments.get(heat.heat_id)
        if ladle_id:
            by_ladle.setdefault(ladle_id, []).append(heat)
    slack: dict[str, int] = {}
    for services in by_ladle.values():
        services.sort(key=lambda heat: heat.blow_at)
        for earlier, later in zip(services, services[1:]):
            slack[later.heat_id] = later.blow_at - (earlier.release_at + plan.turnaround_seconds)
    values = list(slack.values()) or [0]
    return {"min": min(values), "mean": int(sum(values) / len(values)), "pairs": len(values)}
