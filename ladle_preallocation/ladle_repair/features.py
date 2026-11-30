"""Candidate features for an evolved ladle-allocation score function.

Design mirrors the EoH bin-packing skeleton: the executor only ever chooses
among *feasible* candidates, so an evolved rule cannot produce an illegal plan.
A rule sees one numeric row per feasible ladle and returns one finite score;
the executor takes argmax.

No crane/transport column: this study is deliberately ladle-only.
"""

from __future__ import annotations

import numpy as np

from .model import DayPlan, HeatRecord, usability_violation

HOUR = 3600.0

COLUMNS = (
    "slack_before_h",   # room between the predecessor's release and this start
    "slack_after_h",    # room between this release and the successor's start
    "is_baseline",      # 1 if this ladle already serves the heat in the baseline plan
    "successors",       # later heats already booked on this ladle (chain risk)
    "load",             # total services booked on this ladle
    "spare_h",          # min of the two slack columns
    "is_new_use",       # 1 if the ladle has no booked service yet
)
WIDTH = len(COLUMNS)

DESCRIPTION = (
    "Fixed-plan steel ladle re-allocation after an upstream delay. Generate def score(features). "
    "features is an Nx%d numeric array; each row is one FEASIBLE ladle for the current heat, " % len(COLUMNS) +
    "columns = [" + ", ".join(COLUMNS) + "]. "
    "Argmax selects the ladle; feasibility (process, time, occupancy) is enforced by the executor "
    "and cannot be overridden. Times are integer seconds; slack columns are in hours. "
    "Minimise the number of changed assignments relative to the baseline plan, then keep slack large. "
    "Return N finite scores. np supplied; numeric NumPy only."
)


class LadleState:
    """Occupancy bookkeeping kept per ladle so feasibility is O(services on that ladle)."""

    def __init__(self, plan: DayPlan):
        self.plan = plan
        self.turn = plan.turnaround_seconds
        self.busy: dict[str, list[tuple[int, int, str]]] = {}

    def book(self, ladle_id: str, heat: HeatRecord) -> None:
        self.busy.setdefault(ladle_id, []).append(
            (heat.blow_at, heat.release_at + self.turn, heat.heat_id))
        self.busy[ladle_id].sort()

    def services(self, ladle_id: str) -> list[tuple[int, int, str]]:
        return self.busy.get(ladle_id, [])

    def free(self, ladle_id: str, heat: HeatRecord) -> bool:
        if usability_violation(self.plan, ladle_id, heat):
            return False
        start, ready = heat.blow_at, heat.release_at + self.turn
        for other_start, other_ready, other_id in self.services(ladle_id):
            if other_id == heat.heat_id:
                continue
            if other_start < ready and start < other_ready:
                return False
        return True

    def split(self, ladle_id: str, heat: HeatRecord) -> tuple[int, int, int]:
        """(slack before, slack after, number of later services) in seconds."""
        before_ready = 0
        next_start = None
        later = 0
        for start, ready, other_id in self.services(ladle_id):
            if other_id == heat.heat_id:
                continue
            if start <= heat.blow_at:
                before_ready = max(before_ready, ready)
            else:
                later += 1
                next_start = start if next_start is None else min(next_start, start)
        slack_before = heat.blow_at - before_ready if before_ready else 4 * 3600
        slack_after = (next_start - (heat.release_at + self.turn)) if next_start is not None else 4 * 3600
        return slack_before, slack_after, later


def build_rows(plan: DayPlan, state: LadleState, heat: HeatRecord, candidates: list[str],
               *, baseline: dict[str, str]) -> np.ndarray:
    rows = np.zeros((len(candidates), WIDTH), dtype=float)
    for index, ladle_id in enumerate(candidates):
        slack_before, slack_after, later = state.split(ladle_id, heat)
        services = len(state.services(ladle_id))
        rows[index] = (
            slack_before / HOUR,
            slack_after / HOUR,
            1.0 if baseline.get(heat.heat_id) == ladle_id else 0.0,
            float(later),
            float(services),
            min(slack_before, slack_after) / HOUR,
            1.0 if services == 0 else 0.0,
        )
    return rows
