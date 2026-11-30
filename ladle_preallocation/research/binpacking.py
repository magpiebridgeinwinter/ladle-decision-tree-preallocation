"""Shared evaluator matching the published all-feasible-bin argmax skeleton."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Callable

import numpy as np

from .provenance import ASSETS, digest

FIRST_FIT = "def score(item, bins):\n    return -np.arange(len(bins), dtype=float)\n"
BEST_FIT = "def score(item, bins):\n    return item - bins\n"
DESCRIPTION = (
    "Online one-dimensional bin packing. Generate def score(item, bins). "
    "item is positive, bins is a one-dimensional NumPy array of ALL feasible remaining capacities, "
    "including unopened bins. First argmax wins. Return a finite array of the same shape. "
    "Minimize bins used. No access to future items. np is supplied; numeric NumPy only."
)


def checked_scores(values: Any, shape: tuple[int, ...]) -> np.ndarray:
    scores = np.asarray(values, dtype=float)
    if scores.shape != shape:
        raise ValueError("score_shape")
    if not np.isfinite(scores).all():
        raise ValueError("score_nonfinite")
    return scores


def validate_suite(suite: dict[str, list[dict[str, Any]]]) -> None:
    if set(suite) != {"train", "validation", "test"}:
        raise ValueError("partitions_required")
    ids: set[str] = set()
    contents: set[str] = set()
    for instances in suite.values():
        if not instances:
            raise ValueError("empty_partition")
        for instance in instances:
            key = str(instance["id"])
            capacity = float(instance["capacity"])
            items = np.asarray(instance["items"], dtype=float)
            if not math.isfinite(capacity) or capacity <= 0 or items.ndim != 1 or not len(items):
                raise ValueError("invalid_instance")
            if not np.isfinite(items).all() or np.any(items <= 0) or np.any(items > capacity):
                raise ValueError("invalid_items")
            content = digest([capacity, instance["items"]])
            if key in ids or content in contents:
                raise ValueError("partition_overlap")
            ids.add(key)
            contents.add(content)


def make_suite(seed: int = 20261019, items: int = 5000, count: int = 5, original_train: bool = True) -> dict:
    if items < 1 or count < 1:
        raise ValueError("positive_dataset_size_required")
    suite = {}
    for index, partition in enumerate(("train", "validation", "test")):
        rng = np.random.default_rng(np.random.SeedSequence([seed, index]))
        suite[partition] = [
            {"id": f"{partition}-{seed}-{i}", "capacity": 100,
             "items": np.round(np.clip(rng.weibull(3, items) * 45, 1, 100)).astype(int).tolist(),
             "source": "local_synthetic_Weibull_shape3_scale45"}
            for i in range(count)
        ]
    if original_train:
        suite["train"] = json.loads((ASSETS / "eoh_train.json").read_text(encoding="utf-8"))
    validate_suite(suite)
    return suite


def save_suite(path: Path, suite: dict) -> None:
    validate_suite(suite)
    value = {"schema": "binpacking-suite-v1", "sha256": digest(suite), "partitions": suite}
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and json.loads(path.read_text(encoding="utf-8")) != value:
        raise ValueError("immutable_dataset_exists")
    path.write_text(json.dumps(value, indent=2, allow_nan=False), encoding="utf-8")


def load_suite(path: Path) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if value["schema"] != "binpacking-suite-v1" or value["sha256"] != digest(value["partitions"]):
        raise ValueError("dataset_digest_mismatch")
    validate_suite(value["partitions"])
    return value["partitions"]


def evaluate(score: Callable, instances: list[dict[str, Any]]) -> dict[str, Any]:
    if not instances:
        raise ValueError("empty_instances")
    rows = []
    for instance in instances:
        capacity = float(instance["capacity"])
        items = np.asarray(instance["items"], dtype=float)
        if capacity <= 0 or not math.isfinite(capacity) or items.ndim != 1 or not len(items):
            raise ValueError("invalid_instance")
        if not np.isfinite(items).all() or np.any(items <= 0) or np.any(items > capacity):
            raise ValueError("invalid_items")
        bins = np.full(len(items), capacity, dtype=float)
        for item in items:
            valid = np.flatnonzero(bins >= item)
            scores = checked_scores(score(float(item), bins[valid].copy()), valid.shape)
            best = valid[int(np.argmax(scores))]
            bins[best] -= item
        used = int(np.count_nonzero(bins != capacity))
        lower = int(math.ceil(float(items.sum()) / capacity))
        rows.append({"id": instance["id"], "bins": used, "volume_lower_bound": lower,
                     "lb_over_bins": lower / used, "excess_over_lb": (used - lower) / lower})
    mean_bins = float(np.mean([r["bins"] for r in rows]))
    mean_lb = float(np.mean([r["volume_lower_bound"] for r in rows]))
    return {"fitness": 1 - float(np.mean([r["lb_over_bins"] for r in rows])),
            "fitness_direction": "minimize", "mean_bins": mean_bins, "mean_lower_bound": mean_lb,
            "upstream_v01_excess": (mean_bins - mean_lb) / mean_lb, "instances": rows}
