"""The examples solved over HTTP and MCP with every objective and constraint; the offer; and the time limit and
cancellation, where HiGHS cannot prove anything and the server must not claim it did."""

from __future__ import annotations

import random
import time
from typing import Any

import pytest
from conftest import DEFINITION, check_solve, example
from ocp_sdk import PROTOCOL_VERSION, Client, InProcessTransport
from ocp_sdk.http_binding import HttpTransport, running

COST = {"id": "minimize_total_cost", "weight": 1}
SELECTIONS = {
    "suggested": None,
    "every constraint hard": (
        [COST],
        [
            {"id": "fill_rate", "hardness": "hard", "parameters": {"minimum": 0.95}},
            {"id": "days_of_stock", "hardness": "hard", "parameters": {"minimum_days": 0.5}},
            {"id": "storage_capacity", "hardness": "hard"},
            {"id": "waste_limit", "hardness": "hard", "parameters": {"maximum": 5}},
        ],
    ),
    "every constraint soft, both objectives": (
        [
            {"id": "minimize_total_cost", "weight": 1, "parameters": {"scale": 100}},
            {"id": "minimize_lost_sales", "weight": 1, "parameters": {"scale": 10}},
        ],
        [
            {"id": "fill_rate", "hardness": "soft", "weight": 1, "parameters": {"minimum": 0.98}},
            {"id": "days_of_stock", "hardness": "soft", "weight": 0.5, "parameters": {"minimum_days": 1.5}},
            {"id": "storage_capacity", "hardness": "soft", "weight": 10},
            {"id": "waste_limit", "hardness": "soft", "weight": 1},
        ],
    ),
    "two fill rates": (
        [COST],
        [
            {
                "id": "fill_rate",
                "instanceId": "staples",
                "hardness": "hard",
                "parameters": {"minimum": 0.99, "products": ["rice-5kg", "milk-1l"]},
            },
            {
                "id": "fill_rate",
                "instanceId": "the rest",
                "hardness": "soft",
                "weight": 1,
                "parameters": {"minimum": 0.9},
            },
        ],
    ),
}


def solve_request(capability: dict[str, Any], problem: dict[str, Any], selection: Any, limit_ms: int) -> dict:
    request = Client.solve_request(capability, input=problem)
    if selection is not None:
        request["objectives"], request["constraints"] = selection
    request["budget"] = {"timeLimitMs": limit_ms}
    return request


@pytest.mark.parametrize("selection", SELECTIONS)
def test_corner_shop(client: Client, selection: str) -> None:
    problem = example("corner-shop")
    result = client.solve(solve_request(client.get_capability(), problem, SELECTIONS[selection], 30000))
    check_solve(result, {"input": problem})
    assert result["status"] == "optimal"
    assert result["provenance"]["solver"]["name"] == "HiGHS"


def test_spare_parts(client: Client) -> None:
    problem = example("spare-parts")
    selection = ([COST], [{"id": "days_of_stock", "hardness": "soft", "weight": 20, "parameters": {"minimum_days": 3}}])
    result = client.solve(solve_request(client.get_capability(), problem, selection, 30000))
    check_solve(result, {"input": problem})
    assert result["status"] == "optimal"


def test_the_offer(client: Client) -> None:
    capability = client.get_capability()
    assert {o["id"] for o in capability["objectives"]} == set(DEFINITION.objectives)
    assert {c["id"] for c in capability["constraints"]} == set(DEFINITION.constraints)
    parameters = capability["solveParametersSchema"]["properties"]
    # fixed HiGHS settings, declared; the random seed is the client's to set
    assert all("const" in p for name, p in parameters.items() if name != "random_seed")


def large_problem(products: int, days: int) -> dict[str, Any]:
    rng = random.Random(7)
    return {
        "currency": "EUR",
        "horizon_days": days,
        "products": [
            {
                "id": f"sku-{i}",
                "demand": [rng.randint(0, 20) for _ in range(days)],
                "initial_stock": rng.randint(0, 30),
                "lead_time_days": rng.randint(0, 4),
                "order_cost": rng.randint(5, 50),
                "holding_cost": 0.1,
                "unit_price": 2,
                "shelf_life_days": rng.randint(3, 8),
                "lost_sale_cost": 3,
            }
            for i in range(products)
        ],
    }


LARGE_SELECTION = (
    [COST],
    [
        {"id": "fill_rate", "hardness": "soft", "weight": 1},
        {"id": "days_of_stock", "hardness": "soft", "weight": 1, "parameters": {"minimum_days": 2.5}},
    ],
)


def test_a_time_limit_is_kept_and_nothing_unproven_is_claimed(server) -> None:
    client = Client(InProcessTransport(server))
    problem = large_problem(20, 60)
    started = time.monotonic()
    result = client.solve(solve_request(client.get_capability(), problem, LARGE_SELECTION, 2000))
    assert time.monotonic() - started < 10  # the search stopped near 2 s; the rest is evaluation
    assert result["termination"] == "time_limit"
    assert result["status"] in ("feasible", "unknown") and result["proof"] is None
    check_solve(result, {"input": problem})


def test_a_cancelled_job_stops_the_search(server) -> None:
    with running(server) as base:
        client = Client(HttpTransport(base))
        request = solve_request(client.get_capability(), large_problem(20, 60), LARGE_SELECTION, 120000)
        job = client.start_solve_job(request | {"solveId": "cancel-me", "protocolVersion": PROTOCOL_VERSION})
        time.sleep(1)
        client.cancel_solve_job(job["jobId"])
        deadline = time.monotonic() + 20
        while (job := client.get_solve_job(job["jobId"]))["state"] != "done":
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assert job["outcome"]["termination"] == "cancelled"
        assert job["outcome"]["status"] in ("feasible", "unknown")
