"""Contract tests for ladle-side disturbances (P1): outage, damage, degradation.

Each test maps to a requirement in docs/ladle-repair-ladle-disturbance-requirements.md.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from ladle_preallocation.ladle_repair.baseline import feasible, repair_keep_first, score_repair
from ladle_preallocation.ladle_repair.cpsat_repair import repair_cpsat_min_change
from ladle_preallocation.ladle_repair.evolve import BASELINES, Instance, prune_ladles, repair_with_score
from ladle_preallocation.ladle_repair.features import LadleState
from ladle_preallocation.ladle_repair.impact import analyze_impact, replay, widen_scope
from ladle_preallocation.ladle_repair.model import (
    DAMAGED, GRADE_LEVEL, DayPlan, HeatRecord, LadleRecord, Outage,
    damage_ladle, degrade_ladle, disable_ladle, grade_allows, grade_level, return_ladle,
    set_grade_rule, usability_violation,
)
from ladle_preallocation.research.rules import load_rule

TURN = 1800


def _heat(heat_id: str, blow: int, release: int, *, required: str = "0", converter: str = "1") -> HeatRecord:
    return HeatRecord(heat_id=heat_id, converter=converter, cast_id="C1", blow_at=blow,
                      tap_at=blow + 600, pour_start_at=blow + 900, release_at=release,
                      required_grade=required)


def _plan(*, snapshot_at: int = 0) -> DayPlan:
    """Three ladles, three non-overlapping heats on L1, one heat on L2, L3 idle.

    Occupation = [blow, release + 1800):
      A on L1: [ 3600, 10800)      C on L1: [21600, 28800)
      B on L1: [12600, 19800)      D on L2: [ 7200, 14400)
    """
    heats = [
        _heat("A", 3600, 9000),
        _heat("D", 7200, 12600, converter="2", required="26A"),
        _heat("B", 12600, 18000, required="23A"),
        _heat("C", 21600, 27000),
    ]
    ladles = [LadleRecord("L1", "23A"), LadleRecord("L2", "27A"), LadleRecord("L3", "22A")]
    return DayPlan(day="synthetic", heats=heats, ladles=ladles,
                   baseline={"A": "L1", "B": "L1", "C": "L1", "D": "L2"},
                   turnaround_seconds=TURN, snapshot_at=snapshot_at)


# --- FR-2: half-open overlap boundaries --------------------------------------

@pytest.mark.parametrize("window, expected", [
    ((0, 12600), False),         # ends exactly when B starts: touch, usable
    ((19800, 25000), False),     # starts exactly when B is ready again: touch, usable
    ((13000, 14000), True),      # inside B's occupation
    ((10000, 25000), True),      # covers B entirely
    ((10000, 13000), True),      # overlaps B's start
    ((19000, 25000), True),      # overlaps B's end
])
def test_outage_boundaries(window, expected):
    plan = disable_ladle(_plan(), "L1", *window)
    heat_b = plan.by_id()["B"]
    blocked = usability_violation(plan, "L1", heat_b) == "ladle_unavailable"
    assert blocked is expected


def test_empty_and_unknown_outage_rejected():
    with pytest.raises(ValueError, match="empty_outage"):
        disable_ladle(_plan(), "L1", 100, 100)
    with pytest.raises(ValueError, match="unknown_ladle"):
        disable_ladle(_plan(), "L9", 0, 100)


# --- FR-1 / FR-3: injection primitives ---------------------------------------

def test_injection_is_pure():
    plan = _plan()
    heats_before, baseline_before = list(plan.heats), dict(plan.baseline)
    disabled = disable_ladle(plan, "L1", 0, 100)
    degraded = degrade_ladle(disabled, "L2", "25A")
    assert plan.outages == () and plan.degraded == {}
    assert plan.heats == heats_before and plan.baseline == baseline_before
    assert len(disabled.outages) == 1 and disabled.degraded == {}
    assert degraded.degraded == {"L2": "25A"} and len(degraded.outages) == 1


def test_damage_runs_to_day_end():
    plan = damage_ladle(_plan(), "L1", 15000)
    (outage,) = plan.outages
    assert outage.kind == DAMAGED
    assert outage.start_at == 15000 and outage.end_at == plan.day_end()
    assert plan.day_end() >= 86400


def test_return_ladle_shortens_the_open_outage():
    plan = return_ladle(damage_ladle(_plan(), "L1", 15000), "L1", 20000)
    (outage,) = plan.outages
    assert (outage.start_at, outage.end_at) == (15000, 20000)
    heat_c = plan.by_id()["C"]                       # starts 21600, after the return
    assert usability_violation(plan, "L1", heat_c) is None
    heat_b = plan.by_id()["B"]                       # still inside the damage window
    assert usability_violation(plan, "L1", heat_b) == "ladle_unavailable"


def test_return_before_outage_start_removes_it():
    plan = return_ladle(disable_ladle(_plan(), "L1", 15000, 20000), "L1", 14000)
    assert plan.outages == ()


def test_return_only_touches_the_earliest_open_outage():
    plan = disable_ladle(_plan(), "L1", 1000, 2000)              # already over at 5000
    plan = disable_ladle(plan, "L1", 15000, 20000)
    plan = disable_ladle(plan, "L1", 30000, 40000)
    plan = return_ladle(plan, "L1", 16000)
    windows = sorted((o.start_at, o.end_at) for o in plan.outages)
    assert windows == [(1000, 2000), (15000, 16000), (30000, 40000)]


# --- FR-4: all four feasibility consumers -----------------------------------

def test_replay_flags_unavailable_ladle():
    plan = disable_ladle(_plan(), "L1", 13000, 14000)
    codes = {(v.heat_id, v.code) for v in replay(plan, plan.baseline)}
    assert codes == {("B", "ladle_unavailable")}


def test_baseline_and_executor_skip_unavailable_ladle():
    plan = disable_ladle(_plan(), "L3", 0, 86400)
    heat_b = plan.by_id()["B"]
    assert feasible(plan, {}, heat_b, "L3") is False
    state = LadleState(plan)
    assert state.free("L3", heat_b) is False
    assert state.free("L2", heat_b) is True


def _repair_case() -> tuple[DayPlan, list[str], dict[str, str]]:
    plan = disable_ladle(_plan(), "L1", 13000, 14000)          # B must leave L1
    report = analyze_impact(plan)
    locked = plan.locked()
    return plan, widen_scope(plan, report.scope, locked, level=1), locked


def test_every_method_moves_the_heat_off_the_unavailable_ladle():
    plan, scope, locked = _repair_case()
    heuristic = repair_keep_first(plan, scope, locked)
    assert heuristic is not None and heuristic["B"] != "L1"
    assert replay(plan, heuristic) == []

    instance = Instance("t", "synthetic", plan, scope, locked)
    evolved = repair_with_score(instance, load_rule(BASELINES["keep_first"], "ladle"))
    assert evolved is not None and evolved["B"] != "L1"
    assert replay(plan, evolved) == []


def test_cpsat_never_uses_unavailable_ladle():
    plan, scope, locked = _repair_case()
    solved = repair_cpsat_min_change(plan, scope, locked, time_limit_seconds=5)
    assert solved is not None
    assert solved["assignments"]["B"] != "L1"
    assert solved["violations"] == []
    # B was the only heat that had to move.
    assert score_repair(plan, plan.baseline, solved["assignments"])["changed_count"] == 1


def test_cpsat_reports_no_solution_when_every_ladle_is_out():
    plan = _plan()
    for ladle_id in ("L1", "L2", "L3"):
        plan = disable_ladle(plan, ladle_id, 13000, 14000)
    report = analyze_impact(plan)
    assert repair_cpsat_min_change(plan, report.scope, plan.locked(), time_limit_seconds=2) is None
    assert repair_keep_first(plan, report.scope, plan.locked()) is None


def test_pruning_keeps_the_disturbance():
    plan = degrade_ladle(disable_ladle(_plan(), "L1", 0, 100), "L1", "22A", at=50)
    pruned = prune_ladles(plan, keep_count=1)
    assert [ladle.ladle_id for ladle in pruned.ladles] == ["L1"]
    assert pruned.outages == plan.outages and pruned.degraded == {"L1": "22A"}
    assert pruned.degraded_at == {"L1": 50}


# --- FR-5: facts on locked heats --------------------------------------------

def test_locked_heat_in_outage_becomes_a_fact():
    plan = disable_ladle(_plan(snapshot_at=13000), "L1", 14000, 15000)   # B already blowing
    report = analyze_impact(plan)
    assert [v.heat_id for v in report.infeasible_facts] == ["B"]
    assert report.infeasible_facts[0].code == "ladle_unavailable"
    assert "B" not in report.direct and "B" not in report.scope
    assert report.as_dict()["infeasible_facts"][0]["heat_id"] == "B"


def test_no_facts_key_when_there_are_none():
    assert "infeasible_facts" not in analyze_impact(_plan()).as_dict()


# --- FR-6: incremental impact -----------------------------------------------

def test_incremental_impact_ignores_pre_existing_violations():
    plan = disable_ladle(_plan(), "L1", 13000, 14000)
    pre = frozenset((v.heat_id, v.code) for v in replay(plan, plan.baseline))
    assert analyze_impact(plan, baseline_violations=pre).direct == []
    assert analyze_impact(plan).direct == ["B"]


# --- Assumption A1: degradation band ----------------------------------------

@pytest.mark.parametrize("code, level", [
    ("23A", 23), ("26a", 26), (" 22A ", 22),
    ("0", None), ("4", None), ("5", None), ("W3A", None), ("", None), (None, None), ("0A", None),
])
def test_grade_level_parsing(code, level):
    assert grade_level(code) == level


def test_degrade_only_removes_the_lost_band():
    plan = set_grade_rule(degrade_ladle(_plan(), "L2", "24A"), GRADE_LEVEL)   # 27A -> 24A loses (24, 27]
    assert grade_allows(plan, "L2", "26A") is False        # in the lost band
    assert grade_allows(plan, "L2", "23A") is True         # below the new level
    assert grade_allows(plan, "L2", "5") is True           # numeric scale: unbounded
    assert grade_allows(plan, "L3", "26A") is True         # not degraded: unconstrained
    codes = {(v.heat_id, v.code) for v in replay(plan, plan.baseline)}
    assert codes == {("D", "grade_mismatch")}


def test_degrade_has_no_effect_with_grade_rule_off():
    plan = degrade_ladle(_plan(), "L2", "21A")
    assert replay(plan, plan.baseline) == []


def test_degrade_does_not_rejudge_services_that_blew_earlier():
    # D blows at 7200 on L2 (27A, requires 26A). A downgrade found at 8000
    # must not turn D into a violation or a fact: it was poured under 27A.
    plan = set_grade_rule(degrade_ladle(_plan(snapshot_at=8000), "L2", "24A"), GRADE_LEVEL)
    assert plan.degraded_at == {"L2": 8000}
    assert replay(plan, plan.baseline) == []
    report = analyze_impact(plan)
    assert report.direct == [] and report.infeasible_facts == []
    heat_d = plan.by_id()["D"]
    assert plan.grade_of("L2", heat_d.blow_at) == "27A"
    assert plan.grade_of("L2") == "24A"
    # The same downgrade effective before D blows does bind it.
    early = set_grade_rule(degrade_ladle(_plan(), "L2", "24A", at=7200), GRADE_LEVEL)
    assert {(v.heat_id, v.code) for v in replay(early, early.baseline)} == {("D", "grade_mismatch")}


def test_degraded_heat_is_repaired_onto_a_usable_ladle():
    plan = set_grade_rule(degrade_ladle(_plan(), "L2", "24A"), GRADE_LEVEL)
    report = analyze_impact(plan)
    assert report.direct == ["D"]
    locked = plan.locked()
    scope = widen_scope(plan, report.scope, locked, level=1)
    repaired = repair_keep_first(plan, scope, locked)
    assert repaired is not None and repaired["D"] != "L2"
    assert replay(plan, repaired) == []


# --- NFR: no disturbance, no behaviour change --------------------------------

def test_no_disturbance_behaviour_unchanged():
    plan = _plan()
    assert plan.outages == () and plan.degraded == {} and plan.grade_rule == "off"
    assert replay(plan, plan.baseline) == []
    assert analyze_impact(plan).direct == []
    for ladle in plan.ladles:
        for heat in plan.heats:
            assert usability_violation(plan, ladle.ladle_id, heat) is None


def test_legacy_equality_flag_still_works():
    plan = _plan()
    # D requires 26A on a 27A ladle (unequal); B requires 23A on a 23A ladle.
    codes = {v.heat_id for v in replay(plan, plan.baseline, assume_grade_rule=True)}
    assert codes == {"D"}


def test_outage_record_round_trips():
    outage = Outage("L1", 1, 2, kind=DAMAGED, note="x")
    assert Outage(**outage.as_dict()) == outage
    assert replace(outage, end_at=5).overlaps(4, 10)


# --- FR-7 / FR-9: real-data scenario generation ------------------------------

@pytest.fixture(scope="module")
def ladle_scenarios():
    from ladle_preallocation.ladle_repair.scenarios import build_ladle_scenarios

    return build_ladle_scenarios(seed=7, days=("2026-03-07",))


def test_scenario_generation_is_reproducible(ladle_scenarios):
    from ladle_preallocation.ladle_repair.scenarios import build_ladle_scenarios

    again = build_ladle_scenarios(seed=7, days=("2026-03-07",))
    assert [s.as_dict() for s in again] == [s.as_dict() for s in ladle_scenarios]
    assert {s.kind for s in ladle_scenarios} == {"disable", "damage", "degrade"}


def test_every_ladle_scenario_hits_a_changeable_heat(ladle_scenarios):
    for scenario in ladle_scenarios:
        report = analyze_impact(scenario.plan)
        assert report.direct, scenario.scenario_id


def test_time_scenarios_have_no_detail_block():
    from ladle_preallocation.ladle_repair.scenarios import Scenario

    row = Scenario("x", "d", "delay", 60, 0, _plan()).as_dict()
    assert "detail" not in row


def test_ladle_scenario_run_is_honest(ladle_scenarios):
    from ladle_preallocation.ladle_repair.scenarios import run_ladle_scenario, summarize_ladle

    picked = {s.kind: s for s in ladle_scenarios}
    rows = [run_ladle_scenario(s, cpsat_limit=2.0) for s in picked.values()]
    for row in rows:
        for name, entry in row["methods"].items():
            if entry.get("feasible"):
                assert entry["violations"] == [], (row["scenario_id"], name)
    summary, timing = summarize_ladle(rows)
    assert set(summary["by_kind"]) == {"disable", "damage", "degrade"}
    assert "mean_seconds" not in summary["methods"]["cpsat"]
    assert "mean_seconds" in timing["cpsat"]
    assert "A1" in summary["assumptions"]["degrade"]
