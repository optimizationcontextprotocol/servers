"""Every routing.vehicles case through the server over HTTP and over MCP.

Input cases are validated, then solved; evaluation cases are evaluated, then their inputs solved. Each plan is
re-measured with the definition's reference evaluator, run here apart from the server. Where the case's own plan
keeps every hard constraint, the server's plan must too, and cost no more.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import CASES, DEFINITION, check_solve, close, issues_differ, keeps_hard, measurements_differ, message
from ocp_sdk import Client


def _id(case: dict[str, Any]) -> str:
    return case["name"]


@pytest.mark.parametrize("case", [c for c in CASES if c["layer"] == "problem_definition_input"], ids=_id)
def test_input_case(client: Client, case: dict[str, Any]) -> None:
    expected = case["expected"]
    result = client.validate(message("ValidateRequest", case["name"], case["request"]))
    assert result["valid"] is expected["valid"]
    assert issues_differ(expected["issues"], result["issues"]) is None
    solved = client.solve(message("SolveRequest", case["name"], case["request"]))
    if expected["valid"]:
        check_solve(solved, case["request"])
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
    own = check_solve(client.solve(message("SolveRequest", case["name"], request)), request)
    if expected["valid"] and keeps_hard(request, expected["constraints"]):
        assert own is not None and keeps_hard(request, own["constraints"])
        better = own["combinedObjective"] <= expected["combinedObjective"]
        assert better or close(own["combinedObjective"], expected["combinedObjective"], DEFINITION.tolerance())
