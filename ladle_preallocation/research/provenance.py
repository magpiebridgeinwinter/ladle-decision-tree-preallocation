"""Content-addressed public reference assets; no upstream programs are executed."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

ASSETS = Path(__file__).resolve().parents[2] / "research" / "llm_heuristics"


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def verify_sources() -> list[dict[str, Any]]:
    manifest = json.loads((ASSETS / "sources.json").read_text(encoding="utf-8"))
    for row in manifest:
        content = (ASSETS / row["local_path"]).read_bytes()
        if hashlib.sha256(content).hexdigest() != row["sha256"]:
            raise ValueError(f"source_digest_mismatch: {row['local_path']}")
    return manifest


def published_rules() -> dict[str, dict[str, Any]]:
    verify_sources()
    return json.loads((ASSETS / "published_rules.json").read_text(encoding="utf-8"))
