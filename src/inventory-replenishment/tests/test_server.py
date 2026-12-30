"""The server as an operator starts it."""

from __future__ import annotations


def test_lists_no_extension():
    from ocp_sdk import PROTOCOL_VERSION

    from ocp_server_inventory_replenishment.server import make_server

    capability = make_server().handle(
        "get_capability", {"protocolVersion": PROTOCOL_VERSION, "kind": "GetCapabilityRequest"}
    )
    assert not capability.get("extensions")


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
        "ocp_server_inventory_replenishment.server",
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
