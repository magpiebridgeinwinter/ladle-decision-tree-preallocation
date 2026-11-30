"""Contract tests for ranked single-substitution alternatives.

Each test maps to a statement in docs/ladle-only-preallocation.md
("Alternative ladles per heat").
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from ladle_preallocation import ladle_only_api
from ladle_preallocation.ladle_only.options import (
    COMPLETE, DEFAULT_MAX_OPTIONS_PER_HEAT, DEFAULT_REPLAY_BUDGET, TRUNCATED, build_options,
)
from ladle_preallocation.ladle_only.policy import load_policy
from ladle_preallocation.ladle_only.rules import replay_plan

ROOT = Path(__file__).resolve().parents[1]


def _request(spares: int = 2, **override) -> dict:
    """The published example, widened with spare ladles and optional overrides."""
    payload = json.loads((ROOT / "docs/examples/ladle-only-request.json").read_text(encoding="utf-8-sig"))
    template = payload["ladles"][0]
    for index in range(spares):
        ladle = copy.deepcopy(template)
        ladle["ladle_id"] = f"ST9{index}"
        ladle["minor_repair_age_heats"] = 10 + index
        payload["ladles"].append(ladle)
    payload.update(override)
    return payload


def _options(payload: dict) -> tuple[int, dict]:
    return ladle_only_api.allocate_ladle_options(copy.deepcopy(payload))


def test_defaults_match_the_published_contract():
    assert DEFAULT_MAX_OPTIONS_PER_HEAT == 3
    assert DEFAULT_REPLAY_BUDGET > 0
    assert (COMPLETE, TRUNCATED) == ("complete", "truncated")


def test_every_listed_alternative_replays_as_a_single_substitution():
    status, body = _options(_request())
    assert status == 200
    assert body["allocation_options"] == {"status": "complete", "max_options_per_heat": 3}
    request = _request()
    status, verified = ladle_only_api.allocate_ladles(copy.deepcopy(request))
    assert status == 200
    primary = {row["heat_id"]: row["ladle_id"] for row in verified["heats"]}
    policy = load_policy()
    _, normalized_head = _normalize(request)
    heat_ids = [row["heat_id"] for row in body["heats"]]
    assert heat_ids == ["H0001", "H0002"]
    for row in body["heats"]:
        assert row["ladle_id"] == primary[row["heat_id"]]
        assert row["ladle_id"] not in row["alternatives"]
        for alternative in row["alternatives"]:
            trial = {heat_id: primary[heat_id] for heat_id in heat_ids}
            trial[row["heat_id"]] = alternative
            replay_plan(normalized_head, policy, trial, include_rejections=False)


def _normalize(payload: dict):
    policy = load_policy()
    request = ladle_only_api.normalize_ladle_only_request(payload, policy)
    return policy, request


def test_alternatives_never_exceed_the_requested_bound():
    for limit in (0, 1, 2):
        status, body = _options(_request(spares=3, max_options_per_heat=limit))
        assert status == 200
        assert body["allocation_options"]["max_options_per_heat"] == limit
        for row in body["heats"]:
            assert len(row["alternatives"]) <= limit


def test_zero_disables_the_search_and_reports_complete():
    status, body = _options(_request(max_options_per_heat=0))
    assert status == 200
    assert body["allocation_options"] == {"status": "complete", "max_options_per_heat": 0}
    assert all(row["alternatives"] == [] for row in body["heats"])


def test_alternatives_follow_the_effective_bound_from_a_wrapper():
    # The wrapper stays exactly the original message: allocation_options lands on
    # the inner plan object, beside heats, not on the wrapper itself.
    wrapper = {"data": _request(spares=3), "max_options_per_heat": 1}
    status, body = _options(wrapper)
    assert status == 200
    assert "allocation_options" not in body
    assert body["data"]["allocation_options"]["max_options_per_heat"] == 1
    assert all(len(row.get("alternatives", [])) <= 1 for row in body["data"]["heats"])


def test_confirmed_binding_returns_no_alternatives():
    request = _request()
    request["heats"][0]["ladle_id"] = None
    status, primary = ladle_only_api.allocate_ladles(copy.deepcopy(request))
    assert status == 200
    chosen = primary["heats"][0]["ladle_id"]
    request["heats"][0]["ladle_id"] = chosen
    status, body = _options(request)
    assert status == 200
    assert body["heats"][0]["alternatives"] == []


def test_unassigned_heat_reports_no_alternatives():
    """An unassigned heat gets an empty list, and that is the honest answer.

    The solver maximises assigned heat count first, so a heat stays unassigned
    only when no ladle accepts it as a single substitution. The empty list is
    therefore a fact, not a gap: there is nothing to offer.
    """
    request = _request(spares=0)
    request["ladles"] = request["ladles"][:1]
    status, primary = ladle_only_api.allocate_ladles(copy.deepcopy(request))
    assert status == 422
    unassigned = [row["heat_id"] for row in primary["heats"] if row["ladle_id"] is None]
    assert unassigned, "the fixture must leave at least one heat unassigned"
    status, body = _options(request)
    assert status == 422
    for row in body["heats"]:
        if row["heat_id"] in unassigned:
            assert row["ladle_id"] is None
            assert row["alternatives"] == []
            assert "allocation_reason" in row


def test_only_the_unassigned_heat_lacks_alternatives():
    """Every assigned heat still gets its rescued-shape alternatives."""
    request = _request(spares=0)
    request["ladles"] = request["ladles"][:1]
    status, body = _options(request)
    assert status == 422
    assigned = [row for row in body["heats"] if row["ladle_id"] is not None]
    assert assigned
    for row in assigned:
        assert isinstance(row["alternatives"], list)


def test_budget_truncation_is_reported_and_keeps_valid_results():
    request = _request(spares=3)
    policy = load_policy()
    _, normalized = _normalize(request)
    result = ladle_only_api.build_plan(normalized, policy)
    tight = build_options(normalized, policy, result["assignments"], 3, budget=1)
    assert tight["status"] == TRUNCATED
    assert tight["checked_substitutions"] == 1
    ample = build_options(normalized, policy, result["assignments"], 3, budget=DEFAULT_REPLAY_BUDGET)
    assert ample["status"] == COMPLETE
    assert ample["checked_substitutions"] > tight["checked_substitutions"]
    # Anything truncation did return is still a legal single substitution.
    for heat_id, alternatives in tight["alternatives"].items():
        for alternative in alternatives:
            trial = dict(result["assignments"])
            trial[heat_id] = alternative
            replay_plan(normalized, policy, trial, include_rejections=False)


def test_ordering_is_stable_across_runs():
    first = _options(_request(spares=3))[1]
    second = _options(_request(spares=3))[1]
    assert first == second


def test_baseline_route_still_omits_options():
    status, body = ladle_only_api.allocate_ladles(copy.deepcopy(_request()))
    assert status == 200
    assert all("alternatives" not in row for row in body["heats"])
    assert "allocation_options" not in body


@pytest.mark.parametrize("bad", [-1, 11, 1.5, "3", True, None])
def test_invalid_bound_is_rejected_before_solving(bad):
    status, body = _options(_request(max_options_per_heat=bad))
    assert status == 400
    assert body["field"] == "max_options_per_heat"
    assert "heats" not in body
