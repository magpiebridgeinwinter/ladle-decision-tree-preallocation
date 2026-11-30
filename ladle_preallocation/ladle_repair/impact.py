"""Occupancy checking, impact propagation and repair scope.

Everything here is deterministic integer-second arithmetic. The replay is the
authority: a repair is accepted only if ``replay`` returns no violation.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .model import CHANGEABLE, CONFIRMED, EXECUTED, DayPlan, HeatRecord, grade_allows, usability_violation

VIOLATION_CODES = (
    "not_ready",            # predecessor released later than this service starts
    "occupation_overlap",   # two services overlap on the same ladle
    "converter_conflict",   # same converter blowing two heats at once
    "unknown_ladle",        # ladle not in the snapshot
    "grade_mismatch",       # ladle grade not acceptable for required grade (assumed rule)
    "ladle_unavailable",    # ladle sits in an outage during this service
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
    # Violations that fall on executed/confirmed heats: the repairer cannot fix
    # them, so they are reported separately instead of being mistaken for
    # changeable impact. They always need a human decision.
    infeasible_facts: list[Violation] = field(default_factory=list)

    @property
    def affected(self) -> list[str]:
        return self.direct + [h for h in self.propagated if h not in self.direct]

    def as_dict(self) -> dict:
        row = {
            "direct": self.direct,
            "propagated": self.propagated,
            "unchanged_count": len(self.unchanged),
            "locked": self.locked,
            "scope": self.scope,
            "violations": [v.as_dict() for v in self.violations],
        }
        # Present only when non-empty: time-only disturbances never produce one,
        # so their published result files stay byte-identical.
        if self.infeasible_facts:
            row["infeasible_facts"] = [v.as_dict() for v in self.infeasible_facts]
        return row


def _grade_acceptable(required: str, ladle_grade: str) -> bool:
    """Legacy equality rule, kept for the explicit ``equality`` mode only.

    The real workbook's ``required_grade`` and ``current_ladle_grade`` do not
    satisfy a simple equality relation (132 heats request a symbolic grade but
    only 15 match the assigned ladle's grade), so this rule is not the default;
    the default is :data:`ladle_preallocation.ladle_repair.model.GRADE_OFF`.
    """
    required, grade = required.strip(), ladle_grade.strip()
    if not required or required in {"0", "1", "4", "5"}:
        return True
    return required == grade


def replay(plan: DayPlan, assignments: dict[str, str], *,
           assume_grade_rule: bool | None = None) -> list[Violation]:
    """Independently verify a complete assignment against all hard rules.

    ``assume_grade_rule`` is legacy: ``True`` forces the equality rule, ``None``
    defers to ``plan.grade_rule`` (default off), ``False`` forces it off.
    """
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
            continue
        # Ladle-side state is checked through the single shared entry point, so
        # an outage or a degradation cannot slip past the authority replay.
        if usability_violation(plan, ladle_id, heat) == "ladle_unavailable":
            outages = plan.outages_of(ladle_id)
            violations.append(Violation(
                heat.heat_id, "ladle_unavailable",
                f"{ladle_id} 在 {heat.blow_at}-{heat.release_at + plan.turnaround_seconds}s 不可用"
                f"（{len(outages)} 段区间）"))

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
    if assume_grade_rule is True or (assume_grade_rule is None and plan.grade_rule != "off"):
        for heat in plan.heats:
            ladle_id = assignments.get(heat.heat_id)
            if not ladle_id or ladle_id not in ladles:
                continue
            if assume_grade_rule is True:
                ok = _grade_acceptable(heat.required_grade, ladles[ladle_id].grade)
                shown = ladles[ladle_id].grade
            else:
                ok = grade_allows(plan, ladle_id, heat.required_grade, blow_at=heat.blow_at)
                shown = plan.grade_of(ladle_id, heat.blow_at)
            if not ok:
                violations.append(Violation(heat.heat_id, "grade_mismatch",
                                            f"{ladle_id} 包况 {shown} 不满足 {heat.required_grade}"))
    return violations


def _converter_ok(heats: list[HeatRecord]) -> bool:
    ordered = sorted(heats, key=lambda heat: (heat.blow_at, heat.heat_id))
    return all(left.blow_at < right.blow_at for left, right in zip(ordered, ordered[1:]))


def analyze_impact(plan: DayPlan, *, window_seconds: int = 10800,
                   assume_grade_rule: bool | None = None,
                   baseline_violations: frozenset[tuple[str, str]] | None = None) -> ImpactReport:
    """Find directly affected heats, propagate along ladle reuse chains, and
    derive the smallest repair scope that also lets neighbours donate a ladle.

    ``baseline_violations`` is the ``{(heat_id, code)}`` set measured *before*
    the disturbance. When supplied, only newly introduced violations count as
    impact, which is what makes the assumed grade rule measurable: a pre-existing
    grade mismatch is not blamed on the downgrade event.
    """
    report = ImpactReport()
    locked = plan.locked()
    report.locked = sorted(locked)

    # 1) Direct impact: replay the baseline against the updated times and state.
    facts: list[Violation] = []
    for violation in replay(plan, plan.baseline, assume_grade_rule=assume_grade_rule):
        if baseline_violations is not None and (violation.heat_id, violation.code) in baseline_violations:
            continue
        if violation.heat_id in locked:
            # Already executed or confirmed: not repairable, so not impact scope.
            facts.append(violation)
            continue
        if violation.heat_id not in report.direct:
            report.direct.append(violation.heat_id)
            report.violations.append(violation)
    report.infeasible_facts = facts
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
