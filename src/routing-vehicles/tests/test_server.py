"""The offer, the solver's honesty, jobs, and the vendored definition package."""

from __future__ import annotations

import json
import time

import pytest
from conftest import ROOT, example
from ocp_sdk import PROTOCOL_VERSION, Client, InProcessTransport, SolveTask, sync

from ocp_server_routing_vehicles.server import OFFER, PACKAGE, _scale_for


def test_offers_every_objective_and_constraint_of_the_definition(server):
    capability = server.handle("get_capability", {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"})
    definition = json.loads((PACKAGE / "definition.json").read_text())
    assert {o["id"] for o in capability["objectives"]} == {o["id"] for o in definition["objectives"]}
    offered = {c["id"]: set(c["supportedHardness"]) for c in capability["constraints"]}
    assert offered == {c["id"]: {"hard", "soft"} for c in definition["constraints"]}


def test_fixed_settings_are_const_solve_parameters():
    properties = OFFER.solve_parameters_schema["properties"]
    assert properties["firstSolutionStrategy"]["const"] == "PATH_CHEAPEST_ARC"
    assert "default" in properties["localSearchMetaheuristic"]


def test_never_claims_optimal_or_infeasible(server):
    # Every proposal the solver makes carries no claim, so no result can say optimal or infeasible.
    seen = []
    served = server.first  # 0.2.0, which the capability describes first
    original = served.solver

    def spy(task: SolveTask):
        proposal = original(task)
        seen.append(proposal)
        return proposal

    served.solver = spy
    try:
        client = Client(InProcessTransport(server))
        capability = client.get_capability()
        for name in ("city-deliveries", "too-many-visits"):
            result = client.solve(Client.solve_request(capability, example(name), time_limit_ms=200))
            assert result["status"] in ("feasible", "unknown") and result["proof"] is None
    finally:
        served.solver = original
    assert seen and all(p.claim is None and p.bound is None for p in seen)


def test_a_preassigned_visit_that_cannot_be_served_gives_no_plan(server):
    problem = example("city-deliveries")
    for visit in problem["visits"]:
        if visit["id"] == "stop-04":  # needs a refrigerated box, which van-a lacks
            visit["preassignedVehicle"] = "van-a"
    client = Client(InProcessTransport(server))
    result = client.solve(Client.solve_request(client.get_capability(), problem, time_limit_ms=200))
    assert result["status"] == "unknown" and result["solution"] is None
    assert any("stop-04" in text for text in result["provenance"]["limitations"])


def test_a_cancelled_job_stops_the_search(server):
    client = Client(InProcessTransport(server))
    request = Client.solve_request(client.get_capability(), example("city-deliveries"), time_limit_ms=60000)
    job = client.start_solve_job(request)
    time.sleep(0.5)
    started = time.monotonic()
    client.cancel_solve_job(job["jobId"])
    while (job := client.get_solve_job(job["jobId"]))["state"] != "done":
        assert time.monotonic() - started < 10
        time.sleep(0.05)
    assert job["outcome"]["termination"] == "cancelled"


def test_lists_no_extension():
    from ocp_sdk import PROTOCOL_VERSION

    from ocp_server_routing_vehicles.server import make_server

    capability = make_server().handle(
        "get_capability", {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"}
    )
    assert not capability.get("extensions")


def test_a_route_waits_at_the_depot_not_between_stops(server):
    # Every stop but the last is as late as the next stop and its own window allow: no idle time between stops
    # that a later departure could remove.
    client = Client(InProcessTransport(server))
    capability = client.get_capability()
    problem = example("city-deliveries")
    result = client.solve(Client.solve_request(capability, problem, time_limit_ms=500))
    visits = {v["id"]: v for v in problem["visits"]}
    nodes = {n: i for i, n in enumerate(problem["matrix"]["nodes"])}
    durations = problem["matrix"]["durations"]
    for route in result["solution"]["routes"]:
        stops = route["stops"]
        for here, there in zip(stops, stops[1:], strict=False):
            visit = visits[here["visit"]]
            idle = (
                (_when(there["start"]) - _when(here["start"])).total_seconds()
                - visit.get("serviceTime", 0)
                - durations[nodes[here["visit"]]][nodes[there["visit"]]]
            )
            window = visit.get("timeWindow")
            at_close = window and _when(here["start"]).timestamp() + visit.get("serviceTime", 0) >= (
                _when(window["end"]).timestamp() - 1
            )
            assert idle <= 1 or at_close, (route["vehicle"], here, there, idle)


def _when(text):
    from datetime import datetime

    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def test_the_definition_package_is_the_specifications_copy():
    spec = ROOT.parents[2] / "optimizationcontextprotocol"
    if not (spec / "problems").is_dir():
        pytest.skip("no specification checkout next to this repository")
    folder = PACKAGE.parent
    for version in ("0.2.0", "0.3.0"):
        assert sync.differences(spec, f"routing.vehicles@{version}", folder) == [], (
            f"refresh with: uv run python -m ocp_sdk.sync {spec} routing.vehicles@{version} {folder}"
        )


def test_loads_are_scaled_exactly_when_they_have_few_decimals():
    assert _scale_for([0.2, 0.4, 3, 2.5]) == 10
    assert _scale_for([800, 150]) == 1
    assert _scale_for([0.1234567]) == 10**6  # more than 6 decimals: rounded, demands up and capacities down


def test_serves_http_and_mcp_over_http_from_one_process():
    """`--http PORT --mcp-http PORT`: the HTTP binding and MCP over Streamable HTTP, one server behind both."""
    import json
    import socket
    import subprocess
    import sys
    import urllib.request

    from ocp_sdk import PROTOCOL_VERSION
    from ocp_sdk.mcp_binding import McpTransport

    ports = []
    for _ in range(2):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            ports.append(probe.getsockname()[1])
    command = [
        sys.executable,
        "-m",
        "ocp_server_routing_vehicles.server",
        "--http",
        str(ports[0]),
        "--mcp-http",
        str(ports[1]),
    ]
    process = subprocess.Popen(command, stderr=subprocess.PIPE, text=True)
    try:
        assert "MCP over Streamable HTTP" in process.stderr.readline() + process.stderr.readline()
        with McpTransport(url=f"http://127.0.0.1:{ports[1]}/mcp") as transport:
            over_mcp = transport.call(
                "get_capability", {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"}
            )
        with urllib.request.urlopen(f"http://127.0.0.1:{ports[0]}/v1/capability") as answer:
            over_http = json.loads(answer.read())
        assert set(over_mcp["sizeLimits"]) == {"http", "mcp"} and over_http["sizeLimits"] == over_mcp["sizeLimits"]
        assert over_http["problemDefinitions"] == over_mcp["problemDefinitions"]
    finally:
        process.terminate()
        process.wait(10)
