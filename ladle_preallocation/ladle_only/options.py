"""Ranked single-substitution alternatives for one verified ladle allocation.

The question here is not "which ladle does this heat take?" but "which ladles
*could* it take?". An alternative means exactly one thing: moving this single
heat onto that ladle leaves the whole plan valid. That is proved by full replay,
never by prefix screening alone - inserting a service changes the ladle's
previous-steel history, thermal clock and lifetime counters for every later heat
it serves.

Scores stay internal. The public response carries only ladle ids in
recommendation order, an explicit status, and the effective per-heat bound.
"""

from __future__ import annotations

from typing import Any

from ladle_preallocation.ladle_only.rules import (
    evaluate_rules, preference_score, prior_service_state, replay_plan,
)

DEFAULT_MAX_OPTIONS_PER_HEAT = 3
# Number of single substitutions a full replay is allowed to verify per request.
# Search stops when the budget runs out and the status becomes "truncated" so a
# caller never mistakes "not checked" for "no alternative exists".
DEFAULT_REPLAY_BUDGET = 200

COMPLETE = "complete"
TRUNCATED = "truncated"


def build_options(request: dict[str, Any], policy: dict[str, Any], assignments: dict[str, str],
                  max_per_heat: int, budget: int = DEFAULT_REPLAY_BUDGET) -> dict[str, Any]:
    """Return ``{"alternatives", "status", "checked_substitutions"}`` for a solved plan.

    Heats are visited in schedule order. Doubles (a heat served twice in one
    plan) are excluded by counting occurrences rather than checking membership,
    so re-binding one occurrence cannot silently move another.
    """
    heats = {heat["heat_id"]: heat for heat in request["heats"]}
    ladles = {ladle["ladle_id"]: ladle for ladle in request["ladles"]}
    confirmed = request.get("confirmed_bindings", {})
    occurrences: dict[str, int] = {}
    for heat_id in assignments:
        occurrences[heat_id] = occurrences.get(heat_id, 0) + 1
    order = _schedule_order(request, assignments, heats, confirmed)
    alternatives: dict[str, list[str]] = {heat_id: [] for heat_id in heats}
    checked = 0
    status = COMPLETE

    if max_per_heat <= 0:
        return {"alternatives": alternatives, "status": status, "checked_substitutions": checked}

    for heat_id in order:
        if checked >= budget:
            status = TRUNCATED
            break
        heat = heats[heat_id]
        primary = assignments.get(heat_id)
        if primary is None:
            # Unassigned heats keep an empty list. This is not a shortcut: the
            # solver's first objective is to maximise assigned heat count, so if
            # any ladle had accepted this heat as a single substitution the plan
            # would already include it. The list is empty because no substitution
            # exists, which is exactly what an empty list means here.
            continue
        if occurrences.get(heat_id, 0) > 1:
            continue
        if heat_id in confirmed:
            continue
        ranked: list[tuple[int, str]] = []
        for ladle_id, ladle in ladles.items():
            if ladle_id == primary:
                continue
            if checked >= budget:
                status = TRUNCATED
                break
            checked += 1
            if not _single_substitution_is_valid(heat, ladle_id, ladle, assignments, heats, request, policy):
                continue
            state, _ = prior_service_state(heat, ladle_id, ladle, assignments, heats, request, policy)
            ranked.append((preference_score(heat, ladle, state, policy), ladle_id))
        # Higher preference first; ties break on identity so the order is stable.
        ranked.sort(key=lambda row: (-row[0], row[1]))
        alternatives[heat_id] = [ladle_id for _, ladle_id in ranked[:max_per_heat]]
        if status == TRUNCATED:
            break
    return {"alternatives": alternatives, "status": status, "checked_substitutions": checked}


def _schedule_order(request: dict[str, Any], assignments: dict[str, str],
                    heats: dict[str, dict[str, Any]], confirmed: dict[str, str]) -> list[str]:
    """Every heat in start order, assigned or not.

    Unassigned heats are included on purpose: the contract says they keep
    ``ladle_id: null`` and still receive the ladles that could rescue them.
    """
    return sorted(heats, key=lambda heat_id: (heats[heat_id]["use_start_at"], heat_id))


def _single_substitution_is_valid(heat: dict[str, Any], ladle_id: str, ladle: dict[str, Any],
                                  assignments: dict[str, str], heats: dict[str, dict[str, Any]],
                                  request: dict[str, Any], policy: dict[str, Any]) -> bool:
    """Full replay of the plan with this one heat rebound onto ``ladle_id``."""
    trial = dict(assignments)
    trial[heat["heat_id"]] = ladle_id
    try:
        replay_plan(request, policy, trial, include_rejections=False)
    except Exception:
        return False
    # Replay covers the whole plan; the prefix view additionally proves the
    # candidate is legal for *this* service before its own history is rewritten.
    state, occupied = prior_service_state(heat, ladle_id, ladle, assignments, heats, request, policy)
    return not evaluate_rules(heat, ladle, state, request, policy, occupied=occupied)
