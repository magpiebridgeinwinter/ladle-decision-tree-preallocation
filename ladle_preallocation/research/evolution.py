"""Budgeted, explicitly adapted EoH/ReEvo experiments with training-only feedback."""
from __future__ import annotations

from dataclasses import dataclass, asdict
import json
from pathlib import Path
import random
import re
import time
from typing import Any
import urllib.error
import urllib.request

from ladle_preallocation.llm.config import LLMRuntimeConfig

from .binpacking import BEST_FIT, DESCRIPTION
from .provenance import digest
from .rules import evaluate_code


class PendingReply(Exception):
    """A current-conversation request exists; await its authored reply."""


class BudgetExhausted(Exception):
    pass


def write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    temporary.replace(path)


@dataclass(frozen=True)
class Settings:
    method: str = "eoh"
    problem: str = "binpacking"
    seed: int = 20261020
    population: int = 5
    parents: int = 5
    budget: int = 20
    timeout: float = 60


class ProviderClient:
    def __init__(self, config: LLMRuntimeConfig, budget: int, timeout: float = 120):
        if not config.configured or budget < 1:
            raise ValueError("provider_configuration_and_positive_budget_required")
        self.config, self.budget, self.timeout = config, budget, timeout
        self.records: list[dict] = []

    @property
    def count(self) -> int:
        return len(self.records)

    def metadata(self) -> dict:
        tokens = [r["usage"] for r in self.records]
        return {"mode": "provider", "provider": self.config.redacted(), "external_api_calls": self.count,
                "assistant_exchanges": 0, "tokens": tokens, "cost": None, "cost_status": "prices_not_supplied"}

    def request(self, prompt: str, operator: str) -> str:
        if self.count >= self.budget:
            raise BudgetExhausted()
        record = {"id": self.count, "operator": operator, "prompt_sha256": digest(prompt), "usage": None}
        self.records.append(record)
        base = self.config.api_base.rstrip("/")
        url = base + ("/chat/completions" if base.endswith("/v1") else "/v1/chat/completions")
        body = json.dumps({"model": self.config.model, "messages": [{"role": "user", "content": prompt}],
                           "temperature": 0.7, "max_tokens": 2400}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                     "Authorization": "Bearer " + self.config.api_key})
        start = time.perf_counter()
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as response:
                value = json.load(response)
            text = value["choices"][0]["message"]["content"]
            if not isinstance(text, str):
                raise ValueError("provider_content")
            usage = value.get("usage")
            if isinstance(usage, dict):
                record["usage"] = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens") if isinstance(usage.get(k), int)}
            record["ok"] = True
            return text
        except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            record["ok"] = False
            record["error"] = type(exc).__name__
            # Provider response bodies can contain secrets. Never persist or echo them.
            raise ValueError("provider_request_failed:" + type(exc).__name__) from None
        finally:
            record["elapsed_seconds"] = time.perf_counter() - start


class ConversationClient:
    """A replay-checked local mailbox, authored by the current assistant."""
    def __init__(self, directory: Path, budget: int):
        if budget < 1:
            raise ValueError("positive_exchange_budget_required")
        self.directory, self.budget = directory, budget
        self.records: list[dict] = []

    @property
    def count(self) -> int:
        return len(self.records)

    def metadata(self) -> dict:
        return {"mode": "current_conversation", "external_api_calls": 0,
                "assistant_exchanges": self.count, "tokens": None, "cost": None,
                "authorship": "current assistant; shared conversation context; not independent provider runs"}

    def request(self, prompt: str, operator: str) -> str:
        if self.count >= self.budget:
            raise BudgetExhausted()
        index = self.count
        self.directory.mkdir(parents=True, exist_ok=True)
        request_path = self.directory / f"request-{index:03d}.json"
        request = {"id": index, "operator": operator, "prompt": prompt, "prompt_sha256": digest(prompt),
                   "reply_path": f"reply-{index:03d}.json", "authorship": "current_conversation"}
        if request_path.exists():
            if json.loads(request_path.read_text(encoding="utf-8")) != request:
                raise ValueError("conversation_replay_mismatch")
        else:
            write_json(request_path, request)
        reply_path = self.directory / request["reply_path"]
        if not reply_path.exists():
            raise PendingReply(str(request_path))
        reply = json.loads(reply_path.read_text(encoding="utf-8"))
        if reply.get("request_sha256") != request["prompt_sha256"] or not isinstance(reply.get("text"), str):
            raise ValueError("conversation_reply_mismatch")
        self.records.append({"id": index, "operator": operator, "prompt_sha256": request["prompt_sha256"],
                             "reply_sha256": digest(reply["text"]), "usage": None, "external_api_called": False})
        return reply["text"]


def decode_rule(text: str) -> tuple[str, str]:
    try:
        value = json.loads(text.strip())
        if isinstance(value.get("thought"), str) and isinstance(value.get("code"), str):
            return value["thought"], value["code"]
    except (ValueError, AttributeError):
        pass
    block = re.search(r"```(?:python)?\s*(.*?)```", text, re.S)
    thought = re.search(r"\{([^{}]+)\}", text, re.S)
    if block:
        return thought.group(1).strip() if thought else text[:block.start()].strip(), block.group(1)
    raise ValueError("thought_and_code_required")


EoH_OPERATORS = {
    "E1": "Create a genuinely different algorithmic form from the parents.",
    "E2": "Identify the common backbone of the parents and recombine it into a new algorithm.",
    "M1": "Modify the parent algorithm's form or components to improve it.",
    "M2": "Identify and change numerical parameters, keeping the main structure.",
    "M3": "Analyze potentially overfit components and simplify the parent.",
    "I1": "Design a new heuristic independently. No manual seed is supplied.",
}


def rule_prompt(description: str, operator: str, parents: list[dict], reflection: str = "") -> str:
    instruction = EoH_OPERATORS.get(operator, {
        "crossover": "Recombine the better and worse rules using the reflection.",
        "mutation": "Improve the elite using accumulated long-term reflection.",
    }.get(operator, "Design an independent new rule."))
    return (description + "\n" + instruction + "\nParents (training fitness only, smaller is better):\n" +
            json.dumps([{k: p[k] for k in ("id", "thought", "code", "fitness")} for p in parents]) +
            "\nReflection:\n" + reflection +
            '\nReturn JSON only: {"thought": "one sentence", "code": "complete Python function"}. '
            "No files, imports except numpy as np, network, classes or private attributes. "
            "Use finite protected arithmetic. Available numeric operations: abs, sqrt, log, log1p, exp, "
            "where, clip, minimum, maximum, arange, array, mean, sum, std; np supplied."
    )


def gp_leaf(rng: random.Random, problem: str):
    leaves = ["item", "bins", "(bins-item)", "np.ones_like(bins)"] if problem == "binpacking" else [f"features[:, {i}]" for i in range(5)]
    return rng.choice(leaves + [str(round(rng.uniform(-3, 3), 3))])


def gp_tree(rng: random.Random, problem: str, depth: int = 3):
    if depth <= 0 or rng.random() < 0.35:
        return gp_leaf(rng, problem)
    return [rng.choice(["+", "-", "*", "div"]), gp_tree(rng, problem, depth-1), gp_tree(rng, problem, depth-1)]


def gp_expr(tree) -> str:
    if isinstance(tree, str):
        return tree
    op, left, right = tree
    a, b = gp_expr(left), gp_expr(right)
    return f"(({a})/(1+np.abs({b})))" if op == "div" else f"np.clip(({a}){op}({b}), -1000000, 1000000)"


def gp_paths(tree, prefix=()):
    result = [prefix]
    if isinstance(tree, list):
        result += gp_paths(tree[1], prefix+(1,)) + gp_paths(tree[2], prefix+(2,))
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


def evolve(settings: Settings, partitions: dict, output: Path, client=None, resume: bool = False) -> dict:
    if settings.method not in {"eoh", "reevo", "independent", "gp"} or settings.problem not in {"binpacking", "resources"}:
        raise ValueError("unknown_method_or_problem")
    if settings.budget < 1 or settings.population < 2 or settings.parents < 2:
        raise ValueError("invalid_experiment_parameters")
    if settings.method != "gp" and client is None:
        raise ValueError("model_client_required")
    if output.exists() and any(output.iterdir()) and not resume:
        raise ValueError("immutable_run_exists")
    output.mkdir(parents=True, exist_ok=True)
    identity = {"settings": asdict(settings), "dataset_sha256": digest(partitions),
                "mode": "gp_offline" if client is None else client.metadata()["mode"],
                "provider": client.config.redacted() if isinstance(client, ProviderClient) else None}
    config_path = output / "configuration.json"
    if config_path.exists() and json.loads(config_path.read_text(encoding="utf-8")) != identity:
        raise ValueError("resume_configuration_mismatch")
    write_json(config_path, identity)
    if settings.problem == "resources":
        from .resources import DESCRIPTION as description, CURRENT_RULE
        seed_rule = CURRENT_RULE
    else:
        description, seed_rule = DESCRIPTION, BEST_FIT
    rng = random.Random(settings.seed)
    history, population, events = [], [], []
    cache_path = output / "evaluations.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    unique_evaluations = 0
    start = time.perf_counter()

    def evaluate_cached(code, partition):
        nonlocal unique_evaluations
        key = digest([settings.problem, code, partitions[partition]])
        if key not in cache:
            cache[key] = evaluate_code(code, partitions[partition], settings.problem, settings.timeout)
            unique_evaluations += 1
            write_json(cache_path, cache)
        return cache[key]

    def persist(state, **extra):
        write_json(output / "trace.json", {"schema": "heuristic-run-v1", **identity, "state": state,
                  "label": "method_adaptation; not strict paper-result reproduction",
                  "events": events, "individuals": history, "elite_ids": [p["id"] for p in population],
                  "usage": client.metadata() if client else {"mode": "gp_offline", "external_api_calls": 0},
                  "call_records": client.records if client else [], "new_evaluations_this_resume": unique_evaluations,
                  "unique_cached_evaluations": len(cache), "train_instance_count": len(partitions["train"]),
                  "orchestration_elapsed_this_resume": time.perf_counter()-start, **extra})

    def add(thought, code, operator, parents, tree=None):
        nonlocal population
        evaluated = evaluate_cached(code, "train")
        row = {"id": f"r{len(history):04d}", "thought": thought, "code": code, "code_sha256": digest(code),
               "operator": operator, "parents": [p["id"] for p in parents], "train": evaluated,
               "fitness": evaluated.get("fitness") if evaluated["ok"] else None, "tree": tree}
        history.append(row)
        if evaluated["ok"]:
            candidates = population + [row]
            by_code = {r["code_sha256"]: r for r in candidates}
            population = sorted(by_code.values(), key=lambda r: (r["fitness"], r["id"]))[:settings.population]
        persist("running")

    def generate(operator, parents, reflection=""):
        try:
            response = client.request(rule_prompt(description, operator, parents, reflection), operator)
            thought, code = decode_rule(response)
            add(thought, code, operator, parents)
        except PendingReply:
            raise
        except (ValueError, SyntaxError) as exc:
            events.append({"operator": operator, "parents": [p["id"] for p in parents], "error": type(exc).__name__})
            persist("running")

    def reflect(operator, prompt):
        try:
            result = client.request(prompt, operator)
            events.append({"operator": operator, "reflection": result})
            persist("running")
            return result
        except PendingReply:
            raise
        except ValueError:
            events.append({"operator": operator, "error": "provider_failure"})
            return "Reflection unavailable."

    try:
        if settings.method == "gp":
            for index in range(settings.budget):
                parents, operator = [], "gp_initialize"
                if index < settings.population or not population:
                    tree = gp_tree(rng, settings.problem)
                else:
                    parents = rng.choices(population, weights=[1/(i+1) for i in range(len(population))], k=2)
                    if rng.random() < 0.65:
                        operator = "gp_subtree_crossover"
                        donor = gp_at(parents[1]["tree"], rng.choice(gp_paths(parents[1]["tree"])))
                    else:
                        operator = "gp_subtree_mutation"
                        donor = gp_tree(rng, settings.problem, 2)
                    tree = gp_replace(parents[0]["tree"], rng.choice(gp_paths(parents[0]["tree"])), donor)
                expr = gp_expr(tree)
                signature = "item, bins" if settings.problem == "binpacking" else "features"
                shape = "bins" if settings.problem == "binpacking" else "features[:, 0]"
                code = f"def score({signature}):\n    return ({expr}) + np.zeros_like({shape})\n"
                add("Protected arithmetic tree: " + expr, code, operator, parents, tree)
        else:
            if settings.method == "reevo":
                add("Shared manual seed for ReEvo; disclosed deviation from EoH initialization.", seed_rule, "manual_seed", [])
            for _ in range(min(settings.population, settings.budget)):
                generate("I1", [])
            step, long_reflection = 0, ""
            while client.count < settings.budget:
                if not population:
                    generate("I1", [])
                    continue
                if settings.method == "independent":
                    generate("independent", [])
                elif settings.method == "eoh":
                    operator = list(EoH_OPERATORS)[:5][step % 5]
                    count = min(settings.parents, len(population)) if operator.startswith("E") else 1
                    selected, pool = [], list(population)
                    for _ in range(count):
                        parent = rng.choices(pool, weights=[1/(population.index(p)+1) for p in pool], k=1)[0]
                        selected.append(parent)
                        pool.remove(parent)
                    generate(operator, selected)
                    step += 1
                else:
                    better, worse = population[0], population[-1]
                    comparison = "equal training fitness; do not invent a superiority explanation" if better["fitness"] == worse["fitness"] else "first is better (lower training fitness)"
                    short = reflect("short_reflection", description + "\nAnalyze these rules; " + comparison + ".\n" +
                                    json.dumps([{k: p[k] for k in ("thought", "code", "fitness")} for p in [better, worse]]))
                    if client.count < settings.budget:
                        generate("crossover", [better, worse], short)
                    if client.count < settings.budget:
                        long_reflection = reflect("long_reflection", "Summarize general design lessons without test data.\nPrior:\n" + long_reflection + "\nNew:\n" + short)
                    if client.count < settings.budget:
                        generate("mutation", [population[0]], long_reflection)
    except PendingReply as pending:
        persist("waiting_for_current_assistant", pending_request=str(pending))
        return {"state": "waiting_for_current_assistant", "request": str(pending)}
    if not population:
        persist("no_valid_candidate")
        return {"state": "no_valid_candidate"}
    validation = [{"id": p["id"], "metrics": evaluate_cached(p["code"], "validation")} for p in population]
    eligible = [v for v in validation if v["metrics"]["ok"]]
    if not eligible:
        persist("no_valid_validation_candidate", validation=validation)
        return {"state": "no_valid_validation_candidate"}
    chosen = min(eligible, key=lambda v: (v["metrics"]["fitness"], v["id"]))
    final = next(p for p in population if p["id"] == chosen["id"])
    test = evaluate_cached(final["code"], "test")
    persist("complete", validation=validation, final_rule=final, test=test)
    return {"state": "complete", "final_id": final["id"], "train": final["train"], "validation": chosen["metrics"], "test": test}
