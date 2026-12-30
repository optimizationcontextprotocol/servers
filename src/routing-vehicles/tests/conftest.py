"""Shared helpers: the server, the definition's cases and the examples. Comparison as the specification compares is
`ocp_sdk.testing`'s."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from ocp_sdk import Client, DefinitionPackage, testing
from ocp_sdk.http_binding import HttpTransport, running
from ocp_sdk.mcp_binding import McpTransport
from ocp_sdk.testing import close, issues_differ, request_message  # noqa: F401 (used by the tests)

from ocp_server_routing_vehicles.server import PACKAGE, make_server

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = DefinitionPackage(PACKAGE)
CASES = DEFINITION.cases()
MCP_COMMAND = [sys.executable, "-m", "ocp_server_routing_vehicles.server", "--mcp"]
# Short searches keep the suite quick; guided local search runs until the limit.
TIME_LIMIT_MS = 300


def example(name: str) -> dict[str, Any]:
    return json.loads((ROOT / "examples" / f"{name}.json").read_text())


@pytest.fixture(scope="session")
def server():
    return make_server()


@pytest.fixture(scope="module", params=["http", "mcp"])
def client(request, server):
    if request.param == "http":
        with running(server) as base:
            yield Client(HttpTransport(base))
    else:
        with McpTransport(MCP_COMMAND) as transport:
            yield Client(transport)


def message(kind: str, name: str, request: dict[str, Any], **solve: Any) -> dict[str, Any]:
    """A Core request built from an evaluator request ({input, objectives, constraints, solution?})."""
    return request_message(DEFINITION, kind, request, name, TIME_LIMIT_MS, solve.get("parameters"))


def measurements_differ(expected: dict[str, Any], actual: dict[str, Any], request: dict[str, Any]) -> str | None:
    return testing.measurements_differ(DEFINITION, expected, actual, request)


def keeps_hard(applied: dict[str, Any], evaluations: list[dict[str, Any]]) -> bool:
    return testing.keeps_hard(DEFINITION, applied, evaluations)


def check_solve(result: dict[str, Any], request: dict[str, Any]) -> dict[str, Any] | None:
    """A solve of a valid input, judged with the reference evaluator run here, apart from the server
    (`ocp_sdk.testing.check_solve`), and never a claim of `optimal` or `infeasible` (OR-Tools routing proves
    neither). Returns the evaluator's own measurement of the plan."""
    assert result["kind"] == "SolveResult", result
    assert result["status"] in ("feasible", "unknown") and result["proof"] is None
    assert result["objectiveBound"] is None
    return testing.check_solve(DEFINITION, result, request["input"])
