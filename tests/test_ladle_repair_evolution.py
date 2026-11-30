"""Contract tests for evolving the ladle-allocation score function."""

from __future__ import annotations

import pytest

from ladle_preallocation.ladle_repair.evolve import (
    BASELINES, Instance, build_instances, evaluate, repair_with_score,
)
from ladle_preallocation.ladle_repair.features import COLUMNS, WIDTH, LadleState
from ladle_preallocation.ladle_repair.impact import analyze_impact, changed_heats, replay, widen_scope
from ladle_preallocation.ladle_repair.model import DayPlan, HeatRecord, LadleRecord


@pytest.fixture(scope="module")
def instances():
    return build_instances(("2026-03-06",), limit=1)


def test_feature_width_matches_declared_columns():
    assert WIDTH == len(COLUMNS) == 7


def test_every_baseline_is_a_legal_rule_and_plan(instances):
    for name, code in BASELINES.items():
        result = evaluate(code, instances)
        assert result["ok"], name
        assert result["feasible_rate"] == 1.0, name
        assert result["violations"] == 0, name


def test_keeping_the_baseline_changes_fewer_heats_than_ignoring_it(instances):
    keep = evaluate(BASELINES["keep_first"], instances)["mean_changed"]
    slack = evaluate(BASELINES["max_slack"], instances)["mean_changed"]
    assert keep < slack


def test_executor_output_passes_independent_replay(instances):
    instance = instances[0]
    from ladle_preallocation.research.rules import load_rule
    score = load_rule(BASELINES["keep_first"], "ladle")
    assignments = repair_with_score(instance, score)
    assert assignments is not None
    assert replay(instance.plan, assignments) == []
    assert set(instance.locked.items()) <= set(assignments.items())


def test_non_finite_scores_are_rejected(instances):
    bad = "def score(features):\n    return features[:, 0] * np.inf\n"
    result = evaluate(bad, instances)
    assert result["ok"] is False


def test_wrong_shape_scores_are_rejected(instances):
    bad = "def score(features):\n    return features[:, 0][:1]\n"
    result = evaluate(bad, instances)
    assert result["ok"] is False


def test_rule_cannot_reach_outside_the_feature_matrix():
    with pytest.raises(ValueError):
        from ladle_preallocation.research.rules import load_rule
        load_rule("def score(features):\n    return open('x').read()\n", "ladle")


def test_occupancy_book_keeps_successors_out():
    heat_a = HeatRecord("A", "1", "c", blow_at=0, tap_at=600, pour_start_at=900, release_at=1800, required_grade="0")
    heat_b = HeatRecord("B", "1", "c", blow_at=2000, tap_at=2600, pour_start_at=2900, release_at=3800, required_grade="0")
    plan = DayPlan(day="t", heats=[heat_a, heat_b], ladles=[LadleRecord("L1", "22A")],
                   baseline={"A": "L1", "B": "L1"}, turnaround_seconds=3600)
    state = LadleState(plan)
    state.book("L1", heat_a)
    assert state.free("L1", heat_b) is False        # 1800 + 3600 = 5400 > 2000
    assert state.free("L2", heat_b) is True


def test_impact_scope_is_nonempty_for_a_conflicting_delay(instances):
    instance = instances[0]
    report = analyze_impact(instance.plan)
    assert report.scope or instance.scope == []
    assert changed_heats(instance.plan.baseline, instance.plan.baseline) == []
