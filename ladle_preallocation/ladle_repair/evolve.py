"""EoH-style evolution of the ladle-allocation score function on real PLAN data.

Fixed skeleton (never evolved): feasibility filter, ordering by start time,
argmax selection, occupancy bookkeeping, and the independent replay check.
Evolved: one score(features) function over the columns in ``features.py``.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

from ..research.rules import load_rule
from .escape import apply_ejection, find_ejection
from .features import COLUMNS, DESCRIPTION, WIDTH, LadleState, build_rows
from .impact import analyze_impact, changed_heats, replay, widen_scope
from .model import DayPlan


@dataclass
class Instance:
    scenario_id: str
    day: str
    plan: DayPlan
    scope: list[str]
    locked: dict[str, str]

    def as_dict(self) -> dict:
        return {"scenario_id": self.scenario_id, "day": self.day,
                "heats": len(self.plan.heats), "scope": len(self.scope), "locked": len(self.locked)}


def build_instances(days: tuple[str, ...], *, pool: str = "tight", snapshots=(2 * 3600, 6 * 3600, 10 * 3600),
                    deltas=(1800, 3600, 5400), kinds=("delay", "release"), limit: int | None = None) -> list[Instance]:
    """Scenarios from the real workbook, using the same generator as the benchmark."""
    from .scenarios import build_scenarios

    scenarios = [s for s in build_scenarios(pool=pool) if s.day in days]
    if snapshots:
        scenarios = [s for s in scenarios if s.snapshot_at in snapshots]
    if deltas:
        scenarios = [s for s in scenarios if s.delta_seconds in deltas]
    if kinds:
        scenarios = [s for s in scenarios if s.kind in kinds]
    instances: list[Instance] = []
    for scenario in scenarios:
        report = analyze_impact(scenario.plan)
        locked = scenario.plan.locked()
        scope = widen_scope(scenario.plan, report.scope, locked, level=1)
        instances.append(Instance(scenario.scenario_id, scenario.day, scenario.plan, scope, locked))
    return instances[:limit] if limit else instances


# ---------------------------------------------------------------------------
# Executor (the fixed skeleton)
# ---------------------------------------------------------------------------


def prune_ladles(plan: DayPlan, keep_count: int) -> DayPlan:
    """Keep only the most-used ladles, drop their baseline bindings, and reopen the day.

    Models resource scarcity: heats whose original ladle disappears become
    unassigned and must be re-decided, which is the regime where an evolved
    rule has something to win.
    """
    from collections import Counter
    from dataclasses import replace

    usage = Counter(plan.baseline.values())
    keep = {ladle_id for ladle_id, _ in usage.most_common(keep_count)}
    # ``replace`` carries every other field (outages, degradations, grade rule)
    # through, so a ladle-side disturbance is never silently dropped here.
    pruned = replace(
        plan,
        ladles=[ladle for ladle in plan.ladles if ladle.ladle_id in keep],
        baseline={h: l for h, l in plan.baseline.items() if l in keep},
        confirmed={h: l for h, l in plan.confirmed.items() if l in keep},
        outages=tuple(o for o in plan.outages if o.ladle_id in keep),
        degraded={l: g for l, g in plan.degraded.items() if l in keep},
        degraded_at={l: t for l, t in plan.degraded_at.items() if l in keep},
    )
    return pruned


def stress_instances(days: tuple[str, ...], keep_count: int, *, pool: str = "tight",
                     limit: int | None = None) -> list[Instance]:
    """Same scenarios, but with a reduced ladle pool and a full re-allocation scope."""
    from .scenarios import build_scenarios

    scenarios = [s for s in build_scenarios(pool=pool) if s.day in days]
    instances: list[Instance] = []
    for scenario in scenarios[:limit] if limit else scenarios:
        plan = prune_ladles(scenario.plan, keep_count)
        locked = plan.locked()
        scope = widen_scope(plan, [], locked, level=2)
        instances.append(Instance(scenario.scenario_id + f"-keep{keep_count}", scenario.day, plan, scope, locked))
    return instances


def repair_with_score(instance: Instance, score: Callable[[np.ndarray], np.ndarray], *,
                      allow_moves: bool = False, log: list | None = None) -> dict[str, str] | None:
    plan = instance.plan
    state = LadleState(plan)
    in_scope = set(instance.scope)
    assignments: dict[str, str] = {}
    for heat in plan.heats:
        if heat.heat_id in in_scope:
            continue
        ladle_id = instance.locked.get(heat.heat_id) or plan.baseline.get(heat.heat_id)
        if ladle_id:
            assignments[heat.heat_id] = ladle_id
            state.book(ladle_id, heat)
    heats = plan.by_id()
    order = sorted((heats[h] for h in instance.scope if h not in instance.locked),
                   key=lambda heat: (heat.blow_at, heat.heat_id))
    for heat in order:
        candidates = [ladle.ladle_id for ladle in plan.ladles if state.free(ladle.ladle_id, heat)]
        if not candidates:
            if not allow_moves:
                return None
            ejection = find_ejection(plan, assignments, heat, locked=instance.locked)
            if ejection is None:
                return None
            # Rebuild the occupancy book after moving the occupants: it is O(n)
            # but ejections are rare, and a stale book would silently admit a clash.
            assignments = apply_ejection(assignments, ejection)
            if log is not None:
                log.append(ejection)
            state = LadleState(plan)
            for heat_id, ladle_id in assignments.items():
                state.book(ladle_id, heats[heat_id])
            candidates = [ladle.ladle_id for ladle in plan.ladles if state.free(ladle.ladle_id, heat)]
            if not candidates:
                return None
        rows = build_rows(plan, state, heat, candidates, baseline=plan.baseline)
        values = np.asarray(score(rows.copy()), dtype=float)
        if values.shape != (len(candidates),) or not np.isfinite(values).all():
            raise ValueError("score_output_invalid")
        chosen = candidates[int(np.argmax(values))]
        assignments[heat.heat_id] = chosen
        state.book(chosen, heat)
    for heat_id, ladle_id in instance.locked.items():
        assignments[heat_id] = ladle_id
    return assignments


def evaluate(code: str, instances: list[Instance]) -> dict:
    started = time.perf_counter()
    try:
        score = load_rule(code, "ladle")
    except (ValueError, SyntaxError) as exc:
        return {"ok": False, "error": type(exc).__name__, "fitness": None}
    changed_total = unassigned = violations = 0
    per_instance = []
    for instance in instances:
        try:
            assignments = repair_with_score(instance, score)
        except (ValueError, TypeError, FloatingPointError) as exc:
            return {"ok": False, "error": str(exc), "fitness": None}
        if assignments is None:
            unassigned += 1
            per_instance.append({"scenario_id": instance.scenario_id, "feasible": False})
            continue
        problems = replay(instance.plan, assignments)
        if problems:
            violations += len(problems)
            per_instance.append({"scenario_id": instance.scenario_id, "feasible": False,
                                 "violations": [p.code for p in problems][:3]})
            continue
        changed = changed_heats(instance.plan.baseline, assignments)
        changed_total += len(changed)
        per_instance.append({"scenario_id": instance.scenario_id, "feasible": True,
                             "changed": len(changed), "heats": len(instance.plan.heats)})
    n = max(1, len(instances))
    fitness = 1000.0 * (unassigned + violations) + changed_total
    return {"ok": True, "fitness": fitness, "mean_changed": changed_total / n,
            "feasible_rate": sum(1 for p in per_instance if p["feasible"]) / n,
            "unassigned": unassigned, "violations": violations,
            "seconds": round(time.perf_counter() - started, 4), "per_instance": per_instance}


# ---------------------------------------------------------------------------
# Baselines expressed as score functions over the SAME feature matrix
# ---------------------------------------------------------------------------

BASELINES = {
    "keep_first": "def score(features):\n    return 1000.0 * features[:, 2] - features[:, 5]\n",
    "max_slack": "def score(features):\n    return features[:, 5]\n",
    "least_load": "def score(features):\n    return -features[:, 4]\n",
    "dead_gap": ("def score(features):\n"
                 "    dead = (features[:, 5] > 0.0) & (features[:, 5] < 0.6)\n"
                 "    return features[:, 5] - 6.0 * dead\n"),
}


# ---------------------------------------------------------------------------
# GP over the same feature matrix (no model calls)
# ---------------------------------------------------------------------------


def gp_leaf(rng: random.Random) -> str:
    leaves = [f"features[:, {i}]" for i in range(WIDTH)]
    return rng.choice(leaves + [str(round(rng.uniform(-3, 3), 3))])


def gp_tree(rng: random.Random, depth: int = 3):
    if depth <= 0 or rng.random() < 0.35:
        return gp_leaf(rng)
    return [rng.choice(["+", "-", "*", "div"]), gp_tree(rng, depth - 1), gp_tree(rng, depth - 1)]


def gp_expr(tree) -> str:
    if isinstance(tree, str):
        return tree
    op, left, right = tree
    a, b = gp_expr(left), gp_expr(right)
    if op == "div":
        return f"(({a})/(1+np.abs({b})))"
    return f"np.clip(({a}){op}({b}), -1000000, 1000000)"


def gp_paths(tree, prefix=()):
    result = [prefix]
    if isinstance(tree, list):
        result += gp_paths(tree[1], prefix + (1,)) + gp_paths(tree[2], prefix + (2,))
    return result


def gp_at(tree, path):
    for index in path:
        tree = tree[index]
    return tree


def gp_replace(tree, path, replacement):
    if not path:
        return replacement
    copy = json.loads(json.dumps(tree))
    node = copy
    for index in path[:-1]:
        node = node[index]
    node[path[-1]] = replacement
    return copy


def evolve_gp(instances: list[Instance], *, budget: int, population: int = 5, parents: int = 2,
              seed: int = 0) -> dict:
    rng = random.Random(seed)
    cache: dict[str, dict] = {}
    history: list[dict] = []
    pool: list[dict] = []

    def assess(code: str) -> dict:
        key = code
        if key not in cache:
            cache[key] = evaluate(code, instances)
        return cache[key]

    for index in range(budget):
        if index < population or not pool:
            tree, operator, selected = gp_tree(rng), "gp_initialize", []
        else:
            selected = rng.choices(pool, weights=[1 / (i + 1) for i in range(len(pool))], k=min(parents, len(pool)))
            if rng.random() < 0.65:
                operator = "gp_crossover"
                donor = gp_at(selected[1]["tree"], rng.choice(gp_paths(selected[1]["tree"]))) if len(selected) > 1 else gp_tree(rng)
            else:
                operator = "gp_mutation"
                donor = gp_tree(rng, 2)
            tree = gp_replace(selected[0]["tree"], rng.choice(gp_paths(selected[0]["tree"])), donor)
        expression = gp_expr(tree)
        code = f"def score(features):\n    return ({expression}) + np.zeros(features.shape[0])\n"
        result = assess(code)
        row = {"id": f"r{len(history):04d}", "operator": operator, "code": code, "tree": tree,
               "parents": [p["id"] for p in selected], "fitness": result.get("fitness"),
               "ok": result["ok"], "mean_changed": result.get("mean_changed"),
               "feasible_rate": result.get("feasible_rate")}
        history.append(row)
        if result["ok"]:
            unique = {p["code"]: p for p in pool + [row]}
            pool = sorted(unique.values(), key=lambda p: (p["fitness"], p["id"]))[:population]
    return {"final": pool[0] if pool else None, "history": history, "cached": len(cache)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="钢包配包评分函数的离线进化（无模型调用）")
    parser.add_argument("--train-days", nargs="+", default=["2026-03-06", "2026-03-07"])
    parser.add_argument("--test-days", nargs="+", default=["2026-03-09"])
    parser.add_argument("--budget", type=int, default=60)
    parser.add_argument("--seeds", type=int, default=2)
    parser.add_argument("--limit", type=int, default=12, help="训练场景上限")
    parser.add_argument("--keep-ladles", type=int, default=0,
                        help="若设置，则只保留最常用的 N 个钢包并全量重配（资源紧张实验）")
    parser.add_argument("--out", default="outputs/ladle_repair_evolution")
    args = parser.parse_args(argv)

    builder = ((lambda days: stress_instances(days, args.keep_ladles, limit=args.limit))
               if args.keep_ladles else (lambda days: build_instances(days, limit=args.limit)))
    train = builder(tuple(args.train_days))
    test = builder(tuple(args.test_days))
    print(json.dumps({"train_instances": len(train), "test_instances": len(test)}, ensure_ascii=False))

    baseline_rows = {}
    for name, code in BASELINES.items():
        baseline_rows[name] = {"train": evaluate(code, train), "test": evaluate(code, test)}
        print(name, "train", baseline_rows[name]["train"].get("mean_changed"),
              "test", baseline_rows[name]["test"].get("mean_changed"),
              "feasible", baseline_rows[name]["test"].get("feasible_rate"))

    runs = []
    for seed in range(args.seeds):
        started = time.perf_counter()
        run = evolve_gp(train, budget=args.budget, seed=seed)
        final = run["final"]
        test_result = evaluate(final["code"], test) if final else {"ok": False}
        runs.append({"seed": seed, "final": final, "test": test_result,
                     "history": run["history"], "cached_evaluations": run["cached"],
                     "seconds": round(time.perf_counter() - started, 2)})
        print("seed", seed, "train fitness", final["fitness"] if final else None,
              "test mean_changed", test_result.get("mean_changed"),
              "feasible", test_result.get("feasible_rate"))

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({
        "features": COLUMNS, "description": DESCRIPTION,
        "train_days": args.train_days, "test_days": args.test_days, "budget": args.budget,
        "baselines": baseline_rows, "runs": runs,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written", out / "results.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
