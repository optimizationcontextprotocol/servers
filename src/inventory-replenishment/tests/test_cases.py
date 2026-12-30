"""Every inventory.replenishment case through the server over HTTP and MCP.

Input cases are validated, and solved; evaluation cases are evaluated, and their inputs solved with the case's
selection. Every plan is re-measured with the reference evaluator outside the server. The cases are small, so
HiGHS proves every solve: each ends `optimal` or `infeasible`.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import CASES, check_solve, issues_differ, measurements_differ, message
from ocp_sdk import Client


def admits_no_plan(case: dict[str, Any]) -> bool:
    """Whether the case states that its input and selection admit no plan (`expected.infeasible`, with its reason):
    the server must then answer `infeasible`. The cases are small, so HiGHS proves every other solve optimal."""
    return case["expected"].get("infeasible") is not None


def _id(case: dict[str, Any]) -> str:
    return case["name"]


@pytest.mark.parametrize("case", [c for c in CASES if c["layer"] == "problem_definition_input"], ids=_id)
def test_input_case(client: Client, case: dict[str, Any]) -> None:
    expected, request = case["expected"], case["request"]
    result = client.validate(message("ValidateRequest", case["name"], request))
    assert result["valid"] is expected["valid"]
    assert issues_differ(expected["issues"], result["issues"]) is None
    solved = client.solve(message("SolveRequest", case["name"], request))
    if expected["valid"]:
        check_solve(solved, request)
        assert solved["status"] == ("infeasible" if admits_no_plan(case) else "optimal")
    else:  # nothing solved, and the same issues validate reports
        assert solved["termination"] == "invalid_request" and solved["solution"] is None
        assert issues_differ(expected["issues"], solved["issues"]) is None


@pytest.mark.parametrize("case", [c for c in CASES if c["layer"] == "problem_definition_evaluation"], ids=_id)
def test_evaluation_case(client: Client, case: dict[str, Any]) -> None:
    expected, request = case["expected"], case["request"]
    result = client.evaluate(message("EvaluateRequest", case["name"], request))
    assert result["valid"] is expected["valid"]
    assert issues_differ(expected["issues"], result["issues"]) is None
    if expected["valid"]:
        assert measurements_differ(expected, result, request) is None
    solved = client.solve(message("SolveRequest", case["name"], request))
    check_solve(solved, request)
    assert solved["status"] == ("infeasible" if admits_no_plan(case) else "optimal")
    if expected["valid"] and solved["status"] == "optimal":  # no worse than the case's own plan
        assert _no_worse(solved["combinedObjective"], expected["combinedObjective"]) or not _keeps_hard(expected)


def _no_worse(found: float | list[float], given: float | list[float]) -> bool:
    """A combined objective at most another, within 1e-6; a ranked one compared item by item, the first rank first."""
    if not isinstance(found, list):
        return found <= given + 1e-6
    for a, b in zip(found, given, strict=True):
        if a < b - 1e-6:
            return True
        if a > b + 1e-6:
            return False
    return True


def _keeps_hard(expected: dict[str, Any]) -> bool:
    return all(c["violation"] <= 1e-9 for c in expected["constraints"] if c["penalty"] is None)
