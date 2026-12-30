"""Solves of the synthetic examples, each plan re-measured with the definition's reference evaluator."""

from __future__ import annotations

import time

import pytest
from conftest import DEFINITION, check_solve, example
from ocp_sdk import Client, InProcessTransport

SUGGESTED = None  # the capability's suggested selection
SOFT_WINDOWS = {
    "objectives": [
        {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 10000}},
        {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 3600}},
        {"id": "minimize_vehicles_used", "weight": 1},
    ],
    "constraints": [
        {"id": "weight_capacity", "hardness": "hard"},
        {"id": "volume_capacity", "hardness": "hard"},
        {"id": "time_windows", "hardness": "soft", "weight": 0.01},
        {"id": "shifts", "hardness": "soft", "weight": 0.01},
        {"id": "all_visits_assigned", "hardness": "hard"},
    ],
}
SOFT_ASSIGNMENT = {
    "objectives": [{"id": "minimize_total_distance", "weight": 1}],
    "constraints": [
        {"id": "weight_capacity", "hardness": "hard"},
        {"id": "shifts", "hardness": "hard"},
        {"id": "all_visits_assigned", "hardness": "soft", "weight": 1},
    ],
}
SOFT_CAPACITY = {
    "objectives": [{"id": "minimize_total_distance", "weight": 1}],
    "constraints": [
        {"id": "weight_capacity", "hardness": "soft", "weight": 100},
        {"id": "all_visits_assigned", "hardness": "hard"},
    ],
}


@pytest.fixture(scope="module")
def client(server):
    return Client(InProcessTransport(server))


def solve(client, name, selection, time_limit_ms=1000, metaheuristic="GUIDED_LOCAL_SEARCH"):
    capability = client.get_capability()
    request = Client.solve_request(
        capability, example(name), selection, time_limit_ms, {"localSearchMetaheuristic": metaheuristic}
    )
    started = time.monotonic()
    result = client.solve(request)
    applied = result["appliedSelection"]
    own = check_solve(result, {"input": request["input"], **applied})
    return result, own, time.monotonic() - started


@pytest.mark.parametrize("metaheuristic", ["GUIDED_LOCAL_SEARCH", "GREEDY_DESCENT"])
def test_every_delivery_fits(client, metaheuristic):
    result, own, _ = solve(client, "city-deliveries", SUGGESTED, metaheuristic=metaheuristic)
    assert result["status"] == "feasible"
    assert result["termination"] == ("time_limit" if metaheuristic == "GUIDED_LOCAL_SEARCH" else "completed")
    metrics = {m["id"]: m["value"] for m in own["metrics"]}
    assert metrics["unassigned_visits"] == 0
    routes = {r["vehicle"]: [s["visit"] for s in r["stops"]] for r in result["solution"]["routes"]}
    assert "stop-07" in routes["van-b"]  # preassigned
    assert {"stop-04", "stop-09"} <= set(routes.get("van-c", []))  # refrigerated


def test_soft_windows_and_several_objectives(client):
    result, own, _ = solve(client, "city-deliveries", SOFT_WINDOWS)
    assert result["status"] == "feasible"  # the hard instances hold; the soft ones are priced
    assert own["combinedObjective"] == result["combinedObjective"]


def test_volume_with_decimals_is_kept_exactly(client):
    # Volumes such as 0.2 m3 are scaled by 10 in the model, so a hard volume capacity is never broken by rounding.
    selection = {
        "objectives": [{"id": "minimize_vehicles_used", "weight": 1}],
        "constraints": [
            {"id": "volume_capacity", "hardness": "hard"},
            {"id": "all_visits_assigned", "hardness": "hard"},
        ],
    }
    result, _, _ = solve(client, "city-deliveries", selection)
    assert result["status"] == "feasible"


def test_soft_assignment_weighs_penalties_against_distance(client):
    soft, own, _ = solve(client, "too-many-visits", SOFT_ASSIGNMENT)
    assert soft["status"] == "feasible"
    # Never worse than serving nothing, which costs every visit's penalty.
    nothing = sum(v["unassignedPenalty"] for v in example("too-many-visits")["visits"])
    assert own["combinedObjective"] < nothing


def test_soft_capacity_is_priced(client):
    result, own, _ = solve(client, "too-many-visits", SOFT_CAPACITY)
    excess = next(c for c in own["constraints"] if c["instanceId"] == "weight_capacity")
    assert result["status"] == "feasible" and excess["penalty"] == excess["violation"]


def test_a_hard_assignment_that_cannot_hold_returns_the_best_plan_found(client):
    hard = {
        "objectives": [{"id": "minimize_total_distance", "weight": 1}],
        "constraints": [
            {"id": "weight_capacity", "hardness": "hard"},
            {"id": "all_visits_assigned", "hardness": "hard"},
        ],
    }
    result, own, _ = solve(client, "too-many-visits", hard)
    assert result["status"] == "unknown" and result["solution"] is not None
    assigned = next(c for c in own["constraints"] if c["instanceId"] == "all_visits_assigned")
    total = sum(v["demand"]["weight"] for v in example("too-many-visits")["visits"])
    assert assigned["violation"] > 0 and total > 800


def test_the_time_limit_is_kept(client):
    _, _, elapsed = solve(client, "city-deliveries", SUGGESTED, time_limit_ms=300)
    # The limit covers the search only; validation and two evaluator runs add a little.
    assert elapsed < 0.3 + 1.0


def test_definition_package_is_the_served_one(client):
    served = client.get_capability()["problemDefinition"]
    assert served["digest"]["sha256"] == DEFINITION.digest
