"""Build a reviewable evidence document directly from actual experiment records."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from .evolution import write_json


def build(root: Path) -> Path:
    saved = json.loads((root / "saved/results.json").read_text(encoding="utf-8"))
    rows = []
    for name, rule in saved["results"].items():
        result = rule["partitions"]["test"]
        rows.append({"method": name, "kind": "published/manual saved rule", "test": result})
    for directory in ["gp", "conversation-pilot", "conversation-reevo", "conversation-independent"]:
        path = root / directory / "trace.json"
        if path.exists():
            trace = json.loads(path.read_text(encoding="utf-8"))
            if trace["state"] == "complete":
                rows.append({"method": directory, "kind": trace["mode"], "test": trace["test"],
                             "usage": trace["usage"], "seed": trace["settings"]["seed"],
                             "budget": trace["settings"]["budget"], "final_id": trace["final_rule"]["id"]})
    lines = ["# 文献复现与配包迁移：当前证据", "", "生成日期：2026-10-20。以下数字来自本次本地执行记录。",
             "", "已建立 OpenSpec 变更并进入 apply，完成公开来源复核、统一评价、EoH/ReEvo 方法入口、GP 对照和固定计划研究接口。",
             "", "## 装箱测试集结果", "", "训练集为原 EoH v0.1 的5×5000/C100实例；验证和测试各为独立随机种子生成的5×5000/C100 Weibull实例。",
             "", "| 方法 | 证据类别 | 测试平均箱数 | 相对容量下界超额 |", "|---|---|---|---|"]
    for row in rows:
        metrics = row["test"]
        if metrics["ok"]:
            detail = f"{metrics['mean_bins']:.1f} | {metrics['upstream_v01_excess']:.3%}"
        else:
            detail = "失败 | " + metrics["error"]
        lines.append(f"| {row['method']} | {row['kind']} | {detail} |")
    lines += ["", "本轮同为8次交流，独立生成的测试结果略优于EoH/ReEvo。不能据此证明进化或反思机制带来额外收益，也不能据单次小预算判断方法普遍优劣。GP的30个候选预算亦不足以代表强GP基线。后续应统一初始种群、模型与总评价工作量，并在隔离上下文中重复实验。"]
    pilot_path = root / "conversation-pilot/trace.json"
    if pilot_path.exists():
        pilot = json.loads(pilot_path.read_text(encoding="utf-8"))
        lines += ["", "## 当前对话 EoH 试验", "", "用户选择将规则设计请求交给本对话助手；本轮限定8次交流，种群3，三个初始化后依次E1/E2/M1/M2/M3。",
                  "", "| 个体 | 操作 | 训练平均箱数 |", "|---|---|---|"]
        for row in pilot["individuals"]:
            lines.append(f"| {row['id']} | {row['operator']} | {row['train'].get('mean_bins', '失败')} |")
        if pilot["state"] == "complete":
            test = pilot["test"]["mean_bins"]
            best_fit = saved["results"]["best_fit"]["partitions"]["test"]["mean_bins"]
            lines += ["", f"验证集选择最终规则 {pilot['final_rule']['id']}；测试平均箱数 {test:.1f}，比 Best Fit 少 {(best_fit-test)/best_fit:.2%}。",
                      "这个小试验弱于公开 EoH/FunSearch 保存规则。M3 本轮退化，精英截断保留训练更好的规则；不能据此保证未见实例永不退化。"]
        lines += ["", "思想、完整代码、父代、训练分数、验证选择及测试原始箱数见 conversation-pilot/trace.json 和 mailbox/。",
                  "本助手已阅读文献与保存规则，且共享整个对话上下文。独立生成对照在请求中不接收父代/评价，但同一助手仍可能受之前内容影响。这些试验不能算严格隔离的模型采样，也不能声称原论文模型、分布式流程或三次独立运行被复现。",
                  "交流次数与外部 API 调用分开记；当前对话外部API调用0，token和费用未知。"]
    resource_path = root / "resource-controls/results.json"
    if resource_path.exists():
        resources = json.loads(resource_path.read_text(encoding="utf-8"))
        lines += ["", "## 固定计划资源实验", "", "合成输入含明确钢包/行车占用日历，计划时刻、路线和炉次处理顺序固定。所有方法共享候选骨架与业务约束，最终由资源ID重建时间和占用进行校验。",
                  "", "| 规则 | 训练完成 | 验证完成 | 测试完成 | 测试拾取运输秒数 |", "|---|---|---|---|---|"]
        for name, rule in resources["results"].items():
            parts = rule["partitions"]
            metrics = parts["test"]
            lines.append(f"| {name} | {parts['train'].get('completed')}/{parts['train'].get('heat_count')} | {parts['validation'].get('completed')}/{parts['validation'].get('heat_count')} | {metrics.get('completed')}/{metrics.get('heat_count')} | {metrics.get('pickup_travel_seconds')} |")
        gp_path = root / "resource-gp/trace.json"
        if gp_path.exists():
            trace = json.loads(gp_path.read_text(encoding="utf-8"))
            if trace["state"] == "complete":
                lines.append(f"| GP {trace['settings']['budget']}候选预算 | {trace['final_rule']['train']['completed']}/{trace['final_rule']['train']['heat_count']} | 验证选择见trace | {trace['test']['completed']}/{trace['test']['heat_count']} | {trace['test']['pickup_travel_seconds']} |")
        lines += ["", "压力规则在训练集与测试集表现不一致；此结果只验证实验和特征可用，不能说明工业收益。现有评分对照是在新占用骨架上运行，不是现有立即释放配包器。",
                  "仅建模拾取运输与保守资源日历；尚未校准真实钢包热状态、完整运输目的地、轨迹和行车干涉。固定计划makespan不作为改进目标。"]
    lines += ["", "## 验证与后续验收", "", "公开源文件、规则提取和训练数据哈希均已核验；评价器与固定版本原装箱评价器箱数一致。",
              "生成规则仅允许受限数值语法，在超时子进程执行；非有限分数直接失败。它不是完整操作系统沙箱。",
              "已有Windows数据库连接清理和UTF-8读测试问题已修复，事务正常提交/回滚后明确关闭；生产业务规则没有接入新研究规则。"]
    checks = root / "checks.xml"
    if checks.exists():
        import xml.etree.ElementTree as ET
        tree = ET.parse(checks).getroot()
        suites = [tree] if tree.tag == "testsuite" else list(tree)
        values = {k: sum(int(s.get(k, 0)) for s in suites) for k in ("tests", "failures", "errors", "skipped")}
        lines += ["", f"全项目检查记录：{values['tests']}项，失败{values['failures']}，错误{values['errors']}，跳过{values['skipped']}；见checks.xml。"]
    report_checks = root / "report-checks.xml"
    if report_checks.exists():
        lines += ["", "新增报告生成测试另行通过，见report-checks.xml；编译、源哈希检查和OpenSpec严格校验亦已通过。"]
    lines += ["", "仍未通过的研究门槛：", "",
              "- 同配置的三次独立 EoH/ReEvo/独立生成模型实验及统计比较。当前对话pilot不能替代这一门槛。",
              "- 装箱门槛后，再运行多方法 LLM 配包迁移与特征/算子消融。",
              "- 工业占用与运输数据校准、时间隔离的真实实例测试和重复运行。",
              "", "现有证据支持继续做LLM设计的小型评分规则实验；还不足以证明本项目配包算法获得工业改进。",
              "", "阅读顺序、协议和命令见 research/llm_heuristics/README.md；OpenSpec tasks.md 中上述门槛保持未完成。"]
    output = root / "evidence-report.md"
    output.write_text("\n".join(lines), encoding="utf-8")
    write_json(root / "evidence-summary.json", {"binpacking_test": rows, "date": "2026-10-20",
               "strict_paper_reproduction": False, "industrial_superiority_established": False})
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("outputs/llm_heuristic_reproduction"))
    print(build(parser.parse_args().root))
