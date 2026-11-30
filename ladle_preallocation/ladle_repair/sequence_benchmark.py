"""Mixed-disturbance sequence benchmark: time delays, ladle outages, damage.

The original sequence experiment only postponed heats. P1 added ladle-side
disturbances and P3 added ejection moves, so the published "48% improvement"
claim has to be re-tested under the conditions it is now actually run in.

Usage::

    python -m ladle_preallocation.ladle_repair.sequence_benchmark \\
        --days 2026-03-08 2026-03-09 --seeds 4 --out outputs/sequence_mixed
"""

from __future__ import annotations

import argparse
import json
import statistics
import time
from collections import Counter, defaultdict
from pathlib import Path

from .evolve import BASELINES
from .sequence import run_sequence


CONDITIONS = (
    ("delay", {"ladle_events": False, "allow_moves": False}),
    ("delay_moves", {"ladle_events": False, "allow_moves": True}),
    ("mixed", {"ladle_events": True, "allow_moves": False}),
    ("mixed_moves", {"ladle_events": True, "allow_moves": True}),
)


def run_condition(code: str, days: tuple[str, ...], seeds: tuple[int, ...], *,
                  event_count: int, ladle_events: bool, allow_moves: bool) -> list[dict]:
    return [
        run_sequence(day, code, event_count=event_count, seed=seed,
                     ladle_events=ladle_events, allow_moves=allow_moves).as_dict()
        for day in days for seed in seeds
    ]


def summarize(rows: list[dict]) -> dict:
    changed = [row["total_changed"] for row in rows]
    steps = [step for row in rows for step in row["steps"]]
    by_kind: dict[str, int] = defaultdict(int)
    for step in steps:
        by_kind[step["kind"]] += step["changed"]
    return {
        "runs": len(rows),
        "total_changed": sum(changed),
        "mean_changed": round(statistics.fmean(changed), 2),
        "max_changed": max(changed, default=0),
        "all_feasible": all(row["feasible"] for row in rows),
        "infeasible_runs": sum(1 for row in rows if not row["feasible"]),
        "ejected": sum(step["ejected"] for step in steps),
        "steps": len(steps),
        "kinds": dict(Counter(step["kind"] for step in steps)),
        "changed_by_kind": dict(by_kind),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="混合扰动的连续重配基准")
    parser.add_argument("--days", nargs="+", default=["2026-03-08", "2026-03-09"])
    parser.add_argument("--seeds", type=int, default=4)
    parser.add_argument("--events", type=int, default=6)
    parser.add_argument("--out", default="outputs/sequence_mixed")
    args = parser.parse_args(argv)

    days, seeds = tuple(args.days), tuple(range(args.seeds))
    started = time.perf_counter()
    results: dict[str, dict[str, dict]] = {}
    detail: dict[str, dict[str, list[dict]]] = {}
    for condition, options in CONDITIONS:
        results[condition] = {}
        detail[condition] = {}
        for name, code in BASELINES.items():
            rows = run_condition(code, days, seeds, event_count=args.events, **options)
            results[condition][name] = summarize(rows)
            detail[condition][name] = rows
            summary = results[condition][name]
            print(f"{condition:12s} {name:12s} total={summary['total_changed']:5d} "
                  f"mean={summary['mean_changed']:7.2f} feasible={summary['all_feasible']} "
                  f"ejected={summary['ejected']}")
    payload = {
        "days": list(days), "seeds": list(seeds), "events": args.events,
        "seconds": round(time.perf_counter() - started, 2),
        "conditions": {name: list(options) for name, options in CONDITIONS},
        "results": results,
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "runs.json").write_text(json.dumps(detail, ensure_ascii=False, indent=2), encoding="utf-8")
    print("written", out / "summary.json")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
