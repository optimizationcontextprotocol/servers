# OCP reference servers

Reference servers for the Optimization Context Protocol: one per problem definition published with
the specification, each small enough to read in one sitting and run with one command. They show
how a server implements the protocol; they are not production services.

| Server | Problem definition | Solver | Ranked selections (0.3.0) | Folder |
| --- | --- | --- | --- | --- |
| [routing-vehicles](src/routing-vehicles) | `routing.vehicles@0.3.0` and `@0.2.0` | OR-Tools routing (Apache-2.0) | by weights; never claimed optimal | `src/routing-vehicles` |
| [scheduling-shifts](src/scheduling-shifts) | `scheduling.shifts@0.3.0` and `@0.2.0` | OR-Tools CP-SAT (Apache-2.0) | in stages, one per rank; CP-SAT's proofs | `src/scheduling-shifts` |
| [inventory-replenishment](src/inventory-replenishment) | `inventory.replenishment@0.3.0` and `@0.2.0` | HiGHS (MIT) | in stages, one per rank; HiGHS's proofs | `src/inventory-replenishment` |

Each server is built on the [Python SDK](https://github.com/optimizationcontextprotocol/python-sdk), serves MCP over stdio (`--mcp`) or over Streamable HTTP (`--mcp-http PORT`), or HTTP on loopback (`--http PORT`), and is checked with the [conformance runner](https://github.com/optimizationcontextprotocol/conformance) over each: every check passes or does not apply, except, for `inventory.replenishment` 0.2.0, three solves whose `infeasible` answer none of that version's cases confirms, which the runner reports not tested (see that server's README). The definition's own reference evaluator computes every number a server reports; the solver only proposes plans, and `optimal` or `infeasible` is reported only when the solver proves it for the definition's own objective.

## Run a server

You need [uv](https://docs.astral.sh/uv/) and nothing else checked out: each server installs and runs from its own
folder. uv picks Python 3.12 to 3.15 and installs every package, the
[SDK](https://pypi.org/project/ocp-sdk/) included, at the version in the folder's `uv.lock`.

```sh
git clone https://github.com/optimizationcontextprotocol/servers
cd servers/src/routing-vehicles
uv run ocp-server-routing-vehicles --http 8000   # HTTP on 127.0.0.1:8000
uv run ocp-server-routing-vehicles --mcp         # MCP over stdio
uv run ocp-server-routing-vehicles --mcp-http 8001              # MCP over Streamable HTTP: http://127.0.0.1:8001/mcp
uv run ocp-server-routing-vehicles --http 8000 --mcp-http 8001  # both, from one process
```

The same for `scheduling-shifts` and `inventory-replenishment`. To use one from an MCP client, register the command
`uv run --directory <the server's folder> ocp-server-<name> --mcp`, or give the client the URL of a server run with
`--mcp-http`. Without uv, run `pip install .` in the server's folder.

### MCP over HTTP, behind a reverse proxy

`--mcp-http PORT` serves the same MCP tools as `--mcp` over MCP's Streamable HTTP transport: one endpoint, `/mcp`,
stateless, answering with JSON. An AI assistant or any MCP client that takes a server URL can call it. With `--http`
too, one process serves both on their two ports, over the same server: a solve job started over one is seen over the
other. Two ports keep each binding's own rules apart (the HTTP binding's paths, Host and Origin checks and size
limits; the MCP library's transport) with no shared router to write.

Like the HTTP binding, it listens on `127.0.0.1`, so a reverse proxy on the same host publishes it. It keeps the MCP
library's DNS-rebinding protection: a Host other than `127.0.0.1:PORT`, `localhost:PORT` or `[::1]:PORT` gets 421,
and a request carrying an Origin gets 403. So the proxy either rewrites Host, as for the HTTP binding, or keeps the
public name and the server allows it with `--mcp-allowed-host ocp.example.org` (`--mcp-allowed-origin URL` admits a
browser origin). To publish each server under its own path prefix, strip the prefix. With Caddy, rewriting Host:

```caddyfile
ocp.example.org {
	handle_path /routing-vehicles/* {
		handle /mcp {
			reverse_proxy 127.0.0.1:8001 {
				header_up Host {upstream_hostport}
				header_up -Origin
			}
		}
		handle {
			reverse_proxy 127.0.0.1:8000 {
				header_up Host {upstream_hostport}
				header_up -Origin
			}
		}
	}
}
```

The MCP endpoint is then `https://ocp.example.org/routing-vehicles/mcp`, and the HTTP binding's base URL
`https://ocp.example.org/routing-vehicles`. A solve over MCP keeps its POST open until the solve ends, so the proxy
needs no read timeout shorter than the longest solve (Caddy sets none by default). Authentication, TLS and quotas
belong to the deployment.

## Use it from your app

A server is a Python package, so an app can call it in-process, with no network, or over HTTP to a running server.
Build the definition's input from your own records (its units are fixed: metres, seconds, kilograms, RFC 3339
times; `examples/` in each folder holds complete inputs, and the definition's page lists every field), solve, read
the plan back, and check it with your own copy of the definition's reference evaluator. From
`src/routing-vehicles`, with `problem` built from your data:

```python
from ocp_sdk import Client, DefinitionPackage, InProcessTransport
from ocp_server_routing_vehicles.server import PACKAGE, make_server


def main():
    client = Client(InProcessTransport(make_server()))  # or Client(HttpTransport("http://127.0.0.1:8000"))
    request = Client.solve_request(client.get_capability(), problem, time_limit_ms=5000)  # the suggested selection
    result = client.solve(request)
    for route in result["solution"]["routes"]:          # each van: its departure and its stops in order
        print(route["vehicle"], route["departure"], [(s["visit"], s["start"]) for s in route["stops"]])
    metrics = {m["id"]: m["value"] for m in result["metrics"]}  # measured by the reference evaluator, not the solver
    print(result["status"], metrics["total_distance"], metrics["total_duration"], metrics["unassigned_visits"])
    print(client.verify(result, DefinitionPackage(PACKAGE), request).ok)  # your own evaluator agrees with every number


if __name__ == "__main__":  # the solver runs in a process of its own, which imports this file again
    main()
```

`result["constraints"]` says which constraints the plan keeps and by how much it breaks the others. To see a
selection's choices, print `client.get_capability()["suggestedSelection"]`; pass your own as `selection=`.

## Suggested selections

Each server suggests a selection a client can start from. Each is chosen so that the plan it gives is one a
planner would accept as it is, not only the cheapest by one measure, and each README says why:

| Server | Suggested selection | Without the second objective |
| --- | --- | --- |
| routing-vehicles | distance in km plus van time in minutes; capacity, windows, shifts, every visit: hard | vans wait at windows for hours: on a 60-stop day, 1,434 van-minutes against 613, for 1.4% less distance |
| scheduling-shifts | labour cost in thousands plus workload spread in tens of hours; requests soft | the four-week example gives one employee 1 shift and others 20 |
| inventory-replenishment | total cost plus each lost sale at one currency unit; fill rate 95% hard | the corner shop turns away 26 sales to save €6.76 |

## Time limits

A server starts the time limit when its model is built (building it comes on top, as the specification says) and
stops its solver a margin before the limit: the SDK's stop margin, a tenth of the limit, at least 100 ms but at most
half of it, at most 2 s (the routing server holds back at least 200 ms). Solvers treat their own limit as a target:
CP-SAT and HiGHS were seen to overrun it by 3 to 130 ms. Measured at 100 ms to 1 s,
every search of every server ended at least 18 ms before the limit on an idle machine.

On a busy one, a margin covers only so much. In a container held to one CPU (Docker's `--cpus 1`) and running nine
solves at once, the CPU quota froze every process of the container for most of each 100 ms period: 1 s searches
still ended in time (routing within 899 ms, scheduling and inventory well before the limit, as they finish early),
but 100 ms searches did not always (up to 200 ms). A deployment that must keep short limits under load gives the
container a CPU share instead of a hard quota, or fewer concurrent solves.

## Container images

`Dockerfile` builds one server as an HTTP remote, with every package at the version in the server's `uv.lock`:
`docker build --build-arg SERVER=routing-vehicles -t ocp-server-routing-vehicles .`. The HTTP binding listens on `127.0.0.1` only and accepts only a loopback `Host` and no `Origin`, so a
reverse proxy in the same network namespace publishes it. With `MCP_PORT` set, the image also serves MCP over
Streamable HTTP on that port (`MCP_ALLOWED_HOST` and `MCP_ALLOWED_ORIGIN` pass `--mcp-allowed-host` and
`--mcp-allowed-origin`); without it, HTTP only.

## Check conformance

Start a server exactly as "Run a server" says and point the
[conformance runner](https://github.com/optimizationcontextprotocol/conformance) at it, from a clone of the
runner, with the definition package from the server's folder:

```sh
S=../servers/src/routing-vehicles
D=$S/ocp_server_routing_vehicles/routing.vehicles/0.3.0
uv run --directory $S ocp-server-routing-vehicles --http 8000 &
uv run ocp-conformance --http http://127.0.0.1:8000 --definition $D
uv run ocp-conformance --mcp-command "uv run --directory $S ocp-server-routing-vehicles --mcp" --definition $D
uv run --directory $S ocp-server-routing-vehicles --mcp-http 8001 &
uv run ocp-conformance --mcp-url http://127.0.0.1:8001/mcp --definition $D
```

The extensions' checks are then `NOT_APPLICABLE`: the servers list no extension.

Each server serves 0.3.0 and 0.2.0 from one process: its capability lists both, and the runner checks the version
whose package it is given (`.../0.2.0` checks 0.2.0). 0.3.0 is the same problem built from a base and parts pinned
by a lock, and takes ranked selections (the `lexicographic` form) as well as the weighted sum; 0.2.0, written whole,
takes the weighted sum only. The results for every server, both versions, every binding (HTTP, MCP over stdio and
over Streamable HTTP) are in each server's README.

Rules:

- Open-source dependencies only, each with its licence checked; synthetic example data only.
- Each server passes the specification's definition check and conformance for its definition.
- Written from the specification alone.

Modelled on the [MCP reference servers](https://github.com/modelcontextprotocol/servers).

## License

Code under the Apache License 2.0, documentation under CC-BY-4.0. See [LICENSE](LICENSE) and
[NOTICE](NOTICE).
