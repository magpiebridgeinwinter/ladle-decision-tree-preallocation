"""Disposable evaluation child. Receives only public/synthetic numeric inputs."""
from __future__ import annotations

import json
import sys

from .rules import load_rule


def main() -> None:
    try:
        payload = json.load(sys.stdin)
        score = load_rule(payload["code"], payload["problem"])
        if payload["problem"] == "binpacking":
            from .binpacking import evaluate
        else:
            from .resources import evaluate
        metrics = evaluate(score, payload["instances"])
        result = {"ok": True, **metrics}
    except Exception as exc:
        # Rules cannot convert an execution failure into successful fitness.
        result = {"ok": False, "error": type(exc).__name__}
        if isinstance(exc, ValueError) and str(exc) in {"score_nonfinite", "score_shape", "invalid_items"}:
            result["error"] = str(exc)
    sys.stdout.write(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main()
