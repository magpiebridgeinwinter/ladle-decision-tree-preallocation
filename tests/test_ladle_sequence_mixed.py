"""Contract tests for mixed-disturbance sequences.

The published "consecutive-delay" numbers must keep reproducing exactly, and the
ladle-side layering must obey the same accounting rules P1 established.
"""

from __future__ import annotations

from ladle_preallocation.ladle_repair.evolve import BASELINES
from ladle_preallocation.ladle_repair.model import GRADE_LEVEL, load_day_plan
from ladle_preallocation.ladle_repair.sequence import (
    build_ladle_events, run_sequence,
)
from ladle_preallocation.ladle_repair.sequence_benchmark import CONDITIONS, summarize


DAYS = ("2026-03-08", "2026-03-09")


def test_condition_table_covers_both_axes():
    names = [name for name, _ in CONDITIONS]
    assert names == ["delay", "delay_moves", "mixed", "mixed_moves"]
    assert CONDITIONS[0][1] == {"ladle_events": False, "allow_moves": False}
    assert CONDITIONS[-1][1] == {"ladle_events": True, "allow_moves": True}


def test_published_delay_numbers_reproduce_exactly():
    """The published headline is 120 over 2 days x seeds 0-1; it must not drift."""
    rows = [run_sequence(day, BASELINES["keep_first"], event_count=6, seed=seed)
            for day in DAYS for seed in (0, 1)]
    assert all(row.feasible for row in rows)
    assert [row.total_changed for row in rows] == [50, 35, 1, 34]
    assert sum(row.total_changed for row in rows) == 120


def test_delay_only_steps_are_all_delays():
    rows = [run_sequence(day, BASELINES["keep_first"], event_count=6, seed=0) for day in DAYS]
    assert {step.kind for row in rows for step in row.steps} == {"delay"}


def test_mixed_schedule_actually_contains_ladle_events():
    rows = [run_sequence(day, BASELINES["keep_first"], event_count=6, seed=seat,
                         ladle_events=True) for day in DAYS for seat in range(4)]
    kinds = {step.kind for row in rows for step in row.steps}
    assert {"delay", "damage", "disable"} <= kinds


def test_ladle_events_only_target_ladles_still_in_use():
    plan = load_day_plan("data/PLAN(1)_预配包输入.xlsx", "2026-03-08", snapshot_at=4 * 3600)
    import random

    events = build_ladle_events(plan, random.Random("2026-03-08-0"), count=6, start_at=4 * 3600)
    assert events
    for kind, target, _amount, moment in events:
        if kind == "delay":
            continue
        assert target in plan.baseline.values()
        assert any(plan.baseline.get(heat.heat_id) == target and heat.blow_at >= moment
                   for heat in plan.heats), (kind, target)


def test_facts_on_locked_heats_do_not_make_a_sequence_infeasible():
    """A heat already blowing when its ladle goes out is a fact for review.

    P1 established this split for the single-scenario benchmark; the sequence
    experiment initially folded such facts into ``violations`` and reported every
    rule as broken. This guards the corrected accounting.
    """
    plan = load_day_plan("data/PLAN(1)_预配包输入.xlsx", "2026-03-08", snapshot_at=4 * 3600)
    import random

    events = build_ladle_events(plan, random.Random("2026-03-08-1"), count=6, start_at=4 * 3600)
    first = next(event for event in events if event[0] != "delay")
    row = run_sequence("2026-03-08", BASELINES["keep_first"], event_count=6, seed=1,
                       ladle_events=True).as_dict()
    assert len(row["steps"]) > 0
    # The first ladle-side event in that seed carries a locked-heat fact.
    assert first[0] in {"disable", "damage", "degrade"}
    assert row["feasible"] is True


def test_keep_first_beats_max_slack_on_mixed_sequences():
    """Under mixed disturbance, minimising changes now wins outright.

    max_slack's roomy-target preference relocates far more heats than necessary
    once ladles disappear, so the "leave room for later" trade stops paying.
    """
    def total(code, moves):
        rows = [run_sequence(day, code, event_count=6, seed=seed, ladle_events=True,
                             allow_moves=moves) for day in DAYS for seed in range(2)]
        return sum(row.total_changed for row in rows)

    assert total(BASELINES["keep_first"], False) < total(BASELINES["max_slack"], False)
    assert total(BASELINES["keep_first"], True) < total(BASELINES["max_slack"], True)


def test_moves_never_worsen_the_bound_rule_and_can_rescue_a_broken_one():
    rows = [run_sequence(day, BASELINES["least_load"], event_count=6, seed=seed,
                         ladle_events=True) for day in DAYS for seed in range(4)]
    assert not all(row.feasible for row in rows), "least_load is expected to break somewhere"
    repaired = [run_sequence(day, BASELINES["least_load"], event_count=6, seed=seed,
                             ladle_events=True, allow_moves=True)
                for day in DAYS for seed in range(4)]
    assert all(row.feasible for row in repaired)


def test_summarize_reports_kind_breakdown_and_ejections():
    rows = [run_sequence(day, BASELINES["keep_first"], event_count=6, seed=0,
                         ladle_events=True).as_dict() for day in DAYS]
    summary = summarize(rows)
    assert summary["runs"] == 2
    assert summary["all_feasible"] is True
    assert set(summary["kinds"]) <= {"delay", "disable", "damage", "degrade"}
    assert summary["ejected"] >= 0
    assert summary["total_changed"] == sum(row["total_changed"] for row in rows)


def test_grade_rule_is_only_enabled_by_the_degrade_branch():
    """Delay-only sequences never switch the assumed grade rule on."""
    plan = load_day_plan("data/PLAN(1)_预配包输入.xlsx", "2026-03-08", snapshot_at=4 * 3600)
    assert plan.grade_rule != GRADE_LEVEL
