"""The solver's honesty: `optimal` and `infeasible` only with a proof that holds for the definition's own
objective, checked here against every plan of small inputs measured by the reference evaluator."""

from __future__ import annotations

import copy
import datetime
import itertools
import time
from typing import Any

import pytest
from conftest import EVALUATOR, PACKAGE, REFERENCE, check_solve, close
from ocp_sdk import PROTOCOL_VERSION, Client, InProcessTransport

SMALL = {
    "horizon": {"start": "2027-05-03", "end": "2027-05-05"},
    "shiftTypes": [
        {"id": "day", "start": "08:00", "end": "20:00"},
        {"id": "night", "start": "20:00", "end": "08:00"},
        {"id": "short", "start": "06:30", "end": "10:45"},
    ],
    "employees": [{"id": "a", "hourlyCost": 21.5}, {"id": "b", "hourlyCost": 19.25}],
    "coverage": [
        {"shiftType": "day", "min": 1, "max": 1},
        {"shiftType": "night", "min": 1, "dates": ["2027-05-04", "2027-05-05"]},
    ],
    "requests": [
        {"employee": "a", "date": "2027-05-04", "shift": None, "weight": 1.5},
        {"employee": "b", "date": "2027-05-03", "shift": "night", "weight": 0.7},
    ],
    "history": [
        {"employee": "b", "date": "2027-05-02", "shift": "night"},
        {"employee": "b", "date": "2027-05-01", "shift": "day"},
        {"employee": "a", "date": "2027-05-02", "shift": "day"},
    ],
}
OBJECTIVES = [
    {"id": "minimize_labor_cost", "weight": 1, "parameters": {"scale": 100}},
    {"id": "minimize_workload_spread", "weight": 0.5, "parameters": {"scale": 4}},
]


def constraints(hardness: str) -> list[dict[str, Any]]:
    def instance(cid: str, weight: float, parameters: dict[str, Any], iid: str | None = None) -> dict[str, Any]:
        c = {"id": cid, "instanceId": iid or cid, "hardness": hardness, "parameters": parameters}
        return c | ({"weight": weight} if hardness == "soft" else {})

    return [
        instance("coverage", 3, {}),
        instance("min_rest", 0.01, {"minutes": 720}),
        instance("min_rest", 0.02, {"minutes": 900, "employees": ["b"]}, "min_rest_b"),
        instance("max_consecutive_working_days", 2, {"days": 2}),
        instance("max_shifts_per_week", 1.3, {"shifts": 2, "employees": ["a"]}),
        instance("honor_requests", 1, {}),
    ]


def request(input_: dict[str, Any], hardness: str, solve_id: str, time_limit_ms: int = 10000) -> dict[str, Any]:
    return {
        "protocolVersion": PROTOCOL_VERSION,
        "kind": "SolveRequest",
        "solveId": solve_id,
        "problemDefinition": dict(REFERENCE),
        "input": copy.deepcopy(input_),
        "objectives": copy.deepcopy(OBJECTIVES),
        "constraints": constraints(hardness),
        "solveParameters": {},
        "budget": {"timeLimitMs": time_limit_ms},
    }


def best_by_brute_force(input_: dict[str, Any], applied: dict[str, Any]) -> float | list[float] | None:
    """The least combined objective over every plan that keeps the rules and every hard instance, a list compared
    item by item for a ranked selection; None when no plan does."""
    start, end = (datetime.date.fromisoformat(input_["horizon"][k]) for k in ("start", "end"))
    dates = [(start + datetime.timedelta(days=n)).isoformat() for n in range((end - start).days + 1)]
    employees = [e["id"] for e in input_["employees"]]
    choices = [None] + [s["id"] for s in input_["shiftTypes"]]
    hard = {c["instanceId"] for c in applied["constraints"] if c["hardness"] == "hard"}
    best = None
    for picks in itertools.product(choices, repeat=len(dates) * len(employees)):
        plan = {
            "schedule": [
                {"employee": e, "days": [{"date": d, "shift": picks[i * len(dates) + j]} for j, d in enumerate(dates)]}
                for i, e in enumerate(employees)
            ]
        }
        answer = EVALUATOR.evaluate({"input": input_, **applied, "solution": plan})
        if not answer["valid"] or any(c["violation"] for c in answer["constraints"] if c["instanceId"] in hard):
            continue
        if best is None or answer["combinedObjective"] < best:
            best = answer["combinedObjective"]
    return best


@pytest.fixture(scope="module")
def client(server):
    return Client(InProcessTransport(server))


@pytest.mark.parametrize("hardness", ["soft", "hard"])
def test_optimal_is_the_best_plan(client, hardness):
    """Every plan of a 2-employee, 3-date input checked: the claimed optimum is the least combined objective."""
    result = client.solve(request(SMALL, hardness, f"brute-{hardness}"))
    check_solve(result, SMALL)
    best = best_by_brute_force(SMALL, result["appliedSelection"])
    if best is None:
        assert result["status"] == "infeasible"
    else:
        assert result["status"] == "optimal"
        assert close(result["combinedObjective"], best, PACKAGE.tolerance())


def ranked(req: dict[str, Any]) -> dict[str, Any]:
    """The request's selection ranked: labor cost first, rounded down to 50; then the workload spread and the soft
    coverage; the other soft instances last, at rank 5 (ranks need not be consecutive)."""
    req["objectives"][0] |= {"rank": 1, "resolution": 50}
    req["objectives"][1] |= {"rank": 2, "resolution": 0}
    for instance in req["constraints"]:
        if instance["hardness"] == "soft":
            instance["rank"] = 2 if instance["id"] == "coverage" else 5
    return req


@pytest.mark.parametrize("hardness", ["soft", "hard"])
def test_a_ranked_optimal_is_the_least_list(client, hardness):
    """Every plan checked: a ranked selection, solved in stages, is optimal at the least combined objective list,
    with a bound for every rank."""
    result = client.solve(ranked(request(SMALL, hardness, f"ranked-{hardness}")))
    check_solve(result, SMALL)
    best = best_by_brute_force(SMALL, result["appliedSelection"])
    if best is None:
        assert result["status"] == "infeasible"
    else:
        assert result["status"] == "optimal" and len(result["combinedObjective"]) == 3
        assert close(result["combinedObjective"], best, PACKAGE.tolerance(form="lexicographic"))
        assert close(result["objectiveBound"], best, PACKAGE.tolerance(form="lexicographic"))


def test_a_value_the_rule_counts_on_an_edge_stops_the_bound_list(client):
    """A labor cost 0.04 below an edge of 1e8 is on it by the rule (within 1e-9 of the edge), and in the bucket below
    for CP-SAT's exact floor: the result is feasible, says so, and its bound list stops at that rank (solve.mdx, "A
    solver's tolerance at an edge")."""
    input_ = {
        "horizon": {"start": "2027-05-03", "end": "2027-05-03"},
        "shiftTypes": [{"id": "day", "start": "08:00", "end": "20:00"}],
        "employees": [{"id": "a", "hourlyCost": 8333333.33}],  # 12 hours: 99999999.96
        "coverage": [{"shiftType": "day", "min": 1, "max": 1}],
    }
    req = request(input_, "hard", "on-an-edge")
    req["constraints"] = [c for c in req["constraints"] if c["id"] == "coverage"]
    req["objectives"][0] |= {"rank": 1, "resolution": 1e8}
    req["objectives"][1] |= {"rank": 2, "resolution": 0}
    result = client.solve(req)
    check_solve(result, input_)
    assert result["status"] == "feasible" and result["proof"] is None
    assert result["combinedObjective"][0] == 1e6  # one bucket of 1e8, over the scale of 100
    assert result["objectiveBound"] == [0.0]
    assert any(line.startswith("CP-SAT counted labor_cost") for line in result["provenance"]["limitations"])


def test_a_time_limited_ranked_search_bounds_the_ranks_it_reached(client):
    """A ranked search stopped by its time limit: never optimal, and its bound list no longer than its ranks."""
    req = large_request("ranked-time-limit", 1000)
    req["objectives"][0] |= {"rank": 1, "resolution": 100}
    req["objectives"][1] |= {"rank": 2, "resolution": 0}
    for instance in req["constraints"]:
        instance |= {"rank": 2} if instance["hardness"] == "soft" else {}
    result = client.solve(req)
    check_solve(result, req["input"])
    if result["termination"] == "time_limit":
        assert result["status"] in ("feasible", "unknown") and result["proof"] is None
    if result["objectiveBound"] is not None:
        assert isinstance(result["objectiveBound"], list) and 1 <= len(result["objectiveBound"]) <= 2


def test_fixed_entries_and_history_runs(client):
    """Fixed entries, and a run in history longer than the limit, priced soft."""
    input_ = copy.deepcopy(SMALL) | {"fixed": [{"employee": "a", "date": "2027-05-03", "shift": "day"}]}
    input_["history"] += [{"employee": "a", "date": f"2027-04-{d}", "shift": "short"} for d in (29, 30)]
    input_["history"] += [{"employee": "a", "date": "2027-05-01", "shift": "short"}]
    result = client.solve(request(input_, "soft", "fixed-history"))
    check_solve(result, input_)
    assert result["status"] == "optimal"
    assert close(
        result["combinedObjective"], best_by_brute_force(input_, result["appliedSelection"]), PACKAGE.tolerance()
    )


def test_infeasible_only_when_proven(client):
    input_ = copy.deepcopy(SMALL)
    input_["coverage"][0]["min"] = input_["coverage"][0]["max"] = 3  # three on day shift, two employees
    result = client.solve(request(input_, "hard", "infeasible"))
    check_solve(result, input_)
    assert result["status"] == "infeasible" and result["solution"] is None
    assert best_by_brute_force(input_, result["appliedSelection"]) is None


def test_a_rounded_objective_claims_nothing(client):
    """Coefficients whose common denominator is too large for an exact integer objective: the plan comes back
    feasible, with no optimality claim and no bound."""
    input_ = copy.deepcopy(SMALL)
    input_["employees"][0]["hourlyCost"] = 0.98765432101
    req = request(input_, "soft", "rounded")
    req["objectives"][0]["weight"] = 0.1234567890123
    req["objectives"][1]["parameters"]["scale"] = 0.3333333333
    result = client.solve(req)
    check_solve(result, input_)
    assert result["status"] == "feasible" and result["proof"] is None and result["objectiveBound"] is None


def large_input(employees: int = 60, days: int = 56) -> dict[str, Any]:
    return {
        "horizon": {"start": "2027-01-04", "end": f"2027-{1 + (days + 3) // 31:02d}-{(days + 3) % 31 or 31:02d}"},
        "shiftTypes": copy.deepcopy(SMALL["shiftTypes"]),
        "employees": [{"id": f"e{i}", "hourlyCost": 20 + i % 7 * 1.5} for i in range(employees)],
        "coverage": [
            {"shiftType": "day", "min": employees // 3},
            {"shiftType": "night", "min": employees // 4, "max": employees // 3},
        ],
    }


def large_request(solve_id: str, time_limit_ms: int) -> dict[str, Any]:
    req = request(large_input(), "soft", solve_id, time_limit_ms)
    req["constraints"] = [
        c
        for c in req["constraints"]
        if c["id"] != "honor_requests" and c.get("parameters", {}).get("employees") is None
    ]
    return req


def test_a_time_limited_search_is_not_called_optimal(client):
    req = large_request("time-limit", 2000)
    started = time.monotonic()
    result = client.solve(req)
    assert time.monotonic() - started < 10
    check_solve(result, req["input"])
    if result["termination"] == "time_limit":
        assert result["status"] in ("feasible", "unknown") and result["proof"] is None


def test_a_cancelled_job_stops(server):
    """A job given two minutes is cancelled after one second: it ends soon after, as cancelled, not optimal."""
    client = Client(InProcessTransport(server))
    req = large_request("cancel", 120000)
    job = client.start_solve_job(req)
    time.sleep(1)
    client.cancel_solve_job(job["jobId"])
    deadline = time.monotonic() + 30
    while (job := client.get_solve_job(job["jobId"]))["state"] != "done":
        assert time.monotonic() < deadline, job
        time.sleep(0.1)
    result = job["outcome"]
    check_solve(result, req["input"])
    if result["termination"] == "cancelled":
        assert result["status"] != "optimal"


def test_nothing_to_minimize(client):
    """No objective and no soft instance: every plan that keeps the hard constraints is optimal at 0."""
    req = request(SMALL, "hard", "nothing-to-minimize")
    req["objectives"] = []
    req["constraints"] = [c for c in req["constraints"] if c["id"] == "coverage"]
    result = client.solve(req)
    check_solve(result, SMALL)
    assert result["status"] == "optimal" and result["combinedObjective"] == 0
