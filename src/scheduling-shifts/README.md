# OCP server: scheduling.shifts 0.3.0 and 0.2.0 with OR-Tools CP-SAT

A reference server for the problem definition `scheduling.shifts` 0.3.0 (and 0.2.0, served too), shift scheduling: for each employee
and each date of a horizon, one shift type or a day off. It is built on the OCP Python SDK, which carries the
protocol and runs the definition's reference evaluator on every plan; this server adds the solver,
[OR-Tools CP-SAT](https://developers.google.com/optimization/cp/cp_solver) (9.15 on Python 3.12 to 3.14, 10.0.0rc1 on
3.15), and its offer.

## Run

```sh
uv run ocp-server-scheduling-shifts --http 8000   # HTTP on 127.0.0.1:8000
uv run ocp-server-scheduling-shifts --mcp         # MCP over stdio
uv run ocp-server-scheduling-shifts --http 8000 --mcp-http 8001   # and MCP over Streamable HTTP at :8001/mcp
```

From this folder, with nothing else checked out: uv installs the SDK at the version in `uv.lock`. Python 3.12
to 3.15: 3.15 runs OR-Tools 10.0.0rc1, the only release with 3.15 wheels (none for Linux arm64 yet); earlier versions
run 9.15. The
[repository README](../../README.md) shows how to use a server from your app, and how to check conformance.

Solve the four-day example with the server's suggested selection:

```python
import json
from ocp_sdk import Client
from ocp_sdk.http_binding import HttpTransport

client = Client(HttpTransport("http://127.0.0.1:8000"))
request = Client.solve_request(client.get_capability(), input=json.load(open("examples/four-days.json")))
result = client.solve(request)
print(result["status"], result["combinedObjective"])   # optimal 11.7256
```

## What it offers

| | |
| --- | --- |
| Objectives | `minimize_labor_cost`, `minimize_workload_spread`, weighted and scaled as the definition says |
| Constraints | `coverage`, `min_rest`, `max_consecutive_working_days`, `max_shifts_per_week`, `honor_requests`; each hard or soft, with any weight; the three with an `employees` scope can be selected more than once |
| Combined objective | 0.3.0: the weighted sum, and ranked selections (`lexicographic`), solved in stages, one per rank used; 0.2.0, written whole: the weighted sum only |
| Statuses | `optimal` with CP-SAT's proof and bound; `infeasible` when CP-SAT proves no plan keeps the rules and hard constraints; otherwise `feasible`, with CP-SAT's bound when it has one |
| Proofs | CP-SAT's own report (`solver_reported`); `certificateKinds` is empty: the server returns no certificate |
| Solve parameters | `randomSeed` (CP-SAT's `random_seed`, default 0); `numWorkers` 8 is declared as `const`, so runs are not repeatable even with the same seed |
| Suggested selection | labour cost in thousands (`scale` 1000) plus workload spread in tens of hours (`scale` 10); coverage, 11 h rest, at most 5 days in a row and 5 shifts a week hard; requests soft, weight 10 |
| Time limit | 100 ms to 300 s, counted from when the model is built; CP-SAT stops the SDK's stop margin before it (a tenth of the limit, at least 100 ms but at most half of it, at most 2 s); solve jobs supported |

Nothing in the definition is left out. The model is the definition itself: one Boolean per employee, date and
shift type, and every rule and selected constraint written as the definition's page and evaluator state it,
history and fixed entries included. Times are whole minutes, so constraints need no rounding.

## Ranked selections

A selection that gives its objectives and soft instances ranks is solved in stages, one per rank it uses, lowest
first, each given an equal share of the time left. A stage minimizes its rank's item of the combined objective, each
objective rounded down to its resolution by an integer bucket variable, then keeps that item at most at the value
found and starts the next stage from the plan found. The result is `optimal` only when CP-SAT proves every stage
optimal, and its bound lists each stage's bound, as far as the stages ran:

```python
capability = client.get_capability()
selection = capability["suggestedSelection"]
selection["objectives"][0] |= {"rank": 1, "resolution": 100}  # labour cost first, rounded down to 100
selection["objectives"][1] |= {"rank": 2, "resolution": 0}    # then the workload spread
for instance in selection["constraints"]:
    if instance["hardness"] == "soft":
        instance["rank"] = 2                                      # requests count with the spread
request = Client.solve_request(capability, json.load(open("examples/four-days.json")), selection)
result = client.solve(request)
print(result["status"], result["combinedObjective"], result["objectiveBound"])   # optimal [1.5, 31.5] [1.5, 31.5]
```

CP-SAT works in exact integers here, so a value on a bucket's edge is in that bucket; one within the
specification's 1e-9 below an edge, which takes costs of about 10^5 or more with cents, is counted in the bucket
below, never above, so CP-SAT's bounds stay bounds by the definition. Where the plan returned has such a value, the
result is `feasible`, its bound list stops at that rank, and a limitation says so (a test shows it with a labor cost
of 99,999,999.96 and a resolution of 10^8).

CP-SAT can name the assumptions behind an infeasibility, which could become a conflict set. The server does not
return one: a `conflict_set` certificate names the checker that confirmed it, by identifier, version and the SHA-256
of the program, and neither the SDK nor this server has such a checker yet.
Infeasibility is CP-SAT's own report.

## Why this suggested selection

Labour cost alone shares shifts as unevenly as cost allows: on the four-week example (12 employees) the cheapest
plan gives one employee 1 shift and most 20, a spread of 160 hours. Spread weighs against cost, at one hour of spread
per 100 units of the input's currency. At that rate the plan staffs exactly the 196 shifts coverage needs and gives
everyone 16 or 17 of them (spread 8 h) for 3.9% more cost. A heavier weight on spread (one hour per 1,000) reaches
spread 0 only by adding 8 shifts that coverage does not need, at 8.3% more cost. Put your own weight on fairness in
the scales.

## Limitations

- The objective is made integer by multiplying it by the least common denominator of its coefficients, each
  number read as the decimal the request gives (22.4 as 112/5). When that integer could exceed 2^53, the
  objective is rounded instead, and the result carries no optimality claim and no bound.
- When CP-SAT proves no plan keeps every rule and hard constraint, the result is `infeasible` with no plan.
  Select constraints soft to get the best plan that breaks them.
- CP-SAT searches with 8 workers; a search stopped by the time limit can return different plans on different
  runs.
- The time limit counts from when the model is built. CP-SAT treats its own limit as a target and was seen to
  overrun it by a few milliseconds, so it is given the limit less the SDK's stop margin; at 100 ms to 1 s on the
  four-week example every search ended at least 21 ms before the limit.
- A ranked selection gives each rank an equal share of the time left, so an early rank can be stopped before its
  proof while a later one would have needed less. A stage that is not proved optimal ends the claim; the bound then
  lists the stages' bounds as far as they ran.

## Layout

| Path | What it is |
| --- | --- |
| `ocp_server_scheduling_shifts/server.py` | The offer and the CP-SAT model |
| `ocp_server_scheduling_shifts/scheduling.shifts/` | The definition packages (0.3.0 with its lock, 0.2.0) and the Core schema, copied from the specification by `ocp-definition sync`; never edited by hand |
| `examples/` | Synthetic inputs: the definition's four-day example, and four weeks for twelve employees |
| `tests/` | Every definition case over in-process, HTTP and MCP; the examples; the solver's claims, weighted and ranked, checked against every plan of small inputs |

## Develop

```sh
uv run pytest
uv run ruff check && uv run ruff format --check
uv run ocp-definition sync ../../../optimizationcontextprotocol scheduling.shifts@0.3.0 ocp_server_scheduling_shifts/scheduling.shifts   # refresh a package
uv run ocp-definition sync ../../../optimizationcontextprotocol scheduling.shifts@0.2.0 ocp_server_scheduling_shifts/scheduling.shifts
```

## Conformance

Every check passed or does not apply, in every run below: the [conformance runner](https://github.com/optimizationcontextprotocol/conformance) 0.1.0, on
2026-12-30, with the SDK 0.1.1, the server started from its folder as the
[repository README](../../README.md#check-conformance) says: with `--http PORT --mcp-http PORT` for the HTTP and the
MCP (Streamable HTTP, `--mcp-url`) columns, and by the runner with `--mcp` (`--mcp-command`) for MCP over stdio.
Passed checks per layer, with those that do not apply:

| Start | Version | HTTP | MCP (stdio) | MCP (Streamable HTTP) |
| --- | --- | --- | --- | --- |
| as in Run | 0.3.0 | protocol 39 + 1 n/a, input 17, evaluation 89, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 17, evaluation 89, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 17, evaluation 89, capability 17 + 15 n/a |
| as in Run | 0.2.0 | protocol 38 + 2 n/a, input 14, evaluation 42, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 14, evaluation 42, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 14, evaluation 42, capability 17 + 15 n/a |

## Licences

This server: Apache-2.0. OR-Tools: Apache-2.0. The OCP Python SDK: Apache-2.0; its dependencies: `jsonschema`, MIT;
`rfc3339-validator`, MIT; `mcp`, MIT. The examples are synthetic.
