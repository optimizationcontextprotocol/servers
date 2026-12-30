"""The synthetic examples, solved with the server's suggested selection over HTTP, each plan measured again with
the reference evaluator."""

from __future__ import annotations

import json

import pytest
from conftest import EXAMPLES, check_solve
from ocp_sdk import Client
from ocp_sdk.http_binding import HttpTransport, running


@pytest.mark.parametrize("path", sorted(EXAMPLES.glob("*.json")), ids=lambda p: p.stem)
def test_example(server, path):
    input_ = json.loads(path.read_text())
    with running(server) as base:
        client = Client(HttpTransport(base))
        request = Client.solve_request(client.get_capability(), input=input_)
        request["budget"] = {"timeLimitMs": 20000}
        result = client.solve(request)
    check_solve(result, input_)
    assert result["status"] in ("feasible", "optimal")
