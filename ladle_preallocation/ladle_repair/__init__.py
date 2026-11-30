"""Ladle repair under upstream schedule delays (research prototype).

This package is deliberately separate from ``ladle_only``: it models a mid-shift
re-allocation triggered by an upstream plan update, with soft "preallocated"
bindings that may change and hard "confirmed" bindings that may not.
"""

from .model import (
    DayPlan, LadleRecord, HeatRecord, Outage, load_json_snapshot, load_pla,
    damage_ladle, degrade_ladle, disable_ladle, return_ladle, set_grade_rule, usability_violation,
)
from .impact import ImpactReport, analyze_impact
from .baseline import repair_greedy, repair_keep_first, repair_max_slack
from .cpsat_repair import repair_cpsat_min_change

__all__ = [
    "DayPlan",
    "LadleRecord",
    "HeatRecord",
    "Outage",
    "load_json_snapshot",
    "load_pla",
    "disable_ladle",
    "damage_ladle",
    "return_ladle",
    "degrade_ladle",
    "set_grade_rule",
    "usability_violation",
    "ImpactReport",
    "analyze_impact",
    "repair_greedy",
    "repair_keep_first",
    "repair_max_slack",
    "repair_cpsat_min_change",
]
