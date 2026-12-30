"""Shared helpers: the server, the definition's cases and examples. Comparison as the specification compares is
`ocp_sdk.testing`'s."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from ocp_sdk import Client, DefinitionPackage, testing
from ocp_sdk.http_binding import HttpTransport, running
from ocp_sdk.mcp_binding import McpTransport
from ocp_sdk.testing import close, issues_differ, request_message  # noqa: F401 (used by the tests)

from ocp_server_inventory_replenishment.server import PACKAGE, make_server

ROOT = Path(__file__).resolve().parents[1]
DEFINITION = DefinitionPackage(PACKAGE)
CASES = DEFINITION.cases()
MCP_COMMAND = [sys.executable, "-m", "ocp_server_inventory_replenishment.server", "--mcp"]
TIME_LIMIT_MS = 10000


def reference_evaluator():
    """The definition's evaluator as a module, to measure many plans without a process each."""
    spec = importlib.util.spec_from_file_location("reference_evaluator", PACKAGE / "evaluator.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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


def message(kind: str, name: str, request: dict[str, Any]) -> dict[str, Any]:
    """A Core request built from an evaluator request ({input, objectives, constraints, solution?})."""
    return request_message(DEFINITION, kind, request, name, TIME_LIMIT_MS)


def measurements_differ(expected: dict[str, Any], actual: dict[str, Any], request: dict[str, Any]) -> str | None:
    return testing.measurements_differ(DEFINITION, expected, actual, request)


def check_solve(result: dict[str, Any], request: dict[str, Any]) -> dict[str, Any] | None:
    """A solve of a valid input, judged with the reference evaluator run here, apart from the server
    (`ocp_sdk.testing.check_solve`). Returns the re-measurement."""
    return testing.check_solve(DEFINITION, result, request["input"])
