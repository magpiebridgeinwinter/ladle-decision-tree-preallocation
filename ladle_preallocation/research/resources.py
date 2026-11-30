"""Fixed-plan allocation research with explicit conservative occupation intervals."""
from __future__ import annotations

from copy import deepcopy
import math
import random
from typing import Any, Callable

import numpy as np

from ladle_preallocation.decision_tree.constraints import expected_arrival, validate_assignment
from ladle_preallocation.decision_tree.scoring import score_candidate

from .binpacking import checked_scores

CURRENT_RULE = "def score(features):\n    return features[:, 0]\n"
DISTANCE_RULE = "def score(features):\n    return -features[:, 1]\n"
PRESSURE_RULE = "def score(features):\n    return -features[:, 4] * 1000000 - features[:, 1]\n"
DESCRIPTION = (
    "Fixed production plan ladle/crane allocation. Generate def score(features). "
    "features is an Nx5 numeric array of feasible candidates: columns [current_rule_score, "
    "pickup_travel_seconds, deadline_slack_seconds, prior_crane_transported_tonnes, "
    "overlapping_future_resource_pressure]. First argmax selects a candidate. "
    "Higher pressure means fewer future alternatives if this candidate is occupied. "
    "Return N finite scores. Fixed order, times, routes and occupation calendars cannot change. "
    "Completion is primary, travel and baseline assignment changes secondary. "
    "This is a synthetic conservative occupation model, not measured crane motion. np supplied."
)


def overlaps(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return max(a[0], b[0]) < min(a[1], b[1])


def interval(heat: dict, resource: str) -> tuple[float, float]:
    return float(heat["resource_start"]), float(heat[f"{resource}_release"])


def validate_scenario(scenario: dict) -> None:
    for kind, key in (("heats", "heat_id"), ("ladles", "ladle_id"), ("cranes", "crane_id")):
        if not isinstance(scenario.get(kind), list) or not scenario[kind]:
            raise ValueError("resource_input_required")
        ids = [str(x[key]) for x in scenario[kind]]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate_input_id")
    starts = []
    for heat in scenario["heats"]:
        required = ("resource_start", "ladle_release", "crane_release", "window_start", "window_end", "refining_route")
        if any(key not in heat for key in required):
            raise ValueError("explicit_fixed_plan_occupation_required")
        values = [float(heat[k]) for k in required[:-1]]
        if not all(math.isfinite(v) for v in values):
            raise ValueError("nonfinite_time")
        start = float(heat["resource_start"])
        if start != float(heat["window_start"]) or float(heat["window_end"]) < start:
            raise ValueError("resource_start_must_match_fixed_window_start")
        if any(interval(heat, resource)[1] <= start for resource in ("ladle", "crane")):
            raise ValueError("invalid_occupation_interval")
        if interval(heat, "crane")[1] > interval(heat, "ladle")[1]:
            raise ValueError("crane_release_after_ladle_release")
        starts.append(start)
    if starts != sorted(starts):
        raise ValueError("fixed_order_must_be_chronological")
    for resource in scenario["ladles"] + scenario["cranes"]:
        if not math.isfinite(float(resource["position_m"])):
            raise ValueError("finite_resource_position_required")
    for crane in scenario["cranes"]:
        if float(crane["speed_mps"]) <= 0 or not math.isfinite(float(crane["speed_mps"])):
            raise ValueError("positive_crane_speed_required")


def state_for(scenario: dict) -> dict:
    return {"ladle": {str(l["ladle_id"]): [] for l in scenario["ladles"]},
            "crane": {str(c["crane_id"]): [] for c in scenario["cranes"]},
            "positions": {str(c["crane_id"]): float(c["position_m"]) for c in scenario["cranes"]},
            "loads": {str(c["crane_id"]): float(c.get("current_load_tonnes", 0)) for c in scenario["cranes"]},
            "transported": {str(c["crane_id"]): 0.0 for c in scenario["cranes"]}}


def candidate_errors(heat: dict, ladle: dict, crane: dict, state: dict) -> list[str]:
    lid, cid = str(ladle["ladle_id"]), str(crane["crane_id"])
    errors = validate_assignment(heat, ladle, crane, state["loads"])
    for resource, key in (("ladle", lid), ("crane", cid)):
        if any(overlaps(interval(heat, resource), booked) for booked in state[resource][key]):
            errors.append(resource + "_occupation")
    if expected_arrival(heat, ladle, crane) > float(heat["crane_release"]):
        errors.append("transport_exceeds_crane_occupation")
    if crane.get("state") in {"offline", "unavailable", "maintenance"}:
        errors.append("crane_state")
    return errors


def future_pressure(heat: dict, ladle: dict, crane: dict, future: list[dict], scenario: dict, state: dict) -> float:
    pressure = 0.0
    for demand in future:
        choices = []
        for l in scenario["ladles"]:
            for c in scenario["cranes"]:
                future_crane = {**c, "position_m": state["positions"][str(c["crane_id"])]}
                if not candidate_errors(demand, l, future_crane, state):
                    blocked = (str(l["ladle_id"]) == str(ladle["ladle_id"]) and overlaps(interval(heat, "ladle"), interval(demand, "ladle"))) or (
                        str(c["crane_id"]) == str(crane["crane_id"]) and overlaps(interval(heat, "crane"), interval(demand, "crane")))
                    choices.append(blocked)
        if choices:
            lost = sum(choices)
            pressure += lost / max(1, len(choices)-lost)
    return pressure


def book(heat: dict, ladle: dict, crane: dict, state: dict) -> None:
    lid, cid = str(ladle["ladle_id"]), str(crane["crane_id"])
    state["ladle"][lid].append(interval(heat, "ladle"))
    state["crane"][cid].append(interval(heat, "crane"))
    state["positions"][cid] = float(ladle["position_m"])
    state["transported"][cid] += float(ladle.get("weight_tonnes", 0))


def allocate(score: Callable, scenario: dict) -> list[dict]:
    validate_scenario(scenario)
    state = state_for(scenario)
    result = []
    for index, heat in enumerate(scenario["heats"]):
        options, features = [], []
        for ladle in sorted(scenario["ladles"], key=lambda l: str(l["ladle_id"])):
            for crane in sorted(scenario["cranes"], key=lambda c: str(c["crane_id"])):
                c = {**crane, "position_m": state["positions"][str(crane["crane_id"])]}
                if candidate_errors(heat, ladle, c, state):
                    continue
                travel = expected_arrival(heat, ladle, c) - float(heat["resource_start"])
                cid = str(c["crane_id"])
                options.append((ladle, c))
                features.append([score_candidate(heat, ladle, c, state["transported"], scenario["ladles"]),
                                 travel, float(heat["window_end"]) - expected_arrival(heat, ladle, c),
                                 state["transported"][cid], future_pressure(heat, ladle, c, scenario["heats"][index+1:], scenario, state)])
        row = {"heat_id": str(heat["heat_id"]), "ladle_id": None, "crane_id": None}
        if options:
            matrix = np.asarray(features, dtype=float)
            # Rules see a copy of numeric features, not mutable plan dictionaries.
            scores = checked_scores(score(matrix.copy()), (len(options),))
            chosen = int(np.argmax(scores))
            ladle, crane = options[chosen]
            row.update(ladle_id=str(ladle["ladle_id"]), crane_id=str(crane["crane_id"]),
                       expected_arrival_seconds=expected_arrival(heat, ladle, crane),
                       feature_values=features[chosen])
            book(heat, ladle, crane, state)
        result.append(row)
    return result


def replay(scenario: dict, assignments: list[dict]) -> dict[str, Any]:
    """Reconstruct from source IDs, never trust submitted times or successful flags."""
    validate_scenario(scenario)
    state = state_for(scenario)
    ladles = {str(l["ladle_id"]): l for l in scenario["ladles"]}
    cranes = {str(c["crane_id"]): c for c in scenario["cranes"]}
    expected_ids = {str(h["heat_id"]) for h in scenario["heats"]}
    rows, violations = {}, []
    for row in assignments:
        hid = str(row.get("heat_id", ""))
        if hid in rows or hid not in expected_ids:
            violations.append({"heat_id": hid, "errors": ["duplicate_or_unknown_heat"]})
        rows[hid] = row
    completed, travel_total, changes = 0, 0.0, 0
    baseline = scenario.get("baseline", {})
    for heat in scenario["heats"]:
        hid = str(heat["heat_id"])
        row = rows.get(hid)
        if row is None:
            violations.append({"heat_id": hid, "errors": ["missing_heat"]})
            continue
        errors = []
        for key in ("window_start", "window_end", "resource_start", "ladle_release", "crane_release", "refining_route", "pour_at"):
            if key in row and row[key] != heat.get(key):
                errors.append("fixed_plan_changed:" + key)
        lid, cid = row.get("ladle_id"), row.get("crane_id")
        if lid is None and cid is None:
            if errors:
                violations.append({"heat_id": hid, "errors": errors})
            if hid in baseline and baseline[hid] != [None, None]:
                changes += 1
            continue
        if str(lid) not in ladles or str(cid) not in cranes:
            violations.append({"heat_id": hid, "errors": errors + ["unknown_resource"]})
            continue
        ladle = ladles[str(lid)]
        crane = {**cranes[str(cid)], "position_m": state["positions"][str(cid)]}
        errors += candidate_errors(heat, ladle, crane, state)
        arrival = expected_arrival(heat, ladle, crane)
        if "expected_arrival_seconds" in row and row["expected_arrival_seconds"] != arrival:
            errors.append("arrival_not_reconstructed")
        if errors:
            violations.append({"heat_id": hid, "errors": errors})
            continue
        completed += 1
        travel_total += arrival - float(heat["resource_start"])
        if hid in baseline and [str(lid), str(cid)] != baseline[hid]:
            changes += 1
        book(heat, ladle, crane, state)
    n = len(expected_ids)
    return {"valid": not violations, "completed": completed, "heat_count": n,
            "completion_ratio": completed/n, "pickup_travel_seconds": travel_total,
            "assignment_changes": changes, "violations": violations,
            "lexicographic_key": [-completed, travel_total, changes],
            "limitations": "conservative source-specified occupation; pickup travel only; no trajectory/interference simulation"}


def evaluate(score: Callable, scenarios: list[dict]) -> dict:
    if not scenarios:
        raise ValueError("empty_scenarios")
    rows = []
    for scenario in scenarios:
        assignments = allocate(score, deepcopy(scenario))
        metrics = replay(scenario, assignments)
        if not metrics["valid"]:
            raise ValueError("independent_replay_failed")
        n = metrics["heat_count"]
        max_travel = sum(float(h["window_end"])-float(h["window_start"]) for h in scenario["heats"])
        # Across the suite one extra completion outweighs all secondary penalties.
        rows.append({"id": scenario["id"], **metrics, "assignments": assignments,
                     "secondary": (0.75*metrics["pickup_travel_seconds"]/max(1, max_travel) +
                                   0.25*metrics["assignment_changes"]/n)})
    total_heats = sum(r["heat_count"] for r in rows)
    total_completed = sum(r["completed"] for r in rows)
    secondary = sum(r["secondary"] for r in rows) / len(rows)
    return {"fitness": total_heats-total_completed + 0.49*secondary, "fitness_direction": "minimize",
            "completed": total_completed, "heat_count": total_heats,
            "pickup_travel_seconds": sum(r["pickup_travel_seconds"] for r in rows),
            "assignment_changes": sum(r["assignment_changes"] for r in rows), "instances": rows}


def synthetic_scenario(seed: int) -> dict:
    rng = random.Random(seed)
    offset = rng.randint(0, 1000000)
    spacing = rng.randint(8, 16)
    heats = [{"heat_id": f"H{i}", "required_grade": grade, "enforce_grade": True, "refining_route": "BOF-CC",
              "resource_start": offset+i*spacing, "window_start": offset+i*spacing, "window_end": offset+i*spacing+20,
              "crane_release": offset+i*spacing+8, "ladle_release": offset+i*spacing+spacing*rng.randint(3, 5)}
             for i, grade in enumerate(["1", "4", "1", "4", "1", "4"])]
    ladles = [{"ladle_id": f"L{i}", "grade": grade, "weight_tonnes": 10, "empty_ladle_weight_tonnes": 130,
               "position_m": float(position), "state": "available", "age_seconds": 0, "max_age_seconds": 100}
              for i, (grade, position) in enumerate([("4", 0), ("1", 30), ("1", 50), ("4", 40)])]
    cranes = [{"crane_id": f"C{i}", "position_m": float(i*50), "speed_mps": 10,
               "max_load_tonnes": 300, "current_load_tonnes": 0, "limit_0_m": 0,
               "limit_1_m": 100, "safe_distance_m": 0} for i in range(2)]
    scenario = {"id": f"synthetic-{seed}", "source": "synthetic_explicit_occupation_not_industrial",
                "heats": heats, "ladles": ladles, "cranes": cranes}
    baseline_rows = allocate(lambda features: features[:, 0], scenario)
    scenario["baseline"] = {r["heat_id"]: [r["ladle_id"], r["crane_id"]] for r in baseline_rows}
    return scenario


def synthetic_suite(seed=20261020, count=3) -> dict:
    return {partition: [synthetic_scenario(seed+index*1000+i) for i in range(count)]
            for index, partition in enumerate(("train", "validation", "test"))}
