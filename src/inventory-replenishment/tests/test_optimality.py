"""The solver's honesty: `optimal` and `infeasible` are true for the definition's own objective.

Small random inputs and selections, every objective and constraint, hard and soft, are solved by the server and
also by brute force: every plan (including larger orders than the server considers, and orders arriving after
the horizon) is measured with the reference evaluator. The server must report `infeasible` exactly when no plan
keeps every hard constraint, and otherwise `optimal` with the brute-force optimum.
"""

from __future__ import annotations

import itertools
import math
import random
from fractions import Fraction
from typing import Any

import pytest
from conftest import DEFINITION, check_solve, close, reference_evaluator
from ocp_sdk import PROTOCOL_VERSION, Client, InProcessTransport

from ocp_server_inventory_replenishment.server import FEW_BUCKETS, bucket, width

EVALUATOR = reference_evaluator()
MOST_PLANS = 4000


def random_request(rng: random.Random) -> dict[str, Any]:
    days = rng.choice([2, 3, 4])
    products = []
    for i in range(rng.choice([1, 1, 2])):
        product = {
            "id": f"p{i}",
            "demand": [rng.choice([0, 1, 2, 3, 1.5]) for _ in range(days)],
            "initial_stock": rng.randint(0, 4),
            "lead_time_days": rng.randint(0, 2),
            "order_cost": rng.choice([0, 1, 4]),
            "holding_cost": rng.choice([0, 0.25, 1]),
            "unit_price": rng.choice([0, 1, 3]),
            "unit_volume": rng.choice([0, 0.5, 1]),
            "lost_sale_cost": rng.choice([0, 2, 5]),
        }
        if rng.random() < 0.6:
            product["shelf_life_days"] = rng.randint(1, days + 1)
        if rng.random() < 0.4:
            product["order_days"] = sorted(rng.sample(range(days), rng.randint(0, days)))
        products.append(product)
    problem = {"currency": "EUR", "horizon_days": days, "storage_capacity": rng.choice([3, 5, 8]), "products": products}
    objectives = [
        {"id": o, "weight": rng.choice([1, 2]), "parameters": {"scale": rng.choice([1, 4])}}
        for o in ("minimize_total_cost", "minimize_lost_sales")
        if rng.random() < 0.7
    ]
    choices = {
        "fill_rate": lambda: {"minimum": rng.choice([0.5, 0.8, 1])},
        "days_of_stock": lambda: {"minimum_days": rng.choice([0.5, 1, 1.5, 2.5])},
        "storage_capacity": lambda: {},
        "waste_limit": lambda: {"maximum": rng.choice([0, 1])},
    }
    constraints = []
    for cid, parameters in choices.items():
        if rng.random() < 0.5:
            hard = rng.random() < 0.5
            constraints.append(
                {
                    "id": cid,
                    "instanceId": cid,
                    "hardness": "hard" if hard else "soft",
                    "weight": None if hard else rng.choice([1, 3]),
                    "parameters": parameters(),
                }
            )
    return {"input": problem, "objectives": objectives, "constraints": constraints}


def plans(problem: dict[str, Any]):
    """Every plan with orders up to one more unit than the demand left in the horizon, on any allowed day."""
    days, choices = problem["horizon_days"], []
    for product in problem["products"]:
        allowed = set(product.get("order_days", range(days)))
        for t in range(days):
            most = math.ceil(sum(product["demand"][min(t + product["lead_time_days"], days) :])) + 1
            choices.append(range(most + 1) if t in allowed else range(1))
    for flat in itertools.product(*choices):
        yield {
            "orders": [
                {"product_id": p["id"], "quantities": list(flat[i * days : (i + 1) * days])}
                for i, p in enumerate(problem["products"])
            ]
        }


def kept(request: dict[str, Any]) -> list[float | list[float]]:
    """The combined objective of every plan that keeps every hard instance."""
    hard = {c["instanceId"] for c in request["constraints"] if c["hardness"] == "hard"}
    found = []
    for plan in plans(request["input"]):
        answer = EVALUATOR.evaluate({**request, "solution": plan})
        if all(c["violation"] <= 1e-9 for c in answer["constraints"] if c["instanceId"] in hard):
            found.append(answer["combinedObjective"])
    return found


def brute_force(request: dict[str, Any]) -> float | list[float] | None:
    """The least combined objective over plans that keep every hard instance, a list compared item by item for a
    ranked selection, or None when none does."""
    return min(kept(request), default=None)


def requests(count: int) -> list[dict[str, Any]]:
    rng, found = random.Random(20261210), []
    while len(found) < count:
        request = random_request(rng)
        if EVALUATOR.evaluate(request)["issues"]:  # e.g. storage capacity with no unit volume is fine; others skip
            continue
        if sum(1 for _ in itertools.islice(plans(request["input"]), MOST_PLANS + 1)) > MOST_PLANS:
            continue
        found.append(request)
    return found


@pytest.fixture(scope="module")
def in_process(server):
    return Client(InProcessTransport(server))


def ranked(request: dict[str, Any], rng: random.Random) -> dict[str, Any] | None:
    """The request's selection ranked: each objective at rank 1, 2 or 4 with a resolution of 0, 0.5 or 2, and each
    soft instance at one of those ranks; None when nothing in it can carry a rank."""
    ranks = [1, 2, 4]
    soft = [c for c in request["constraints"] if c["hardness"] == "soft"]
    if not request["objectives"] and not soft:
        return None
    for objective in request["objectives"]:
        objective |= {"rank": rng.choice(ranks), "resolution": rng.choice([0, 0.5, 2])}
    for instance in soft:
        instance["rank"] = rng.choice(ranks)
    return request


def ranked_requests(count: int) -> list[dict[str, Any]]:
    rng = random.Random(20261221)
    return [r for r in (ranked(request, rng) for request in requests(count)) if r is not None]


def solve_message(request_: dict[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "kind": "SolveRequest",
        "solveId": "brute-force",
        "problemDefinition": DEFINITION.reference,
        "input": request_["input"],
        "objectives": request_["objectives"],
        "constraints": [{k: v for k, v in c.items() if v is not None} for c in request_["constraints"]],
        "solveParameters": {},
        "budget": {"timeLimitMs": 10000},
    }


def ids(request_: dict[str, Any]) -> str:
    return f"{len(request_['input']['products'])}x{request_['input']['horizon_days']}"


@pytest.mark.parametrize("request_", requests(80), ids=ids)
def test_status_matches_brute_force(in_process: Client, request_: dict[str, Any]) -> None:
    result = in_process.solve(solve_message(request_))
    check_solve(result, request_)
    best = brute_force(request_)
    if best is None:
        assert result["status"] == "infeasible"
    else:
        assert result["status"] == "optimal", result
        assert close(result["combinedObjective"], best, DEFINITION.tolerance()), (result["combinedObjective"], best)


@pytest.mark.parametrize("request_", ranked_requests(40), ids=ids)
def test_a_ranked_status_matches_brute_force(in_process: Client, request_: dict[str, Any]) -> None:
    """Ranked selections, solved in stages: `optimal` at the least combined objective list, every rank bounded; or,
    where HiGHS counted a value on a bucket's edge in the bucket below, `feasible`, saying so, with a bound list that
    still bounds each rank it has (solve.mdx, "A solver's tolerance at an edge")."""
    result = in_process.solve(solve_message(request_))
    check_solve(result, request_)
    found = kept(request_)
    tolerance = DEFINITION.tolerance(form="lexicographic")
    if not found:
        assert result["status"] == "infeasible"
        return
    best, bound, mine = min(found), result["objectiveBound"], result["combinedObjective"]
    if result["status"] == "feasible":
        assert any(line.startswith("HiGHS counted") for line in result["provenance"]["limitations"]), result
    else:
        assert result["status"] == "optimal", result
        assert close(mine, best, tolerance), (mine, best)
        assert close(bound, best, tolerance)
    # Item i of the bound bounds rank i among the plans equal to the result's list on every earlier item.
    for i, item in enumerate(bound or []):
        same = [other for other in found if close(other[:i], mine[:i], tolerance)]
        assert min(other[i] for other in same) >= item - tolerance["absolute"], (i, bound, mine)


def test_the_program_counts_a_value_a_bucket_lower_than_the_rule_never_higher() -> None:
    """The program's bucket k holds the values from k * w to (k + 1) * w, both ends in, and minimizing takes the least
    such k. In exact arithmetic that is never above the rule's bucket, as the reference Evaluator counts it, and below
    it only at a bucket's lower end (w rounded up, a few units in the last place wide), which HiGHS's tolerances widen:
    so its bound stays a bound by the rule. From FEW_BUCKETS buckets the rule counts to the nearest edge, and the
    program can count higher."""
    from ocp_sdk.spec import assembler  # the rule, as every assembled Evaluator runs it

    def least(value: float, step: float) -> int:
        return max(0, math.ceil(Fraction(value) / Fraction(width(step))) - 1)

    higher = 0
    for step in (0.5, 2, 0.1, 1e-3, 7.3, 1e-9):
        for k in (0, 1, 2, 3, 10, 12345, 10**6, 3 * 10**8, 6 * 10**8, 2 * 10**9):
            edge = k * step
            for value in (edge, edge * (1 - 1e-9), edge * (1 - 2e-9), edge * (1 + 1e-9), edge + step / 2, edge + 1e-12):
                for v in (value, math.nextafter(value, 0), math.nextafter(value, math.inf)):
                    if v < 0:
                        continue
                    rule = assembler.bucket(v, step)
                    assert bucket(v, step) == rule, (v, step)
                    if v < FEW_BUCKETS * step:
                        assert least(v, step) <= rule, (v, step)
                        if Fraction(v) > rule * Fraction(width(step)):  # above the program's lower end
                            assert least(v, step) == rule, (v, step)
                    else:
                        higher += least(v, step) > rule
    assert higher  # why a bound at FEW_BUCKETS buckets or more is not kept


@pytest.mark.parametrize("lost_sales_first", [False, True], ids=["fine-rank-1", "fine-rank-2"])
def test_a_very_fine_rank_ends_the_bound_list_and_is_never_optimal(in_process: Client, lost_sales_first: bool) -> None:
    """From FEW_BUCKETS buckets of a resolution the rule counts to the nearest edge, which the program can count a
    bucket higher (solve.mdx, "Very fine buckets"): the bound list stops before that rank, the result is never
    `optimal`, and a limitation names the rank. Total cost at 5e-9, ranked alone or after lost sales."""
    seen = 0
    scale = {"parameters": {"scale": 1}}
    cost = {"id": "minimize_total_cost", "weight": 1, "rank": 2 if lost_sales_first else 1, "resolution": 5e-9}
    lost = {"id": "minimize_lost_sales", "weight": 1, "rank": 1, "resolution": 0}
    objectives = [lost | scale, cost | scale] if lost_sales_first else [cost | scale]
    for request_ in requests(20):
        hard = [c for c in request_["constraints"] if c["hardness"] == "hard"]
        result = in_process.solve(solve_message({**request_, "objectives": objectives, "constraints": hard}))
        if result["status"] == "infeasible" or result["combinedObjective"][-1] < 3:  # 6e8 buckets and more
            continue
        assert result["status"] == "feasible" and result["proof"] is None, result
        assert len(result["objectiveBound"] or []) == (1 if lost_sales_first else 0), result["objectiveBound"]
        assert any(line.startswith(f"Rank {cost['rank']} reaches") for line in result["provenance"]["limitations"])
        seen += 1
    assert seen
