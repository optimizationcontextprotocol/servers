"""Ranked selections, searched by weights: one integer cost in which a step of a rank outweighs every later rank."""

from __future__ import annotations

import copy
import math

import pytest
from conftest import CASES, check_solve, example, message
from ocp_sdk import Client, InProcessTransport, SolveTask

from ocp_server_routing_vehicles.server import COST_CEILING, Model

WEIGHTED = {
    "objectives": [
        {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 10000}},
        {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 3600}},
        {"id": "minimize_vehicles_used", "weight": 1, "parameters": {"scale": 1}},
    ],
    "constraints": [
        {"id": "weight_capacity", "hardness": "hard"},
        {"id": "time_windows", "hardness": "soft", "weight": 0.01, "parameters": {}},
        {"id": "shifts", "hardness": "soft", "weight": 0.01, "parameters": {}},
        {"id": "all_visits_assigned", "hardness": "soft", "weight": 1, "parameters": {}},
    ],
}


def model(name: str, selection: dict) -> Model:
    task = SolveTask(
        input=example(name),
        objectives=selection["objectives"],
        constraints=selection["constraints"],
        solve_parameters={"localSearchMetaheuristic": "GREEDY_DESCENT"},
        time_limit_ms=1000,
        deadline=math.inf,
    )
    built = Model(task)
    assert built.build() is None
    return built


def ranked(ranks: dict[str, int]) -> dict:
    selection = copy.deepcopy(WEIGHTED)
    for item in (*selection["objectives"], *selection["constraints"]):
        if item["id"] in ranks:
            item["rank"] = ranks[item["id"]]
            if item in selection["objectives"]:
                item["resolution"] = 0
    return selection


def test_a_single_rank_is_the_weighted_sum():
    one = model(
        "city-deliveries",
        ranked(
            dict.fromkeys(
                [
                    "minimize_total_distance",
                    "minimize_total_duration",
                    "minimize_vehicles_used",
                    "time_windows",
                    "shifts",
                    "all_visits_assigned",
                ],
                1,
            )
        ),
    )
    weighted = model("city-deliveries", WEIGHTED)
    assert (one.cost, one.arc, one.drop, one.big) == (weighted.cost, weighted.arc, weighted.drop, weighted.big)
    assert len(one.priority) == 1 and one.priority[0][1] == 1


@pytest.mark.parametrize("name", ["city-deliveries", "too-many-visits"])
def test_one_step_of_a_rank_outweighs_every_later_rank(name):
    ranks = {
        "minimize_vehicles_used": 1,
        "all_visits_assigned": 2,
        "minimize_total_distance": 3,
        "time_windows": 3,
        "shifts": 3,
        "minimize_total_duration": 7,
    }
    built = model(name, ranked(ranks))
    assert [r for r, _, _ in built.priority] == [1, 2, 3, 7]
    for i, (_, step, _) in enumerate(built.priority):
        assert step > sum(later * bound for _, later, bound in built.priority[i + 1 :])
    assert (len(built.visits) + 1) * built.big < COST_CEILING
    assert built.cost["vehicle"] >= built.priority[0][1] > 1


def no_worse(found: list[float], given: list[float]) -> bool:
    for a, b in zip(found, given, strict=True):
        if a != b:
            return a < b
    return True


def test_a_ranked_search_is_never_claimed(server):
    case = next(c for c in CASES if c["name"] == "ranked")
    result = Client(InProcessTransport(server)).solve(message("SolveRequest", case["name"], case["request"]))
    check_solve(result, case["request"])
    assert result["status"] == "feasible" and result["proof"] is None and result["objectiveBound"] is None
    assert len(result["combinedObjective"]) == 3
    assert no_worse(result["combinedObjective"], case["expected"]["combinedObjective"])
