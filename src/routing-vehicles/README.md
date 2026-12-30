# routing.vehicles on OR-Tools routing

An OCP server for the problem definition `routing.vehicles` 0.3.0 (and 0.2.0, served too): vehicle routing with weight and volume
capacities, time windows, shifts, required skills and preassigned vehicles. It plans routes with the
[OR-Tools](https://developers.google.com/optimization/routing) vehicle routing solver.

The [OCP Python SDK](https://github.com/optimizationcontextprotocol/python-sdk) does the protocol: it checks every request, runs the definition's
reference evaluator on each plan, decides the status and fills in the result. This server adds the offer and the
solver, both in [`ocp_server_routing_vehicles/server.py`](ocp_server_routing_vehicles/server.py).

## Run it

With [uv](https://docs.astral.sh/uv/), from this folder, with nothing else checked out (uv installs the SDK
at the version in `uv.lock`). Python 3.12 to 3.14 run OR-Tools 9.15; Python 3.15 runs OR-Tools 10.0.0rc1, the only
release with 3.15 wheels, which has none for Linux arm64 yet ([`ortools_routing.py`](ocp_server_routing_vehicles/ortools_routing.py)
serves both APIs):

```sh
uv run ocp-server-routing-vehicles --http 8000   # HTTP on 127.0.0.1:8000
uv run ocp-server-routing-vehicles --mcp         # MCP over stdio
uv run ocp-server-routing-vehicles --http 8000 --mcp-http 8001   # and MCP over Streamable HTTP at :8001/mcp
```

To use it from an MCP client, register the command `uv run --directory <this folder> ocp-server-routing-vehicles
--mcp`. Its tools take Core request messages; the capability (`ocp_get_capability`) shows the suggested selection to
start from. The [repository README](../../README.md) shows how to check conformance.

## Use it from your app

In-process, with `problem` built from your own records in the definition's units (metres and seconds in `matrix`,
kilograms or your own weight unit in `capacity` and `demand`, RFC 3339 times; see
[`examples/city-deliveries.json`](examples/city-deliveries.json)):

```python
from ocp_sdk import Client, DefinitionPackage, InProcessTransport
from ocp_server_routing_vehicles.server import PACKAGE, make_server


def main():
    client = Client(InProcessTransport(make_server()))  # or Client(HttpTransport("http://127.0.0.1:8000"))
    request = Client.solve_request(client.get_capability(), problem, time_limit_ms=5000)
    result = client.solve(request)
    for route in result["solution"]["routes"]:
        print(route["vehicle"], route["departure"], [(s["visit"], s["start"]) for s in route["stops"]])
    metrics = {m["id"]: m["value"] for m in result["metrics"]}  # from the definition's reference evaluator
    print(result["status"], metrics["total_distance"], metrics["total_duration"], metrics["unassigned_visits"])
    print(client.verify(result, DefinitionPackage(PACKAGE), request).ok)  # checked with your own copy of the evaluator


if __name__ == "__main__":  # the solver runs in a process of its own, which imports this file again
    main()
```

A stop's `start` is when its service starts. A time window here is kept when service *ends* by the window's close,
as the definition says; many routing tools only require service to *start* by then.

No access to the git repositories? Install from local copies: see the
[repository README](../../README.md#without-access-to-the-git-repositories).

**From your records to `problem`.** The input schema (`client.get_capability()["inputSchema"]`, or
`definition.json`) decides what is accepted:

- **IDs** of the depot, vehicles, visits, skills and matrix nodes match `^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$`: 1 to 64
  letters, digits, `_`, `.` and `-`, starting with a letter or digit. Keep yours where they fit; otherwise number
  them (`to_ocp = {own: f"v{i}" for i, own in enumerate(my_ids)}`) and map the plan back.
- **The matrix** has a row and a column per node, the depot and each visit, in `matrix.nodes` order: distances in
  metres, durations in whole seconds. With travel data by location, look each node's location up; two visits at
  the same address get 0 between them:

  ```python
  where = {depot_id: depot_location} | {v["id"]: location_of[v["id"]] for v in visits}
  nodes = [depot_id] + [v["id"] for v in visits]
  def leg(a, b, field):  # legs[(from_location, to_location)] = {"km": ..., "minutes": ...}
      return 0 if where[a] == where[b] else legs[(where[a], where[b])][field]
  matrix = {"nodes": nodes,
            "distances": [[round(leg(a, b, "km") * 1000) for b in nodes] for a in nodes],
            "durations": [[round(leg(a, b, "minutes") * 60) for b in nodes] for a in nodes]}
  ```

**Check the plan your app writes**, not only the server's result. `client.verify` checks what the server returned;
your app's output is that after your own conversion (IDs mapped back, times formatted), and a stop printed as
`HH:MM` without its seconds can start before the van arrives once read back. Turn the plan you write back into the
solution's shape and measure it with your copy of the evaluator:

```python
measured = DefinitionPackage(PACKAGE).evaluate({"input": problem, **result["appliedSelection"], "solution": my_plan})
assert measured["valid"] and not any(c["violation"] for c in measured["constraints"]), measured
```

or from the command line, against a running server: `ocp-call --http http://127.0.0.1:8000 evaluate --input
problem.json --solution plan.json`.

## What it offers

| | |
| --- | --- |
| Objectives | `minimize_total_distance`, `minimize_total_duration`, `minimize_vehicles_used`, each with its `scale` |
| Constraints | `weight_capacity`, `volume_capacity`, `time_windows`, `shifts`, `all_visits_assigned`: each hard or soft, a soft one with any weight |
| Rules always kept | required skills, preassigned vehicles, one route per vehicle, each visit at most once, consistent times |
| Suggested selection | total distance in km (`scale` 1000) plus total duration in minutes (`scale` 60); weight capacity, time windows, shifts and every visit assigned, all hard |
| Solve parameters | `localSearchMetaheuristic`: `GUIDED_LOCAL_SEARCH` (default, searches until the time limit) or `GREEDY_DESCENT` (stops at the first local optimum); `firstSolutionStrategy` is fixed at `PATH_CHEAPEST_ARC`. No seed: the search has no random choices to seed (see Limitations) |
| Time limit | 100 ms to 300 s, counted from when the model is built; the search is told to stop a margin before it (a tenth of the limit, at least 200 ms but at most half of it, at most 2 s). Solve jobs are offered; once a first plan is found, a cancelled job stops at the next plan the search finds (within 70 ms on 100 to 400 stops) |
| Combined objective | 0.3.0: the weighted sum, and ranked selections (`lexicographic`), searched by weights; 0.2.0, written whole: the weighted sum only |
| Statuses | `feasible` or `unknown`; never `optimal` or `infeasible` |
| Proofs | none, so `certificateKinds` is empty |

The selected objectives and soft constraints become one cost in the OR-Tools model: distance as the arc cost,
duration as each route's span cost, vehicles as a fixed cost per used vehicle, soft time windows and shifts as
soft bounds on the time dimension, soft capacities as soft bounds on the load dimensions, and unassigned visits
as disjunction penalties. Hard constraints are bounds and dimension capacities. Required skills and preassigned
vehicles restrict which vehicle may serve each visit.

### Ranked selections

OR-Tools routing searches one integer cost, so a selection that gives its objectives and soft instances ranks is
searched by weights: each rank's terms get a common factor of their own, as the weighted sum's do, and each rank is
then multiplied so that one step of it costs more than everything every later rank can add. Fewest vans first, then
distance to the whole kilometre, then van time:

```python
selection = dict(client.get_capability()["suggestedSelection"])
selection["objectives"] = [
    {"id": "minimize_vehicles_used", "weight": 1, "rank": 1, "resolution": 0},
    {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 1000}, "rank": 2, "resolution": 1000},
    {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 60}, "rank": 3, "resolution": 0},
]
result = client.solve(Client.solve_request(client.get_capability(), problem, selection))
print(result["status"], result["combinedObjective"])   # on city-deliveries.json: feasible [3.0, 46.0, 168.05]
```

Resolutions are not modelled: the search prefers less distance even within one kilometre, where the definition
ranks plans by van time. Like every plan this server returns, a ranked plan is never claimed optimal.

## Why this suggested selection

Distance alone rewards a plan that drives least, however long the vans are out: a van that reaches a stop before
its window waits there, and the plan does not care. On a 60-stop day with 5 vans and windows on every third stop
(a held-out synthetic input, 5 s each), distance alone gave 149.7 km and 1,434 van-minutes; adding duration at one
kilometre per minute gave 151.8 km and 613 van-minutes: 1.4% more driving for 57% less van time. One kilometre per
minute weighs an hour on the road as 60 km, about what a driver's hour costs against a van's running cost per
kilometre; put your own costs in the two scales. On the 12-stop example both give 41.3 km, and the duration drops
from 327 to 158 minutes.

Whatever the selection, each route's times are tightened after the search: every stop but the last moves as late as
the next stop and its own window allow, and the van leaves as late as its first stop allows. The order of stops and
the return do not change, so nothing measured gets worse and waiting moves to the depot.

## Limitations

- OR-Tools routing is a local search with no bound, so no plan is claimed optimal and no input is claimed
  infeasible. With guided local search, the plan depends on how far the search gets before the time limit.
- The model's cost is an integer stand-in for the definition's combined objective: every term is multiplied by
  one common factor and rounded, and a term below a millionth of the largest may round to nothing. Every number
  in a result comes from the definition's reference evaluator, never from the model.
- A ranked selection's cost multiplies each rank to outweigh every later one, so the integers grow with the number
  of ranks; every rank's factor is made coarser until the largest cost fits, and a later rank's small terms may
  then round to nothing. Resolutions are not modelled (see Ranked selections).
- Weights and volumes are scaled to integers, exactly when they have at most 6 decimal places; otherwise demands
  are rounded up and capacities down, so a hard capacity the model keeps is kept in the plan.
- Times are whole seconds. A time window or shift bound with fractional seconds is rounded inward.
- A hard `all_visits_assigned` is a very large cost per unassigned visit rather than a strict rule, so a plan is
  returned even when not every visit fits; its status is then `unknown` and the result shows the visits left
  out. A visit with a preassigned vehicle is always served by that vehicle; when no plan can do so within the hard
  constraints, no plan is returned.
- Without `all_visits_assigned` in the selection, leaving a visit out costs nothing, as the definition says; a
  plan that minimizes distance alone then serves only the visits preassigned to a vehicle.
- Each route's stops are moved as late as the next stop and their windows allow, and the route leaves as late as
  its first stop allows. When the input names no time at all, the plan's times start at 2000-01-01T00:00:00Z.
- There is no seed parameter, because there is nothing to seed. OR-Tools routing's search parameters have no random
  seed, and the search this server runs (`PATH_CHEAPEST_ARC`, then guided local search or greedy descent with the
  default operators) makes no random choices. Seeding the constraint solver's generator (`Solver.ReSeed`) changed
  no plan: on RC101 and X-n101-k25 with greedy descent, seeds 1, 2, 3 and 12345 and none gave the same routes, also
  with OR-Tools' random path LNS operators switched on (OR-Tools 9.15). A search that ends before its time limit
  repeats exactly; with guided local search, runs differ only in how far the search gets before the limit.
- Each solve searches in a process of its own, forked from the server (spawned where the platform cannot fork from
  a server process), and the server only waits for it. OR-Tools 9.15's routing binding holds Python's global
  interpreter lock through the whole search, letting it go only in a solution callback: searches running as threads
  of one process took turns at each other's callbacks, so under load a 1 s solve stopped up to 265 ms past its time
  limit (eight concurrent solves in a container held to one CPU), and the server answered slowly meanwhile. In
  processes, with the 200 ms margin, every 1 s search under the same load ended within 899 ms.
- The search is one OR-Tools search for the whole time limit. OR-Tools 10's Python binding cannot cancel a running
  search, so a cancelled job ends it from the next solution callback (`finish_current_search`). An earlier version
  ran the search in slices of a second from the best plan so far; each slice restarted guided local search and
  lost its penalties, and plans on benchmark instances got worse (RC101 at 10 s: 12.2% above the best known, 3.9%
  with one search).

## Examples

[`examples/`](examples) holds synthetic inputs made by [`examples/generate.py`](examples/generate.py) from fixed
seeds: `city-deliveries.json` (twelve deliveries, three vans, one refrigerated) and `too-many-visits.json` (ten
pickups that do not all fit on one truck, with penalties for leaving them).

## Tests

```sh
uv run pytest
uv run ruff check && uv run ruff format --check
```

Every case of the definition runs through the server over HTTP and over MCP; each plan is measured again with the
reference evaluator, apart from the server; where a case's own plan keeps every hard constraint, the server's plan
must too, at no higher cost. The examples are solved under several selections, and the tests check that the
solver never claims a proof, and that in a ranked cost one step of a rank outweighs every later rank while a
single rank gives the weighted sum's costs.

The definition packages in `ocp_server_routing_vehicles/routing.vehicles/0.3.0` (with its lock) and `0.2.0`, and the
Core schema beside them, are copies from the specification repository made by `ocp-definition sync`, at the commit in
`ocp_server_routing_vehicles/routing.vehicles/SOURCE.json`; a test compares them with a checkout next to this
repository:

```sh
uv run ocp-definition sync ../../../optimizationcontextprotocol routing.vehicles@0.3.0 ocp_server_routing_vehicles/routing.vehicles
uv run ocp-definition sync ../../../optimizationcontextprotocol routing.vehicles@0.2.0 ocp_server_routing_vehicles/routing.vehicles
```

## Conformance

Every check passed or does not apply, in every run below: the [conformance runner](https://github.com/optimizationcontextprotocol/conformance) 0.1.0, on
2026-12-30, with the SDK 0.1.1, the server started from its folder as the
[repository README](../../README.md#check-conformance) says: with `--http PORT --mcp-http PORT` for the HTTP and the
MCP (Streamable HTTP, `--mcp-url`) columns, and by the runner with `--mcp` (`--mcp-command`) for MCP over stdio.
Passed checks per layer, with those that do not apply:

| Start | Version | HTTP | MCP (stdio) | MCP (Streamable HTTP) |
| --- | --- | --- | --- | --- |
| as in Run it | 0.3.0 | protocol 39 + 1 n/a, input 15, evaluation 133, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 15, evaluation 133, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 15, evaluation 133, capability 17 + 15 n/a |
| as in Run it | 0.2.0 | protocol 38 + 2 n/a, input 11, evaluation 50, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 11, evaluation 50, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 11, evaluation 50, capability 17 + 15 n/a |

## Licences

| Dependency | Licence |
| --- | --- |
| [OR-Tools](https://github.com/google/or-tools) 9.15 (Python 3.12 to 3.14) or 10.0.0rc1 (Python 3.15) | Apache-2.0 |
| OCP Python SDK | Apache-2.0 |
| `routing.vehicles` definition package (specification repository) | Apache-2.0 |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) | MIT |
| [jsonschema](https://github.com/python-jsonschema/jsonschema) | MIT |
| protobuf, numpy, pandas (through OR-Tools) | BSD-3-Clause |

This server: Apache-2.0.
