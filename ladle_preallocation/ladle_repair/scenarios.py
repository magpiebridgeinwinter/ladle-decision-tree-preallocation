"""Scenario generation and the experiment driver for the repair prototype.

Scenarios are built from the real PLAN workbook by postponing heats and
lengthening releases. No ladle attribute is invented: grade, ladle identity,
times and reuse chains all come from the workbook.
"""

from __future__ import annotations

import json
import random
import statistics
import time
from dataclasses import dataclass, field
from pathlib import Path

from .baseline import repair_greedy, repair_keep_first, repair_max_slack, score_repair
from .cpsat_repair import repair_cpsat_min_change
from .impact import analyze_impact, replay, slack_profile, widen_scope
from .model import DayPlan, delay_heat, extend_release, load_day_plan

DAYS = ("2026-03-06", "2026-03-07", "2026-03-08", "2026-03-09")

# Earliest-start snapshot: 02:00 means no heat has been executed yet and the
# whole day is repairable. Later snapshots create executed facts.
SNAPSHOTS = (2 * 3600, 6 * 3600, 10 * 3600)


@dataclass
class Scenario:
    scenario_id: str
    day: str
    kind: str
    delta_seconds: int
    snapshot_at: int
    plan: DayPlan
    pool: str = "random"

    def as_dict(self) -> dict:
        return {
            "scenario_id": self.scenario_id,
            "day": self.day,
            "kind": self.kind,
            "delta_minutes": round(self.delta_seconds / 60),
            "snapshot_at": self.snapshot_at,
            "pool": self.pool,
            "heats": len(self.plan.heats),
            "ladles": len(self.plan.ladles),
        }


def _eligible(plan: DayPlan, snapshot_at: int) -> list[str]:
    """Heats that start after the snapshot and are not the final heat on their converter."""
    heats = plan.by_id()
    last_on_converter: dict[str, int] = {}
    for heat in plan.heats:
        last_on_converter[heat.converter] = max(last_on_converter.get(heat.converter, 0), heat.blow_at)
    return [h.heat_id for h in plan.heats
            if h.blow_at >= snapshot_at and h.blow_at < last_on_converter[h.converter]]


def _tight_candidates(plan: DayPlan, snapshot_at: int) -> list[str]:
    """Heats whose successor on the same ladle has the least slack.

    Real inter-use slack is large (median ~62 min), so uniformly random
    postponements mostly change nothing. Reporting both pools keeps that finding
    visible instead of hiding it behind a curated grid.
    """
    eligible = set(_eligible(plan, snapshot_at))
    heats = plan.by_id()
    chains: dict[str, list] = {}
    for heat in plan.heats:
        ladle_id = plan.baseline.get(heat.heat_id)
        if ladle_id:
            chains.setdefault(ladle_id, []).append(heat)
    slack: dict[str, int] = {}
    for services in chains.values():
        services.sort(key=lambda heat: heat.blow_at)
        for earlier, later in zip(services, services[1:]):
            # Keyed by the PREDECESSOR: postponing or delaying its release is what
            # eats the successor's slack. Keying by the successor finds heats
            # whose own delay changes nothing.
            slack[earlier.heat_id] = min(slack.get(earlier.heat_id, 10 ** 9),
                                         later.blow_at - (earlier.release_at + plan.turnaround_seconds))
    ranked = sorted((h for h in slack if h in eligible), key=lambda h: slack[h])
    return ranked


def build_scenarios(seed: int = 7, *, per_day: int = 6, pool: str = "both") -> list[Scenario]:
    """Scenarios come from two pools: uniformly random heats, and heats whose
    reuse chain has the least slack. ``pool`` selects one or both."""
    rng = random.Random(seed)
    scenarios: list[Scenario] = []
    for day in DAYS:
        for snapshot in SNAPSHOTS:
            plan = load_day_plan(_plan_path(), day, snapshot_at=snapshot)
            eligible = _eligible(plan, snapshot)
            tight = _tight_candidates(plan, snapshot)
            if len(eligible) < 3 or len(tight) < 3:
                continue
            for delta in (1800, 3600, 5400):
                for kind in ("delay", "release"):
                    if pool in {"both", "random"}:
                        heat_id = rng.choice(eligible)
                        scenario_plan = (delay_heat(plan, heat_id, delta) if kind == "delay"
                                         else extend_release(plan, heat_id, delta))
                        scenarios.append(Scenario(
                            scenario_id=f"{day}-s{snapshot // 3600}-random-{kind}-{delta // 60}-{heat_id}",
                            day=day, kind=kind, delta_seconds=delta,
                            snapshot_at=snapshot, plan=scenario_plan, pool="random"))
                    if pool in {"both", "tight"}:
                        heat_id = tight[(delta // 1800 - 1) % len(tight)]
                        scenario_plan = (delay_heat(plan, heat_id, delta) if kind == "delay"
                                         else extend_release(plan, heat_id, delta))
                        scenarios.append(Scenario(
                            scenario_id=f"{day}-s{snapshot // 3600}-tight-{kind}-{delta // 60}-{heat_id}",
                            day=day, kind=kind, delta_seconds=delta,
                            snapshot_at=snapshot, plan=scenario_plan, pool="tight"))
    return scenarios


def _plan_path() -> Path:
    return Path(__file__).resolve().parents[2] / "data/PLAN(1)_预配包输入.xlsx"


def _best_over_levels(run, plan: DayPlan, base_scope: list[str], locked: dict[str, str]):
    """Run one method at every scope level and keep the lexicographically best.

    Every method gets the same widening ladder, so a difference in outcomes
    reflects the rule, not a different amount of search room.
    """
    best = None
    total = 0.0
    for level in (0, 1, 2):
        scope = widen_scope(plan, base_scope, locked, level=level)
        started = time.perf_counter()
        assignments = run(plan, scope, locked)
        total += time.perf_counter() - started
        if assignments is None:
            continue
        changed = sum(1 for heat_id, ladle_id in assignments.items()
                      if plan.baseline.get(heat_id) != ladle_id)
        key = (changed, level)
        if best is None or key < best[0]:
            best = (key, assignments, level)
    if best is None:
        return None, 2, total
    return best[1], best[2], total


METHODS = {
    "keep_first": repair_keep_first,
    "max_slack": repair_max_slack,
    "greedy": repair_greedy,
}


def run_scenario(scenario: Scenario, *, window_seconds: int = 10800,
                 cpsat_limit: float = 5.0) -> dict:
    plan = scenario.plan
    started = time.perf_counter()
    impact = analyze_impact(plan, window_seconds=window_seconds)
    impact_seconds = time.perf_counter() - started
    locked = plan.locked()
    baseline_before = dict(plan.baseline)
    baseline_replay = replay(plan, baseline_before)

    result: dict = {
        **scenario.as_dict(),
        "impact": impact.as_dict(),
        "impact_seconds": round(impact_seconds, 5),
        "baseline_violations": [v.as_dict() for v in baseline_replay],
        "baseline_slack": slack_profile(plan, baseline_before),
        "methods": {},
    }
    if not impact.scope:
        result["note"] = "无受影响炉次"
        return result

    for name, repair in METHODS.items():
        assignments, level, elapsed = _best_over_levels(repair, plan, impact.scope, locked)
        if assignments is None:
            result["methods"][name] = {"feasible": False, "reason": "no_feasible_candidate",
                                       "seconds": round(elapsed, 5), "scope_level": level}
            continue
        scored = score_repair(plan, baseline_before, assignments)
        scored.update({"seconds": round(elapsed, 5), "scope_level": level,
                       "slack": slack_profile(plan, assignments)})
        result["methods"][name] = scored

    started = time.perf_counter()
    solved = None
    best_key = None
    best_level = 2
    for level in (0, 1, 2):
        scope = widen_scope(plan, impact.scope, locked, level=level)
        attempt = repair_cpsat_min_change(plan, scope, locked, time_limit_seconds=cpsat_limit)
        if attempt is None:
            continue
        changed = sum(1 for heat_id, ladle_id in attempt["assignments"].items()
                      if plan.baseline.get(heat_id) != ladle_id)
        key = (changed, level)
        if best_key is None or key < best_key:
            best_key, solved = key, attempt
    level = best_level if solved is None else best_key[1]
    elapsed = time.perf_counter() - started
    if solved is None:
        result["methods"]["cpsat"] = {"feasible": False, "reason": "no_solution_in_budget",
                                      "seconds": round(elapsed, 5), "scope_level": 2}
    else:
        scored = score_repair(plan, baseline_before, solved["assignments"])
        scored.update({"seconds": round(solved["elapsed_seconds"], 5), "status": solved["status"],
                       "scope_level": level, "slack": slack_profile(plan, solved["assignments"]),
                       "violations": solved["violations"]})
        result["methods"]["cpsat"] = scored
    return result


def summarize(rows: list[dict]) -> dict:
    """Per-method rates plus a head-to-head on the common feasible subset.

    Mixing a scaled average across infeasible runs hides failures, so the
    comparison is restricted to scenarios every method solved; failure rates are
    reported separately and never averaged into the change count.
    """
    names = list(METHODS) + ["cpsat"]
    assisted = [row for row in rows if row.get("methods")]
    summary: dict = {"scenarios": len(rows), "scenarios_with_impact": len(assisted), "methods": {}}
    for name in names:
        entries = [row["methods"][name] for row in assisted if name in row["methods"]]
        feasible = [e for e in entries if e.get("feasible")]
        summary["methods"][name] = {
            "runs": len(entries),
            "feasible_rate": round(len(feasible) / len(entries), 3) if entries else None,
            "mean_changed_feasible": round(statistics.fmean(e["changed_count"] for e in feasible), 2) if feasible else None,
            "max_changed": max((e["changed_count"] for e in feasible), default=None),
            "mean_seconds": round(statistics.fmean(e["seconds"] for e in entries), 4) if entries else None,
            "max_seconds": round(max((e["seconds"] for e in entries), default=0), 4),
            "mean_slack_min": round(statistics.fmean(e["slack"]["min"] for e in feasible), 1) if feasible else None,
            "optimal_share": (round(sum(1 for e in feasible if e.get("status") == "OPTIMAL") / len(feasible), 3)
                              if name == "cpsat" and feasible else None),
            "mean_scope_level": round(statistics.fmean(e["scope_level"] for e in feasible), 2) if feasible else None,
        }
    common = [row for row in assisted if all(row["methods"].get(n, {}).get("feasible") for n in names)]
    summary["common_feasible_scenarios"] = len(common)
    if common:
        summary["head_to_head"] = {
            name: {
                "mean_changed": round(statistics.fmean(row["methods"][name]["changed_count"] for row in common), 3),
                "mean_slack_min": round(statistics.fmean(row["methods"][name]["slack"]["min"] for row in common), 1),
            } for name in names
        }
        base = "cpsat"
        summary["head_to_head"]["cpsat_better_than"] = {
            name: sum(1 for row in common
                      if row["methods"][base]["changed_count"] < row["methods"][name]["changed_count"])
            for name in METHODS
        }
    affected = [len(r["impact"]["direct"]) + len(r["impact"]["propagated"]) for r in rows]
    summary["impact"] = {
        "mean_direct": round(statistics.fmean(len(r["impact"]["direct"]) for r in rows), 2),
        "mean_propagated": round(statistics.fmean(len(r["impact"]["propagated"]) for r in rows), 2),
        "mean_scope": round(statistics.fmean(len(r["impact"]["scope"]) for r in rows), 2),
        "max_affected": max(affected, default=0),
        "scenarios_with_no_impact": sum(1 for r in rows if not r["impact"]["direct"]),
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="推迟扰动的钢包局部重配基准")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--per-day", type=int, default=6)
    parser.add_argument("--cpsat-limit", type=float, default=5.0)
    parser.add_argument("--pool", default="both", choices=("both", "random", "tight"))
    parser.add_argument("--out", default="outputs/ladle_repair_benchmark")
    args = parser.parse_args(argv)

    scenarios = build_scenarios(seed=args.seed, per_day=args.per_day, pool=args.pool)
    rows = [run_scenario(scenario, cpsat_limit=args.cpsat_limit) for scenario in scenarios]
    summary = summarize(rows)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "scenarios.json").write_text(json.dumps([s.as_dict() for s in scenarios], ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
