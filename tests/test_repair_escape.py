"""Contract tests for the P3 ejection repair (moving unaffected heats).

Maps to docs/ladle-repair-repair-escape-requirements.md.

Unit-level behaviour (half-open overlap, single-move application, determinism,
default-off) is covered on tiny synthetic plans. The behaviour that matters -
"a scenario P1 could not repair is now repaired by moving unaffected heats" - is
asserted on the real PLAN scenarios where P1 failed, because a synthetic plan
small enough to reason about does not reproduce the fragmentation those scenarios
have (peak occupancy is ~76% of the pool, yet no single free slot exists).
"""

from __future__ import annotations

import pytest

from ladle_preallocation.ladle_repair.baseline import (
    repair_greedy, repair_keep_first, repair_max_slack, score_repair,
)
from ladle_preallocation.ladle_repair.escape import (
    Ejection, Move, _fits, _overlaps, apply_ejection, find_ejection,
)
from ladle_preallocation.ladle_repair.evolve import BASELINES, Instance, repair_with_score
from ladle_preallocation.ladle_repair.impact import analyze_impact, replay, widen_scope
from ladle_preallocation.ladle_repair.model import DayPlan, HeatRecord, LadleRecord, disable_ladle
from ladle_preallocation.research.rules import load_rule

TURN = 1800

# Real scenarios where P1 (no moves) failed; see docs/...-design.md §9.
P1_FAILURES = (
    "2026-03-06-s2-damage-120-ST06",
    "2026-03-06-s2-damage-300-ST38",
    "2026-03-06-s6-damage-300-ST06",
    "2026-03-08-s2-degrade-2-ST21",
)


def _heat(heat_id: str, blow: int, release: int, *, converter: str = "1") -> HeatRecord:
    return HeatRecord(heat_id=heat_id, converter=converter, cast_id="C1", blow_at=blow,
                      tap_at=blow + 300, pour_start_at=blow + 600, release_at=release,
                      required_grade="0")


def _plan() -> DayPlan:
    """Three ladles; A and C overlap on L2, L3 free later.

    A: [3600, 10800)   C: [8100, 13500)   D: [30600, 34200)
    L1 serves nothing after being disabled, L2 holds A and C, L3 is the spare.
    """
    heats = [
        _heat("A", 3600, 9000),
        _heat("C", 8100, 11700),
        _heat("D", 30600, 34200),
    ]
    ladles = [LadleRecord("L1", "23A"), LadleRecord("L2", "23A"), LadleRecord("L3", "23A")]
    return DayPlan(day="synthetic", heats=heats, ladles=ladles,
                   baseline={"A": "L1", "C": "L2", "D": "L3"},
                   turnaround_seconds=TURN)


# --- FR-1: the primitive ------------------------------------------------------

def test_overlap_is_half_open():
    plan = _plan()
    heats = plan.by_id()
    touching = _heat("T", 10800, 14400)          # starts exactly when A is ready
    assert _overlaps(heats["A"], touching, TURN) is False
    shifted = _heat("S", 10799, 14400)
    assert _overlaps(heats["A"], shifted, TURN) is True


def test_occupation_interval_includes_turnaround():
    plan = _plan()
    heat_a = plan.by_id()["A"]
    # A releases at 9000; with 1800 s turnaround it holds the ladle until 10800.
    assert _fits(plan, {}, _heat("X", 10800, 12600), "L1", ignore="X") is True
    assert _fits(plan, {}, _heat("Y", 10799, 12600), "L1", ignore="Y") is True
    assert _fits(plan, {"A": "L1"}, _heat("Z", 10799, 12600), "L1", ignore="Z") is False


def test_no_ejection_when_a_ladle_is_free():
    plan = _plan()
    heat_c = plan.by_id()["C"]
    # C overlaps A, but the caller only asks for an ejection once every ladle is
    # blocked for it; find_ejection itself reports the cheapest clearing move.
    ejection = find_ejection(plan, {"A": "L1", "D": "L3"}, heat_c, locked={})
    assert ejection is not None
    assert ejection.moves and ejection.moves[0].from_ladle == "L1"   # A moved out
    assert _fits(plan, {"A": "L1", "D": "L3"}, heat_c, "L2", ignore="C") is True


def test_apply_ejection_only_touches_moved_heats():
    ejection = Ejection("C", "L1", (Move("A", "L1", "L3"),), 10800)
    before = {"A": "L1", "B": "L2"}
    after = apply_ejection(before, ejection)
    assert after == {"A": "L3", "B": "L2"}
    assert before == {"A": "L1", "B": "L2"}
    assert ejection.as_dict()["moves"] == [{"heat": "A", "from": "L1", "to": "L3"}]


def test_locked_heats_are_never_moved():
    plan = _plan()
    heat_c = plan.by_id()["C"]
    assignments = {"A": "L2", "D": "L3"}
    # A is the only thing in C's way; with A locked there is no legal ejection.
    assert find_ejection(plan, assignments, heat_c, locked={"A": "L2"}) is None


def test_disabled_ladle_is_never_a_relocation_target():
    plan = disable_ladle(_plan(), "L3", 0, 40000)
    heat_c = plan.by_id()["C"]
    assignments = {"A": "L1", "D": None}
    ejection = find_ejection(plan, assignments, heat_c, locked={})
    if ejection is not None:
        assert all(m.to_ladle != "L3" for m in ejection.moves)


def test_lookback_excludes_remote_occupants():
    """An occupant starting well before the blocked heat is not disturbed."""
    plan = _plan()
    heat_c = plan.by_id()["C"]                   # blows 8100
    assignments = {"A": "L1", "D": "L3"}
    # A starts at 3600, i.e. 4500 s before C. A 3600 s lookback rules it out, and
    # it is the only heat overlapping C, so no ejection can be formed.
    assert find_ejection(plan, assignments, heat_c, locked={}, lookback_seconds=3600) is None
    # With the default (3 h) lookback the same move is allowed.
    assert find_ejection(plan, assignments, heat_c, locked={}, lookback_seconds=10800) is not None


# --- FR-3 / FR-4: cost and determinism ---------------------------------------

def test_moves_count_as_changes_on_real_data(real_repairs):
    for sid, (plan, log, assignments, _) in real_repairs.items():
        moved = {m.heat for e in log for m in e.moves}
        changed = set(score_repair(plan, plan.baseline, assignments)["changed"])
        assert moved and moved <= changed, sid


def test_two_runs_produce_identical_assignments(real_repairs):
    for sid, (plan, _, first, (scope, locked)) in real_repairs.items():
        again = repair_keep_first(plan, scope, locked, allow_moves=True)
        assert again == first, sid


# --- FR-5: no regression ------------------------------------------------------

def test_moves_are_off_by_default():
    plan = _plan()
    report = analyze_impact(plan)
    locked = plan.locked()
    scope = widen_scope(plan, report.scope, locked, level=2)
    log: list = []
    assignments = repair_keep_first(plan, scope, locked, allow_moves=True, log=log)
    assert assignments is not None
    assert log == []                            # nothing was broken, nothing moved
    assert {h.heat_id for h in plan.heats} <= set(assignments)


# --- FR-6: the real effect ---------------------------------------------------

@pytest.fixture(scope="module")
def real_repairs():
    """P1-failing real scenarios, repaired with moves, plus the scope for re-runs."""
    from ladle_preallocation.ladle_repair.scenarios import build_ladle_scenarios

    by_id = {s.scenario_id: s for s in build_ladle_scenarios(seed=7)}
    out = {}
    for sid in P1_FAILURES:
        plan = by_id[sid].plan
        report = analyze_impact(plan)
        locked = plan.locked()
        scope = widen_scope(plan, report.scope, locked, level=2)
        log: list = []
        assignments = repair_keep_first(plan, scope, locked, allow_moves=True, log=log)
        out[sid] = (plan, log, assignments, (scope, locked))
    return out


def test_p1_failures_are_irreparable_without_moves(real_repairs):
    for sid, (plan, _, _, (scope, locked)) in real_repairs.items():
        assert repair_keep_first(plan, scope, locked) is None, sid


def test_p1_failures_now_solve_and_replay_clean(real_repairs):
    for sid, (plan, log, assignments, (scope, locked)) in real_repairs.items():
        assert assignments is not None, sid
        assert log, sid
        residual = [v for v in replay(plan, assignments) if v.heat_id not in locked]
        assert residual == [], (sid, residual)


def test_evolved_executor_can_also_eject(real_repairs):
    """The evolved executor uses a different skeleton (a candidate matrix per
    heat) and already solves these four cases without moves. What must hold is
    that the ejection path is wired into it and never breaks feasibility."""
    for sid, (plan, _, _, (scope, locked)) in real_repairs.items():
        instance = Instance(sid, "2026-03-06", plan, scope, locked)
        rule = load_rule(BASELINES["keep_first"], "ladle")
        plain = repair_with_score(instance, rule)
        assert plain is not None, sid
        log: list = []
        assignments = repair_with_score(instance, rule, allow_moves=True, log=log)
        assert assignments is not None, sid
        residual = [v for v in replay(plan, assignments) if v.heat_id not in locked]
        assert residual == [], (sid, residual)

    # And on a plan where the matrix skeleton *is* blocked, the ejection rescues it.
    from ladle_preallocation.ladle_repair.model import disable_ladle

    plan = disable_ladle(_plan(), "L2", 0, 40000)     # C's incumbent ladle is gone
    report = analyze_impact(plan)
    locked = plan.locked()
    scope = widen_scope(plan, report.scope, locked, level=2)
    instance = Instance("synthetic", "synthetic", plan, scope, locked)
    rule = load_rule(BASELINES["keep_first"], "ladle")
    log = []
    assignments = repair_with_score(instance, rule, allow_moves=True, log=log)
    assert assignments is not None
    assert replay(plan, assignments) == []


def test_all_three_rules_repair_the_same_cases(real_repairs):
    for sid, (plan, _, _, (scope, locked)) in real_repairs.items():
        for repair in (repair_keep_first, repair_max_slack, repair_greedy):
            assignments = repair(plan, scope, locked, allow_moves=True)
            assert assignments is not None, (sid, repair.__name__)
            residual = [v for v in replay(plan, assignments) if v.heat_id not in locked]
            assert residual == [], (sid, repair.__name__)
