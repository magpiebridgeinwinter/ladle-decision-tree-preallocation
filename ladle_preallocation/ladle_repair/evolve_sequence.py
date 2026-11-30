"""Evolve a ladle-allocation score function against the consecutive-disturbance objective.

Training fitness = total changed assignments over the sequence + a large penalty
per infeasible sequence. Test on held-out days with unseen seeds.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from pathlib import Path

from ..research.rules import load_rule
from .evolve import BASELINES, gp_at, gp_expr, gp_paths, gp_replace, gp_tree
from .sequence import run_sequence

EVENT_COUNT = 6


def sequence_fitness(code: str, cases: list[tuple[str, int]], *,
                     ladle_events: bool = False, allow_moves: bool = False) -> dict:
    started = time.perf_counter()
    try:
        load_rule(code, "ladle")
    except (ValueError, SyntaxError) as exc:
        return {"ok": False, "error": type(exc).__name__, "fitness": None}
    total_changed = 0
    broken = 0
    per_case = []
    for day, seed in cases:
        try:
            result = run_sequence(day, code, event_count=EVENT_COUNT, seed=seed,
                                  ladle_events=ladle_events, allow_moves=allow_moves)
        except (ValueError, TypeError, FloatingPointError) as exc:
            return {"ok": False, "error": type(exc).__name__, "fitness": None}
        total_changed += result.total_changed
        broken += 0 if result.feasible else 1
        per_case.append({"day": day, "seed": seed, "feasible": result.feasible,
                         "changed": result.total_changed, "steps": len(result.steps)})
    fitness = 1000 * broken + total_changed
    return {"ok": True, "fitness": fitness, "total_changed": total_changed, "broken": broken,
            "per_case": per_case, "seconds": round(time.perf_counter() - started, 3)}


def evolve_sequence(cases: list[tuple[str, int]], *, budget: int, population: int = 5,
                    seed: int = 0, ladle_events: bool = False,
                    allow_moves: bool = False, elite: int = 1) -> dict:
    rng = random.Random(seed)
    cache: dict[str, dict] = {}
    history: list[dict] = []
    pool: list[dict] = []

    def assess(code: str) -> dict:
        if code not in cache:
            cache[code] = sequence_fitness(code, cases, ladle_events=ladle_events,
                                           allow_moves=allow_moves)
        return cache[code]

    for index in range(budget):
        if index < population or not pool:
            tree, operator, selected = gp_tree(rng), "gp_initialize", []
        else:
            selected = rng.choices(pool, weights=[1 / (i + 1) for i in range(len(pool))], k=2)
            if rng.random() < 0.65:
                operator = "gp_crossover"
                donor = gp_at(selected[1]["tree"], rng.choice(gp_paths(selected[1]["tree"])))
            else:
                operator = "gp_mutation"
                donor = gp_tree(rng, 2)
            tree = gp_replace(selected[0]["tree"], rng.choice(gp_paths(selected[0]["tree"])), donor)
        code = f"def score(features):\n    return ({gp_expr(tree)}) + np.zeros(features.shape[0])\n"
        result = assess(code)
        row = {"id": f"r{len(history):04d}", "operator": operator, "tree": tree, "code": code,
               "parents": [p["id"] for p in selected], "fitness": result.get("fitness"),
               "ok": result["ok"], "total_changed": result.get("total_changed"),
               "broken": result.get("broken")}
        history.append(row)
        if result["ok"]:
            unique = {p["code"]: p for p in pool + [row]}
            pool = sorted(unique.values(), key=lambda p: (p["fitness"], p["id"]))[:population]
    return {"final": pool[0] if pool else None, "history": history, "evaluations": len(cache)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="连续扰动下的配包规则进化")
    parser.add_argument("--train", nargs="+", default=["2026-03-06:0", "2026-03-06:1", "2026-03-07:0"])
    parser.add_argument("--test", nargs="+", default=["2026-03-09:0", "2026-03-09:1", "2026-03-10:0"])
    parser.add_argument("--budget", type=int, default=40)
    parser.add_argument("--seeds", type=int, default=1)
    parser.add_argument("--ladle-events", action="store_true",
                        help="扰动混合钢包侧事件（不可用/损坏/降级），而非只推迟")
    parser.add_argument("--allow-moves", action="store_true",
                        help="执行器启用腾挪")
    parser.add_argument("--conditions", action="store_true",
                        help="四条规则在四种条件下对照后停，不做进化")
    parser.add_argument("--out", default="outputs/ladle_repair_sequence")
    args = parser.parse_args(argv)

    def parse(items):
        return [(item.split(":")[0], int(item.split(":")[1])) for item in items]

    train, test = parse(args.train), parse(args.test)
    print(json.dumps({"train": train, "test": test, "event_count": EVENT_COUNT}, ensure_ascii=False))

    baselines = {}
    for name, code in BASELINES.items():
        kwargs = {"ladle_events": args.ladle_events, "allow_moves": args.allow_moves}
        baselines[name] = {"train": sequence_fitness(code, train, **kwargs),
                           "test": sequence_fitness(code, test, **kwargs)}
        print(f"{name:12s} train={baselines[name]['train'].get('total_changed')} "
              f"broken={baselines[name]['train'].get('broken')} | "
              f"test={baselines[name]['test'].get('total_changed')} "
              f"broken={baselines[name]['test'].get('broken')}")

    runs = []
    for seed in range(args.seeds):
        run = evolve_sequence(train, budget=args.budget, seed=seed,
                              ladle_events=args.ladle_events, allow_moves=args.allow_moves)
        final = run["final"]
        test_result = (sequence_fitness(final["code"], test, ladle_events=args.ladle_events,
                                        allow_moves=args.allow_moves) if final else {"ok": False})
        runs.append({"seed": seed, "final": final, "test": test_result,
                     "history": run["history"], "evaluations": run["evaluations"]})
        print(f"seed {seed} train={final['fitness'] if final else None} "
              f"test={test_result.get('total_changed')} broken={test_result.get('broken')}")

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps({
        "event_count": EVENT_COUNT, "ladle_events": args.ladle_events,
        "allow_moves": args.allow_moves, "baselines": baselines, "runs": runs,
        "feature_columns": __import__("ladle_preallocation.ladle_repair.features", fromlist=["COLUMNS"]).COLUMNS,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written", out / "results.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
