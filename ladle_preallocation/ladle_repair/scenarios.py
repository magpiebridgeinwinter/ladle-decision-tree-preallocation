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
from .model import (
    GRADE_LEVEL, DayPlan, damage_ladle, degrade_ladle, delay_heat, disable_ladle,
    extend_release, grade_level, load_day_plan, set_grade_rule,
)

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
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        row = {
            "scenario_id": self.scenario_id,
            "day": self.day,
            "kind": self.kind,
            "delta_minutes": round(self.delta_seconds / 60),
            "snapshot_at": self.snapshot_at,
            "pool": self.pool,
            "heats": len(self.plan.heats),
            "ladles": len(self.plan.ladles),
        }
        # Only ladle-side scenarios carry a detail block, so the time-disturbance
        # output stays byte-identical to the published benchmark.
        if self.detail:
            row["detail"] = dict(self.detail)
        return row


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


def _best_over_levels(run, plan: DayPlan, base_scope: list[str], locked: dict[str, str],
                      *, allow_moves: bool = False):
    """Run one method at every scope level and keep the lexicographically best.

    Every method gets the same widening ladder, so a difference in outcomes
    reflects the rule, not a different amount of search room.

    The ejection log is taken from the winning level only; it is reported, not
    scored, because ``changed`` already counts every moved binding.
    """
    best = None
    total = 0.0
    ejections: list = []
    for level in (0, 1, 2):
        scope = widen_scope(plan, base_scope, locked, level=level)
        log: list = []
        started = time.perf_counter()
        assignments = (run(plan, scope, locked, allow_moves=True, log=log) if allow_moves
                       else run(plan, scope, locked))
        total += time.perf_counter() - started
        if assignments is None:
            continue
        changed = sum(1 for heat_id, ladle_id in assignments.items()
                      if plan.baseline.get(heat_id) != ladle_id)
        key = (changed, level)
        if best is None or key < best[0]:
            best = (key, assignments, level)
            ejections = log
    if best is None:
        return None, 2, total, []
    return best[1], best[2], total, ejections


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
        assignments, level, elapsed, _ = _best_over_levels(repair, plan, impact.scope, locked)
        if assignments is None:
            result["methods"][name] = {"feasible": False, "reason": "no_feasible_candidate",
                                       "seconds": round(elapsed, 5), "scope_level": level}
            continue
        scored = score_repair(plan, baseline_before, assignments)
        scored.update({"seconds": round(elapsed, 5), "scope_level": level,
                       "slack": slack_profile(plan, assignments)})
        result["methods"][name] = scored

    started = time.perf_counter()
    solved, level = _cpsat_over_levels(plan, impact.scope, locked, cpsat_limit)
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


def _cpsat_over_levels(plan: DayPlan, base_scope: list[str], locked: dict[str, str],
                       cpsat_limit: float) -> tuple[dict | None, int]:
    """CP-SAT on the same widening ladder as the heuristics; best (changed, level) wins."""
    solved = None
    best_key = None
    for level in (0, 1, 2):
        scope = widen_scope(plan, base_scope, locked, level=level)
        attempt = repair_cpsat_min_change(plan, scope, locked, time_limit_seconds=cpsat_limit)
        if attempt is None:
            continue
        changed = sum(1 for heat_id, ladle_id in attempt["assignments"].items()
                      if plan.baseline.get(heat_id) != ladle_id)
        key = (changed, level)
        if best_key is None or key < best_key:
            best_key, solved = key, attempt
    return solved, (2 if solved is None else best_key[1])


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


# ---------------------------------------------------------------------------
# Ladle-side disturbances (P1): outage, damage, condition downgrade
# ---------------------------------------------------------------------------

LADLE_KINDS = ("disable", "damage", "degrade")
OUTAGE_OFFSETS = (3600, 10800)        # outage starts this long after the snapshot
OUTAGE_DURATIONS = (3600, 10800)      # 1 h maintenance, 3 h relining/cleaning
DAMAGE_OFFSETS = (7200, 18000)        # damaged 2 h / 5 h into the shift
DEGRADE_DROPS = (1, 2, 3)             # condition levels lost


def _hit_ladles(plan: DayPlan, start_at: int, end_at: int) -> list[str]:
    """Ladles with at least one changeable baseline service overlapping the window.

    Targeting keeps every generated scenario meaningful: a random ladle outage
    that overlaps nothing is a no-op and says nothing about the repair rules.
    """
    heats = plan.by_id()
    locked = plan.locked()
    hit: set[str] = set()
    for heat_id, ladle_id in plan.baseline.items():
        if heat_id in locked or heat_id not in heats:
            continue
        heat = heats[heat_id]
        if heat.blow_at < end_at and start_at < heat.release_at + plan.turnaround_seconds:
            hit.add(ladle_id)
    return sorted(hit)


def _degrade_options(plan: DayPlan, drop: int) -> list[tuple[str, str, int]]:
    """(ladle, new code, lost services) for degradations that remove a later service."""
    heats = plan.by_id()
    locked = plan.locked()
    options = []
    for ladle in plan.ladles:
        old = grade_level(ladle.grade)
        if old is None or old - drop < 1:
            continue
        suffix = ladle.grade.strip().upper()[len(str(old)):]
        new = old - drop
        lost = sum(1 for heat_id, ladle_id in plan.baseline.items()
                   if ladle_id == ladle.ladle_id and heat_id not in locked and heat_id in heats
                   and (need := grade_level(heats[heat_id].required_grade)) is not None
                   and new < need <= old)
        if lost:
            options.append((ladle.ladle_id, f"{new}{suffix}", lost))
    return sorted(options)


def build_ladle_scenarios(seed: int = 7, *, days: tuple[str, ...] = DAYS,
                          snapshots: tuple[int, ...] = SNAPSHOTS,
                          kinds: tuple[str, ...] = LADLE_KINDS) -> list[Scenario]:
    """Ladle-side scenarios on the real plan; same seed, same scenarios.

    Every injection is a controlled offline disturbance, not a recorded event.
    Degradations switch on the assumed grade rule (A1, degradation band) and
    only for that scenario.
    """
    from dataclasses import replace

    rng = random.Random(seed)
    scenarios: list[Scenario] = []
    for day in days:
        day_plan = load_day_plan(_plan_path(), day)
        for snapshot in snapshots:
            plan = replace(day_plan, snapshot_at=snapshot)
            tag = f"{day}-s{snapshot // 3600}"
            if "disable" in kinds:
                for offset in OUTAGE_OFFSETS:
                    for duration in OUTAGE_DURATIONS:
                        start = snapshot + offset
                        options = _hit_ladles(plan, start, start + duration)
                        if not options:
                            continue
                        ladle_id = rng.choice(options)
                        scenarios.append(Scenario(
                            scenario_id=f"{tag}-disable-{offset // 60}+{duration // 60}-{ladle_id}",
                            day=day, kind="disable", delta_seconds=duration, snapshot_at=snapshot,
                            plan=disable_ladle(plan, ladle_id, start, start + duration, note="受控注入"),
                            pool="hit",
                            detail={"ladle_id": ladle_id, "start_at": start, "end_at": start + duration}))
            if "damage" in kinds:
                for offset in DAMAGE_OFFSETS:
                    at = snapshot + offset
                    options = _hit_ladles(plan, at, plan.day_end())
                    if not options:
                        continue
                    ladle_id = rng.choice(options)
                    damaged = damage_ladle(plan, ladle_id, at, note="受控注入")
                    scenarios.append(Scenario(
                        scenario_id=f"{tag}-damage-{offset // 60}-{ladle_id}",
                        day=day, kind="damage", delta_seconds=damaged.day_end() - at,
                        snapshot_at=snapshot, plan=damaged, pool="hit",
                        detail={"ladle_id": ladle_id, "start_at": at, "end_at": damaged.day_end()}))
            if "degrade" in kinds:
                for drop in DEGRADE_DROPS:
                    options = _degrade_options(plan, drop)
                    if not options:
                        continue
                    ladle_id, new_grade, lost = rng.choice(options)
                    old_grade = plan.grade_of(ladle_id)
                    degraded = set_grade_rule(degrade_ladle(plan, ladle_id, new_grade), GRADE_LEVEL)
                    scenarios.append(Scenario(
                        scenario_id=f"{tag}-degrade-{drop}-{ladle_id}",
                        day=day, kind="degrade", delta_seconds=0, snapshot_at=snapshot,
                        plan=degraded, pool="hit",
                        detail={"ladle_id": ladle_id, "from_grade": old_grade, "to_grade": new_grade,
                                "at": snapshot, "lost_services": lost,
                                "grade_rule": "A1-degradation-band"}))
    return scenarios


def _undisturbed(plan: DayPlan) -> DayPlan:
    from dataclasses import replace

    return replace(plan, outages=(), degraded={}, degraded_at={})


def _residual(plan: DayPlan, assignments: dict[str, str], locked: dict[str, str],
              pre: frozenset[tuple[str, str]]) -> list:
    """Violations a repair is responsible for: not on a locked heat, not pre-existing."""
    return [v for v in replay(plan, assignments)
            if v.heat_id not in locked and (v.heat_id, v.code) not in pre]


def run_ladle_scenario(scenario: Scenario, *, window_seconds: int = 10800,
                       cpsat_limit: float = 5.0, allow_moves: bool = False) -> dict:
    """Same ladder and the same four methods as :func:`run_scenario`.

    Two differences in scoring, both to keep the comparison honest:
    violations on executed/confirmed heats are reported as ``infeasible_facts``
    and never charged to a method, and violations already present before the
    disturbance are excluded.
    """
    plan = scenario.plan
    before = _undisturbed(plan)
    pre = frozenset((v.heat_id, v.code) for v in replay(before, before.baseline))
    started = time.perf_counter()
    impact = analyze_impact(plan, window_seconds=window_seconds, baseline_violations=pre)
    impact_seconds = time.perf_counter() - started
    locked = plan.locked()
    baseline_before = dict(plan.baseline)

    result: dict = {
        **scenario.as_dict(),
        "disturbance": [o.as_dict() for o in plan.outages],
        "degraded": {ladle_id: {"grade": grade, "at": plan.degraded_at.get(ladle_id, 0)}
                     for ladle_id, grade in plan.degraded.items()},
        "grade_rule": plan.grade_rule,
        "impact": impact.as_dict(),
        "impact_seconds": round(impact_seconds, 5),
        "pre_existing_violations": len(pre),
        "needs_review": bool(impact.infeasible_facts),
        "methods": {},
    }
    if not impact.scope:
        result["note"] = "仅既成事实冲突，需人工复核" if impact.infeasible_facts else "无受影响炉次"
        return result

    def scored_entry(assignments: dict[str, str]) -> dict:
        entry = score_repair(plan, baseline_before, assignments)
        residual = _residual(plan, assignments, locked, pre)
        entry.update({"feasible": not residual, "violations": [v.as_dict() for v in residual],
                      "slack": slack_profile(plan, assignments)})
        return entry

    for name, repair in METHODS.items():
        assignments, level, elapsed, ejections = _best_over_levels(
            repair, plan, impact.scope, locked, allow_moves=allow_moves)
        if assignments is None:
            result["methods"][name] = {"feasible": False, "reason": "no_feasible_candidate",
                                       "seconds": round(elapsed, 5), "scope_level": level}
            continue
        entry = scored_entry(assignments)
        entry.update({"seconds": round(elapsed, 5), "scope_level": level,
                      "ejections": [e.as_dict() for e in ejections],
                      "ejected_heats": sum(len(e.moves) for e in ejections)})
        result["methods"][name] = entry

    started = time.perf_counter()
    solved, level = _cpsat_over_levels(plan, impact.scope, locked, cpsat_limit)
    elapsed = time.perf_counter() - started
    if solved is None:
        result["methods"]["cpsat"] = {"feasible": False, "reason": "no_solution_in_budget",
                                      "seconds": round(elapsed, 5), "scope_level": 2}
    else:
        entry = scored_entry(solved["assignments"])
        entry.update({"seconds": round(solved["elapsed_seconds"], 5), "status": solved["status"],
                      "scope_level": level})
        result["methods"]["cpsat"] = entry
    return result


TIMING_KEYS = ("mean_seconds", "max_seconds")


def summarize_ladle(rows: list[dict]) -> tuple[dict, dict]:
    """(deterministic summary, timing). Timing is split out so two runs of the
    same seed produce a byte-identical summary file."""
    names = list(METHODS) + ["cpsat"]
    summary = summarize(rows)
    timing = {name: {key: summary["methods"][name].pop(key) for key in TIMING_KEYS}
              for name in names}
    assisted = [row for row in rows if row.get("methods")]
    unrepairable = [row["scenario_id"] for row in assisted
                    if not any(row["methods"].get(n, {}).get("feasible") for n in names)]
    summary["needs_review"] = sum(1 for row in rows if row.get("needs_review"))
    summary["unrepairable"] = unrepairable
    summary["unrepairable_rate"] = round(len(unrepairable) / len(assisted), 3) if assisted else None
    by_kind: dict = {}
    for kind in LADLE_KINDS:
        subset = [row for row in rows if row["kind"] == kind]
        if not subset:
            continue
        helped = [row for row in subset if row.get("methods")]
        block: dict = {"scenarios": len(subset), "with_impact": len(helped),
                       "needs_review": sum(1 for row in subset if row.get("needs_review")),
                       "mean_direct": round(statistics.fmean(len(r["impact"]["direct"]) for r in subset), 2),
                       "methods": {}}
        for name in names:
            entries = [row["methods"][name] for row in helped if name in row["methods"]]
            ok = [e for e in entries if e.get("feasible")]
            block["methods"][name] = {
                "feasible_rate": round(len(ok) / len(entries), 3) if entries else None,
                "mean_changed_feasible": round(statistics.fmean(e["changed_count"] for e in ok), 2) if ok else None,
                "max_changed": max((e["changed_count"] for e in ok), default=None),
            }
        by_kind[kind] = block
    summary["by_kind"] = by_kind
    # Ejection accounting: how often solving required moving an unaffected heat,
    # and how many heats that took. Reported next to (not inside) the change count.
    moves = [row["methods"][name].get("ejected_heats", 0)
             for row in assisted for name in names if row["methods"].get(name, {}).get("feasible")]
    summary["ejections"] = {
        "runs": len(moves),
        "runs_with_moves": sum(1 for m in moves if m),
        "mean_heats_moved_when_used": (round(statistics.fmean([m for m in moves if m]), 2)
                                       if any(moves) else 0.0),
        "max_heats_moved": max(moves, default=0),
    }

    summary["assumptions"] = {
        "controlled_injection": "所有钢包侧扰动均为离线受控注入，非真实生产事件",
        "degrade": "A1 降级区间规则：仅约束被降级钢包，失去要求等级落在 (新等级, 原等级] 的炉次",
    }
    return summary, timing


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="推迟扰动与钢包侧扰动的钢包局部重配基准")
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--per-day", type=int, default=6)
    parser.add_argument("--cpsat-limit", type=float, default=5.0)
    parser.add_argument("--pool", default="both", choices=("both", "random", "tight"))
    parser.add_argument("--disturbance", default="time", choices=("time", "ladle"),
                        help="time=推迟/出钢延长（原基准，默认）；ladle=钢包不可用/损坏/降级")
    parser.add_argument("--allow-moves", action="store_true",
                        help="启用腾挪：无可用钢包时级联挪开占位炉次（仅 ladle 模式生效）")
    parser.add_argument("--out", default="outputs/ladle_repair_benchmark")
    args = parser.parse_args(argv)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    def dump(name: str, payload) -> None:
        (out / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.disturbance == "ladle":
        scenarios = build_ladle_scenarios(seed=args.seed)
        rows = [run_ladle_scenario(scenario, cpsat_limit=args.cpsat_limit,
                                   allow_moves=args.allow_moves) for scenario in scenarios]
        summary, timing = summarize_ladle(rows)
        prefix = "ladle_moves_" if args.allow_moves else "ladle_"
        dump(prefix + "scenarios.json", [s.as_dict() for s in scenarios])
        dump(prefix + "results.json", rows)
        dump(prefix + "summary.json", summary)
        dump(prefix + "timing.json", timing)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    scenarios = build_scenarios(seed=args.seed, per_day=args.per_day, pool=args.pool)
    rows = [run_scenario(scenario, cpsat_limit=args.cpsat_limit) for scenario in scenarios]
    summary = summarize(rows)
    dump("scenarios.json", [s.as_dict() for s in scenarios])
    dump("results.json", rows)
    dump("summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
