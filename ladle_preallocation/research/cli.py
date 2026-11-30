"""Reproducible research CLI. No production API or implicit model requests."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from ladle_preallocation.llm.config import load_runtime_config

from .binpacking import BEST_FIT, FIRST_FIT, load_suite, make_suite, save_suite
from .evolution import ConversationClient, ProviderClient, Settings, evolve, write_json
from .provenance import digest, published_rules, verify_sources
from .resources import CURRENT_RULE, DISTANCE_RULE, PRESSURE_RULE, synthetic_suite, validate_scenario
from .rules import evaluate_code


def resource_suite(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value.get("schema") != "fixed-plan-suite-v1" or value.get("sha256") != digest(value["partitions"]):
        raise ValueError("resource_dataset_digest_mismatch")
    partitions = value["partitions"]
    if set(partitions) != {"train", "validation", "test"} or any(not x for x in partitions.values()):
        raise ValueError("partitions_required")
    seen_ids, seen_content = set(), set()
    for instances in partitions.values():
        for scenario in instances:
            validate_scenario(scenario)
            signature = digest({k: v for k, v in scenario.items() if k not in {"id", "source"}})
            if scenario["id"] in seen_ids or signature in seen_content:
                raise ValueError("partition_overlap")
            seen_ids.add(scenario["id"])
            seen_content.add(signature)
    return partitions


def verify(partitions: dict, output: Path, problem="binpacking", timeout=60) -> dict:
    if output.exists() and any(output.iterdir()):
        raise ValueError("immutable_run_exists")
    output.mkdir(parents=True, exist_ok=True)
    if problem == "binpacking":
        controls = {"first_fit": {"code": FIRST_FIT, "source": "standard manual rule"},
                    "best_fit": {"code": BEST_FIT, "source": "standard manual rule"}, **published_rules()}
    else:
        controls = {"current_rule_scoring": {"code": CURRENT_RULE}, "manual_distance": {"code": DISTANCE_RULE},
                    "manual_future_pressure": {"code": PRESSURE_RULE}}
    results = {}
    for name, rule in controls.items():
        results[name] = {"provenance": rule, "partitions": {
            partition: evaluate_code(rule["code"], instances, problem, timeout)
            for partition, instances in partitions.items()}}
        write_json(output / "results.json", {"label": "saved-rule verification" if problem == "binpacking" else "synthetic fixed-plan controls",
                   "problem": problem, "dataset_sha256": digest(partitions), "external_api_calls": 0, "results": results})
    lines = ["# 保存规则复核" if problem == "binpacking" else "# 合成固定计划对照",
             "", "实际执行结果；没有进行新 LLM 生成，不能当作论文结果复现或工业优越性证据。", "",
             "| 规则 | 分区 | 状态 | 主要指标 |", "|---|---|---|---|"]
    for name, record in results.items():
        for partition, result in record["partitions"].items():
            if result["ok"]:
                detail = f"mean bins={result['mean_bins']:.3f}; excess={result['upstream_v01_excess']:.4%}" if problem == "binpacking" else f"completed={result['completed']}/{result['heat_count']}; pickup travel={result['pickup_travel_seconds']:.1f}s"
            else:
                detail = result["error"]
            lines.append(f"| {name} | {partition} | {'pass' if result['ok'] else 'failed'} | {detail} |")
    lines += ["", "原始各实例箱数或资源分配、下界、规则来源和运行耗时见 results.json。",
              "固定计划实验仅计算拾取路程，采用明确占用日历，未验证真实行车轨迹及干涉。" if problem == "resources" else
              "原始 EoH 训练数据为5×5000/C100；本次验证和测试为独立生成的 Weibull 实例。失败规则保留原代码，未静默修复。"]
    (output / "report.md").write_text("\n".join(lines), encoding="utf-8")
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("sources")
    dataset = sub.add_parser("dataset")
    dataset.add_argument("--output", type=Path, required=True)
    dataset.add_argument("--problem", choices=["binpacking", "resources"], default="binpacking")
    dataset.add_argument("--items", type=int, default=5000)
    dataset.add_argument("--count", type=int, default=5)
    dataset.add_argument("--seed", type=int, default=20261020)
    dataset.add_argument("--synthetic-train", action="store_true")
    for name in ["verify", "evolve"]:
        command = sub.add_parser(name)
        command.add_argument("--dataset", type=Path, required=True)
        command.add_argument("--output", type=Path, required=True)
        command.add_argument("--problem", choices=["binpacking", "resources"], default="binpacking")
        command.add_argument("--timeout", type=float, default=60)
        if name == "evolve":
            command.add_argument("--method", choices=["eoh", "reevo", "independent", "gp"], required=True)
            command.add_argument("--mode", choices=["provider", "conversation"], default="provider")
            command.add_argument("--calls", type=int, default=0)
            command.add_argument("--evaluations", type=int, default=0)
            command.add_argument("--population", type=int, default=5)
            command.add_argument("--parents", type=int, default=5)
            command.add_argument("--seed", type=int, default=20261020)
            command.add_argument("--repeats", type=int, default=1)
            command.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    try:
        if args.command == "sources":
            print(json.dumps({"verified_assets": len(verify_sources())}))
            return
        if args.command == "dataset":
            if args.problem == "binpacking":
                suite = make_suite(args.seed, args.items, args.count, not args.synthetic_train)
                save_suite(args.output, suite)
            else:
                suite = synthetic_suite(args.seed, args.count)
                value = {"schema": "fixed-plan-suite-v1", "sha256": digest(suite), "partitions": suite}
                if args.output.exists() and json.loads(args.output.read_text(encoding="utf-8")) != value:
                    raise ValueError("immutable_dataset_exists")
                args.output.parent.mkdir(parents=True, exist_ok=True)
                write_json(args.output, value)
                resource_suite(args.output)
            print(json.dumps({"dataset": str(args.output), "sha256": digest(suite)}))
            return
        partitions = load_suite(args.dataset) if args.problem == "binpacking" else resource_suite(args.dataset)
        if args.command == "verify":
            result = verify(partitions, args.output, args.problem, args.timeout)
            print(json.dumps({"rules": list(result), "output": str(args.output)}))
            return
        budget = args.evaluations if args.method == "gp" else args.calls
        if budget < 1 or args.repeats < 1 or args.timeout <= 0:
            raise ValueError("positive_budget_repeats_timeout_required")
        if args.mode == "conversation" and args.repeats != 1:
            raise ValueError("conversation_pilot_is_not_independent_repeats")
        for repeat in range(args.repeats):
            output = args.output if args.repeats == 1 else args.output / f"run-{repeat}"
            client = None
            if args.method != "gp":
                client = (ProviderClient(load_runtime_config(), budget) if args.mode == "provider" else
                          ConversationClient(output / "mailbox", budget))
            if args.resume and args.mode != "conversation":
                raise ValueError("resume_only_for_current_conversation")
            settings = Settings(args.method, args.problem, args.seed+repeat, args.population, args.parents, budget, args.timeout)
            print(json.dumps(evolve(settings, partitions, output, client, args.resume), ensure_ascii=False))
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(2, f"Research run failed: {exc}\n")


if __name__ == "__main__":
    main()
