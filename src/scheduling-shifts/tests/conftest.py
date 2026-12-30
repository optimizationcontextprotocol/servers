"""Shared helpers: the server and its definition's cases. Comparison as the specification compares is
`ocp_sdk.testing`'s."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
from ocp_sdk import DefinitionPackage, testing
from ocp_sdk.testing import close, issues_differ, request_message  # noqa: F401 (used by the tests)

from ocp_server_scheduling_shifts import server as shifts

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
PACKAGE = DefinitionPackage(shifts.PACKAGE)
CASES = PACKAGE.cases()
REFERENCE = PACKAGE.reference
MCP_COMMAND = [sys.executable, "-m", "ocp_server_scheduling_shifts.server", "--mcp"]


def _load_evaluator():
    spec = importlib.util.spec_from_file_location("shifts_evaluator", shifts.PACKAGE / "evaluator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


EVALUATOR = _load_evaluator()
"""The reference evaluator imported in this process, for brute force over many plans."""


@pytest.fixture(scope="session")
def server():
    return shifts.make_server()


def message(kind: str, case: dict[str, Any], solve_id: str | None = None, time_limit_ms: int = 5000) -> dict[str, Any]:
    """A Core request built from a case's evaluator request."""
    built = request_message(PACKAGE, kind, case["request"], case["name"], time_limit_ms)
    if solve_id is not None:
        built["solveId"] = solve_id
    return built


def measurements_differ(expected: dict[str, Any], actual: dict[str, Any], request: dict[str, Any]) -> str | None:
    return testing.measurements_differ(PACKAGE, expected, actual, request)


def check_solve(result: dict[str, Any], input_: dict[str, Any]) -> None:
    """A solve of a valid input, judged with the reference evaluator run here, apart from the server
    (`ocp_sdk.testing.check_solve`); CP-SAT proves optima exactly, so an optimality proof's bound reaches its
    objective."""
    testing.check_solve(PACKAGE, result, input_)
    if result["status"] == "optimal":
        assert close(result["proof"]["bound"], result["proof"]["objective"], PACKAGE.tolerance())
