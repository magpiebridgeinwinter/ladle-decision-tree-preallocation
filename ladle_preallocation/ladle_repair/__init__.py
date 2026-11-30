"""Ladle repair under upstream schedule delays (research prototype).

This package is deliberately separate from ``ladle_only``: it models a mid-shift
re-allocation triggered by an upstream plan update, with soft "preallocated"
bindings that may change and hard "confirmed" bindings that may not.
"""

from .model import DayPlan, LadleRecord, HeatRecord, load_json_snapshot, load_pla
from .impact import ImpactReport, analyze_impact
from .baseline import repair_greedy, repair_keep_first, repair_max_slack
from .cpsat_repair import repair_cpsat_min_change

__all__ = [
    "DayPlan",
    "LadleRecord",
    "HeatRecord",
    "load_json_snapshot",
    "load_pla",
    "ImpactReport",
    "analyze_impact",
    "repair_greedy",
    "repair_keep_first",
    "repair_max_slack",
    "repair_cpsat_min_change",
]
