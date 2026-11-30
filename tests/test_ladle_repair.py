"""Contract tests for the delay-triggered ladle repair prototype."""

from __future__ import annotations

import pytest

from ladle_preallocation.ladle_repair.baseline import repair_greedy, repair_keep_first, score_repair
from ladle_preallocation.ladle_repair.cpsat_repair import repair_cpsat_min_change
from ladle_preallocation.ladle_repair.impact import analyze_impact, replay, widen_scope
from ladle_preallocation.ladle_repair.model import (
    CONFIRMED, EXECUTED, PREALLOCATED, DayPlan, HeatRecord, LadleRecord,
    delay_heat, extend_release,
)

TURN = 3600  # 60 min: the research-plan example uses a one-hour turnaround


def _heat(heat_id: str, blow: int, *, release: int | None = None, converter: str = "1",
          required: str = "0") -> HeatRecord:
    release = blow + 3600 if release is None else release
    return HeatRecord(heat_id=heat_id, converter=converter, cast_id="C1", blow_at=blow,
                      tap_at=blow + 1200, pour_start_at=blow + 1800, release_at=release,
                      required_grade=required)


def _plan(heats: list[HeatRecord], baseline: dict[str, str], *, snapshot_at: int = 0,
          confirmed: dict[str, str] | None = None) -> DayPlan:
    ladles = sorted({LadleRecord(ladle_id, "22A") for ladle_id in baseline.values()},
                    key=lambda ladle: ladle.ladle_id)
    return DayPlan(day="synthetic", heats=heats, ladles=ladles, baseline=dict(baseline),
                   turnaround_seconds=TURN, snapshot_at=snapshot_at,
                   confirmed=dict(confirmed or {}))


# --- the minimal case from the research plan --------------------------------
#
# ST22 serves H1, H2, H4; H4 has only 2 minutes of slack. Postponing H2 by 5
# minutes pushes its release past H4's start.
# 08:00 H1 blow, 09:10 release -> ready 09:40
# 11:10 H2 blow, 13:20 release -> ready 13:50
# 14:22 H4 blow (slack 32 min in this scale; use 14:00 + 2 min below)


def _timeline_case() -> DayPlan:
    heats = [
        _heat("H1", 8 * 3600, release=9 * 3600 + 600),
        _heat("H2", 11 * 3600 + 600, release=13 * 3600 + 1200),
        _heat("H4", 14 * 3600 + 1320),   # 14:22
        _heat("H9", 10 * 3600, converter="2"),
    ]
    heats[2] = _heat("H4", 14 * 3600 + 1320, release=15 * 3600)
    plan = _plan(heats, {"H1": "ST22", "H2": "ST22", "H4": "ST22", "H9": "ST23"})
    assert plan.turnaround_seconds == 3600
    return plan


def test_postponing_the_heat_itself_keeps_it_feasible_but_breaks_its_successor():
    plan = _timeline_case()
    assert replay(plan, plan.baseline) == []

    updated = delay_heat(plan, "H2", 300, propagate_converter=False)
    report = analyze_impact(updated)

    # H2 itself is untouched by a later start, but its later release now
    # overlaps H4's occupation of the same ladle.
    assert "H4" in report.direct
    assert "H2" not in report.direct or "occupation_overlap" in {v.code for v in report.violations}
    assert {v.code for v in report.violations} == {"not_ready"}


def test_delaying_the_previous_release_breaks_the_heat_itself():
    plan = _timeline_case()
    updated = extend_release(plan, "H1", 6 * 3600)
    report = analyze_impact(updated)
    assert "H2" in report.direct


def test_confirmed_and_executed_bindings_are_never_changed():
    plan = _timeline_case()
    plan.snapshot_at = 9 * 3600           # H1 and H9 became facts
    plan.confirmed = {"H4": "ST22"}       # dispatcher confirmed H4
    updated = delay_heat(plan, "H2", 300, propagate_converter=False)
    report = analyze_impact(updated)
    locked = plan.locked()

    assert locked["H1"] == "ST22"
    assert locked["H4"] == "ST22"
    assert "H1" not in report.scope and "H4" not in report.scope

    assignments = repair_greedy(updated, report.scope, locked)
    assert assignments is not None
    assert assignments["H1"] == "ST22" and assignments["H4"] == "ST22"


def test_binding_status_reflects_snapshot_and_confirmation():
    plan = _timeline_case()
    plan.snapshot_at = 10 * 3600
    plan.confirmed = {"H2": "ST22"}
    assert plan.binding_status("H1") == EXECUTED
    assert plan.binding_status("H2") == CONFIRMED
    assert plan.binding_status("H4") == PREALLOCATED


def test_repair_is_verified_by_independent_replay_and_reports_changes():
    plan = _timeline_case()
    updated = delay_heat(plan, "H2", 300, propagate_converter=False)
    report = analyze_impact(updated)
    locked = plan.locked()
    scope = widen_scope(updated, report.scope, locked, level=1)
    assignments = repair_keep_first(updated, scope, locked)
    assert assignments is not None
    scored = score_repair(updated, plan.baseline, assignments)
    assert scored["feasible"] is True
    assert scored["changed_count"] >= 1
    assert "H4" in scored["changed"]


def test_cpsat_matches_or_beats_the_heuristic_on_change_count():
    plan = _timeline_case()
    updated = delay_heat(plan, "H2", 300, propagate_converter=False)
    report = analyze_impact(updated)
    locked = plan.locked()
    scope = widen_scope(updated, report.scope, locked, level=1)
    heuristic = repair_keep_first(updated, scope, locked)
    solved = repair_cpsat_min_change(updated, scope, locked, time_limit_seconds=5)
    assert solved is not None
    assert solved["status"] in {"OPTIMAL", "FEASIBLE"}
    assert score_repair(updated, plan.baseline, solved["assignments"])["changed_count"] <= \
        score_repair(updated, plan.baseline, heuristic)["changed_count"]


def test_no_impact_when_slack_absorbs_the_postponement():
    heats = [_heat("A", 8 * 3600, release=9 * 3600), _heat("B", 12 * 3600, release=13 * 3600)]
    plan = _plan(heats, {"A": "ST22", "B": "ST22"})
    updated = delay_heat(plan, "A", 300, propagate_converter=False)
    assert analyze_impact(updated).direct == []


def test_widen_scope_progression():
    plan = _timeline_case()
    updated = delay_heat(plan, "H2", 300, propagate_converter=False)
    report = analyze_impact(updated)
    locked = plan.locked()
    s0 = widen_scope(updated, report.scope, locked, level=0)
    s2 = widen_scope(updated, report.scope, locked, level=2)
    assert set(s0) == set(report.scope)
    assert set(s2) == {heat.heat_id for heat in updated.heats} - set(locked)
    assert set(s0) <= set(s2)
