"""Restricted numeric rule vocabulary; not a replacement for an OS sandbox."""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, Callable

import numpy as np

NUMPY_NAMES = {
    "abs", "sqrt", "log", "log1p", "exp", "expm1", "where", "clip", "minimum", "maximum",
    "array", "asarray", "arange", "zeros", "ones", "zeros_like", "ones_like", "full_like",
    "mean", "sum", "std", "max", "min", "median", "power", "sign", "tanh", "sin", "cos",
    "floor", "ceil", "round", "argsort", "argmax", "cumsum", "percentile", "isfinite",
}
BUILTINS = {"abs": abs, "min": min, "max": max, "len": len, "range": range, "float": float,
            "int": int, "sum": sum, "enumerate": enumerate, "zip": zip}
ARRAY_ATTRS = {"shape", "size", "copy", "sum", "mean", "max", "min", "std"}


def load_rule(code: str, problem: str = "binpacking") -> Callable:
    if len(code) > 24000:
        raise ValueError("rule_too_long")
    tree = ast.parse(code)
    defs = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
    if len(defs) != 1 or defs[0].name != "score":
        raise ValueError("single_score_function_required")
    expected = ["item", "bins"] if problem == "binpacking" else ["features"]
    fn = defs[0]
    if [a.arg for a in fn.args.args] != expected or fn.args.vararg or fn.args.kwarg or fn.args.defaults or fn.args.kwonlyargs or fn.args.posonlyargs:
        raise ValueError("rule_signature")
    local_functions = {n.name for n in ast.walk(fn) if isinstance(n, ast.FunctionDef)}
    allowed_calls = set(BUILTINS) | local_functions
    for node in ast.walk(tree):
        if isinstance(node, (ast.ImportFrom, ast.ClassDef, ast.Lambda, ast.With, ast.Try, ast.Raise,
                             ast.Global, ast.Nonlocal, ast.Delete, ast.Yield, ast.Await, ast.AsyncFunctionDef)):
            raise ValueError("rule_syntax_forbidden")
        if isinstance(node, ast.Import):
            if node not in tree.body or len(node.names) != 1 or node.names[0].name != "numpy" or node.names[0].asname != "np":
                raise ValueError("rule_import_forbidden")
        if isinstance(node, ast.Name) and (node.id.startswith("_") or (isinstance(node.ctx, ast.Store) and node.id in {"np", *BUILTINS})):
            raise ValueError("rule_name_forbidden")
        if isinstance(node, ast.Attribute):
            allowed = NUMPY_NAMES | {"ndarray"} if isinstance(node.value, ast.Name) and node.value.id == "np" else ARRAY_ATTRS
            if not isinstance(node.value, ast.Name) or node.attr not in allowed:
                raise ValueError("rule_attribute_forbidden")
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                if node.func.id not in allowed_calls:
                    raise ValueError("rule_call_forbidden")
            elif not isinstance(node.func, ast.Attribute):
                raise ValueError("rule_call_forbidden")
        if isinstance(node, ast.FunctionDef):
            if node.decorator_list:
                raise ValueError("rule_decorator_forbidden")
            node.returns = None
            for arg in node.args.args:
                arg.annotation = None
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            # Strings only as function docstrings; no dynamic attribute names or object dtypes.
            if not any(isinstance(p, ast.Expr) and p.value is node for p in ast.walk(tree)):
                raise ValueError("rule_string_forbidden")
    if any(not isinstance(n, (ast.Import, ast.FunctionDef)) for n in tree.body):
        raise ValueError("rule_top_level_forbidden")
    tree.body = [n for n in tree.body if not isinstance(n, ast.Import)]
    namespace = {"__builtins__": BUILTINS, "np": SimpleNamespace(**{n: getattr(np, n) for n in NUMPY_NAMES})}
    exec(compile(ast.fix_missing_locations(tree), "<numeric-rule>", "exec"), namespace)
    return namespace["score"]


def evaluate_code(code: str, instances: list[dict], problem: str = "binpacking", timeout: float = 60) -> dict[str, Any]:
    start = time.perf_counter()
    try:
        # Validate before spawning; child repeats validation at its boundary.
        load_rule(code, problem)
        payload = json.dumps({"code": code, "instances": instances, "problem": problem}, allow_nan=False)
        completed = subprocess.run([sys.executable, "-m", "ladle_preallocation.research.worker"],
                                   input=payload, text=True, encoding="utf-8", capture_output=True,
                                   timeout=timeout, check=False)
        if completed.returncode:
            result = {"ok": False, "error": "worker_exit"}
        else:
            result = json.loads(completed.stdout)
    except subprocess.TimeoutExpired:
        result = {"ok": False, "error": "timeout"}
    except (ValueError, SyntaxError, TypeError, OSError) as exc:
        result = {"ok": False, "error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
    result["elapsed_seconds"] = time.perf_counter() - start
    return result
