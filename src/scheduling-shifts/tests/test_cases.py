"""Every scheduling.shifts case through the server, in process, over HTTP and over MCP.

Input cases are validated, and solved; evaluation cases are evaluated, and their inputs solved with the case's
selection. Every plan the server returns is measured again with the reference evaluator, outside the server.
"""

from __future__ import annotations

from typing import Any

import pytest
from conftest import CASES, MCP_COMMAND, check_solve, issues_differ, measurements_differ, message
from ocp_sdk import Client, InProcessTransport
from ocp_sdk.http_binding import HttpTransport, running
from ocp_sdk.mcp_binding import McpTransport


@pytest.fixture(scope="module", params=["in-process", "http", "mcp"])
def client(request, server):
    if request.param == "in-process":
        yield Client(InProcessTransport(server))
    elif request.param == "http":
        with running(server) as base:
            yield Client(HttpTransport(base))
    else:
        with McpTransport(MCP_COMMAND) as transport:
            yield Client(transport)


def _id(case: dict[str, Any]) -> str:
    return case["name"]


@pytest.mark.parametrize("case", [c for c in CASES if c["layer"] == "problem_definition_input"], ids=_id)
def test_input_case(client: Client, case: dict[str, Any]) -> None:
    expected = case["expected"]
    result = client.validate(message("ValidateRequest", case))
    assert result["valid"] is expected["valid"]
    assert issues_differ(expected["issues"], result["issues"]) is None
    solved = client.solve(message("SolveRequest", case))
    if expected["valid"]:
        check_solve(solved, case["request"]["input"])
    else:  # nothing solved, and the same issues validate reports
        assert solved["termination"] == "invalid_request" and solved["solution"] is None
        assert issues_differ(expected["issues"], solved["issues"]) is None


@pytest.mark.parametrize("case", [c for c in CASES if c["layer"] == "problem_definition_evaluation"], ids=_id)
def test_evaluation_case(client: Client, case: dict[str, Any]) -> None:
    expected = case["expected"]
    result = client.evaluate(message("EvaluateRequest", case))
    assert result["valid"] is expected["valid"]
    assert issues_differ(expected["issues"], result["issues"]) is None
    if expected["valid"]:
        assert measurements_differ(expected, result, case["request"]) is None
    solved = client.solve(message("SolveRequest", case))
    check_solve(solved, case["request"]["input"])
    # These inputs are small: CP-SAT settles every one, so the server answers optimal or infeasible.
    assert solved["status"] in ("optimal", "infeasible"), solved["status"]
