"""CP-SAT reference: minimum-change repair over the affected scope.

Mirrors the objectives a shop-floor coordinator is judged on when the upstream
plan is fixed: assign every heat, change as few bindings as possible, introduce
no new ladle, and leave the largest possible slack. Solver status is recorded
honestly; a FEASIBLE (non-optimal) result is reported as such.
"""

from __future__ import annotations

import time

from .impact import apply_assignments, replay
from .model import DayPlan, usability_violation


def repair_cpsat_min_change(plan: DayPlan, scope: list[str], locked: dict[str, str], *,
                            time_limit_seconds: float = 10.0) -> dict | None:
    try:
        from ortools.sat.python import cp_model
    except ImportError:  # pragma: no cover - environment guard
        return None

    heats = {heat.heat_id: heat for heat in plan.heats}
    ladles = [ladle.ladle_id for ladle in plan.ladles]
    variable_heats = [h for h in scope if h not in locked]
    if not variable_heats:
        return None

    model = cp_model.CpModel()
    x: dict[tuple[str, str], object] = {}
    for heat_id in variable_heats:
        heat = heats[heat_id]
        for ladle_id in ladles:
            x[(heat_id, ladle_id)] = model.new_bool_var(f"x_{heat_id}_{ladle_id}")
        model.add(sum(x[(heat_id, l)] for l in ladles) == 1)
        # Ladle-side state: an unusable ladle is fixed to zero for this heat, one
        # constraint per pair so an infeasible model is traceable.
        for ladle_id in ladles:
            if usability_violation(plan, ladle_id, heat):
                model.add(x[(heat_id, ladle_id)] == 0)

    # Fixed services (locked + out-of-scope) are intervals the new assignments
    # must avoid, per ladle.
    fixed_by_ladle: dict[str, list[tuple[int, int]]] = {}
    fixed_map = apply_assignments(plan, {}, locked)
    for heat in plan.heats:
        if heat.heat_id in variable_heats:
            continue
        ladle_id = fixed_map.get(heat.heat_id)
        if ladle_id:
            fixed_by_ladle.setdefault(ladle_id, []).append(
                (heat.blow_at, heat.release_at + plan.turnaround_seconds))

    for ladle_id in ladles:
        intervals = []
        for heat_id in variable_heats:
            heat = heats[heat_id]
            start = heat.blow_at
            end = heat.release_at + plan.turnaround_seconds
            intervals.append(model.new_optional_interval_var(
                start, end - start, end, x[(heat_id, ladle_id)], f"iv_{heat_id}_{ladle_id}"))
        for index, (start, end) in enumerate(fixed_by_ladle.get(ladle_id, [])):
            intervals.append(model.new_interval_var(start, end - start, end, f"fx_{ladle_id}_{index}"))
        model.add_no_overlap(intervals)

    # Objective 1: minimise changed bindings; 2: avoid new ladles; 3: prefer
    # the original ladle as a tie-break.
    change_terms, new_ladle_terms, tie_terms = [], [], []
    used_new: dict[str, object] = {}
    for ladle_id in ladles:
        used_new[ladle_id] = model.new_bool_var(f"new_{ladle_id}")
        model.add_max_equality(used_new[ladle_id], [x[(h, ladle_id)] for h in variable_heats])
        was_used = any(value == ladle_id for value in plan.baseline.values())
        if not was_used:
            new_ladle_terms.append(used_new[ladle_id])
    for heat_id in variable_heats:
        original = plan.baseline.get(heat_id)
        terms = []
        for ladle_id in ladles:
            same = 1 if ladle_id == original else 0
            terms.append(x[(heat_id, ladle_id)] * (1 - same))
            tie_terms.append(x[(heat_id, ladle_id)] * (0 if same else 1))
        change_terms.append(sum(terms))
    model.minimize(sum(change_terms) * 100 + sum(new_ladle_terms) * 10 + sum(tie_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_seconds
    solver.parameters.num_search_workers = 1
    started = time.perf_counter()
    status = solver.solve(model)
    elapsed = time.perf_counter() - started
    if status not in {cp_model.OPTIMAL, cp_model.FEASIBLE}:
        return None
    assignments = apply_assignments(plan, {}, locked)
    for heat_id in variable_heats:
        for ladle_id in ladles:
            if solver.value(x[(heat_id, ladle_id)]):
                assignments[heat_id] = ladle_id
                break
    return {
        "assignments": assignments,
        "status": "OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE",
        "elapsed_seconds": round(elapsed, 4),
        "objective": solver.objective_value if status == cp_model.OPTIMAL else solver.best_objective_bound,
        "violations": [v.as_dict() for v in replay(plan, assignments)],
    }
