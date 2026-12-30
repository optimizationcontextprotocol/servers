"""The capability over MCP: every tool, and the offer as a client reads it."""

from __future__ import annotations

import pytest
from conftest import MCP_COMMAND
from ocp_sdk import Client
from ocp_sdk.mcp_binding import McpTransport


@pytest.fixture(scope="module")
def transport():
    with McpTransport(MCP_COMMAND) as running:
        yield running


def test_the_tools(transport):
    assert {"ocp_get_capability", "ocp_solve", "ocp_start_solve_job"} <= set(transport.tool_names())


def test_the_offer(transport):
    capability = Client(transport).get_capability()
    assert {o["id"] for o in capability["objectives"]} == {"minimize_labor_cost", "minimize_workload_spread"}
    offered = {c["id"]: c for c in capability["constraints"]}
    assert set(offered) == {
        "coverage",
        "min_rest",
        "max_consecutive_working_days",
        "max_shifts_per_week",
        "honor_requests",
    }
    assert capability["solveParametersSchema"]["properties"]["numWorkers"]["const"] == 8


def test_ranks_with_0_3_0_only(transport):
    """0.3.0, built from a lock, takes ranked selections; 0.2.0, written whole, has the weighted sum only. Every proof
    is CP-SAT's own report, so no certificate kind is listed."""
    client = Client(transport)
    latest = client.get_capability()
    assert latest["problemDefinition"]["version"] == "0.3.0" and latest["problemDefinition"]["lock"] is not None
    assert latest["combinedObjectiveForms"] == ["weighted_sum", "lexicographic"]
    assert latest["certificateKinds"] == []
    assert [v["version"] for v in latest["problemDefinitions"]] == ["0.3.0", "0.2.0"]
    earlier = client.get_capability({"id": "scheduling.shifts", "version": "0.2.0"})
    assert earlier["problemDefinition"]["lock"] is None
    assert earlier["combinedObjectiveForms"] == ["weighted_sum"] and earlier["certificateKinds"] == []
