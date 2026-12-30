# OCP server: inventory.replenishment 0.3.0 and 0.2.0 with HiGHS

A reference server for the problem definition `inventory.replenishment` 0.3.0 (and 0.2.0, served too), replenishment planning: how many
units of each product to order on each day of a horizon, given a deterministic daily demand forecast, lead
times, order days, shelf lives and a store's capacity. It is built on the OCP Python SDK, which carries the
protocol and runs the definition's reference evaluator on every plan; this server adds the solver, the
mixed-integer programming solver [HiGHS](https://highs.dev) 1.16 through `highspy`, and its offer.

## Run

```sh
uv run ocp-server-inventory-replenishment --http 8000   # HTTP on 127.0.0.1:8000
uv run ocp-server-inventory-replenishment --mcp         # MCP over stdio
uv run ocp-server-inventory-replenishment --http 8000 --mcp-http 8001   # and MCP over Streamable HTTP at :8001/mcp
```

From this folder, with nothing else checked out: uv installs the SDK at the version in `uv.lock`. Python 3.12
to 3.15. The
[repository README](../../README.md) shows how to use a server from your app, and how to check conformance.

Solve the two-week corner shop example with the server's suggested selection (lowest total cost plus each lost sale
at one currency unit, each product meeting at least 95% of its demand):

```python
import json
from ocp_sdk import Client
from ocp_sdk.http_binding import HttpTransport

client = Client(HttpTransport("http://127.0.0.1:8000"))
request = Client.solve_request(client.get_capability(), input=json.load(open("examples/corner-shop.json")))
result = client.solve(request)
print(result["status"], result["combinedObjective"])   # optimal 155.02
```

## What it offers

| | |
| --- | --- |
| Objectives | `minimize_total_cost`, `minimize_lost_sales`, weighted and scaled as the definition says |
| Constraints | `fill_rate`, `days_of_stock`, `storage_capacity`, `waste_limit`; each hard or soft, with any weight; all but `storage_capacity` can be selected more than once (for example two fill rates for two scopes) |
| Combined objective | 0.3.0: the weighted sum, and ranked selections (`lexicographic`), solved in stages, one per rank used; 0.2.0, written whole: the weighted sum only |
| Statuses | `optimal` with HiGHS's proof and bound; `infeasible` when HiGHS proves no plan keeps every hard constraint; otherwise `feasible` or `unknown`, with HiGHS's bound when it has one |
| Proofs | HiGHS's own report (`solver_reported`); `certificateKinds` is empty: HiGHS gives no irreducible infeasible subsystem for a mixed-integer program, so the server returns no certificate |
| Solve parameters | `random_seed` (HiGHS's, default 0); HiGHS's `mip_rel_gap` 0, `mip_abs_gap` 1e-6 and `mip_feasibility_tolerance` 1e-9 are declared as `const` |
| Suggested selection | total cost plus lost sales (weight 1: a unit of demand not met weighs one unit of the input's currency); fill rate at least 95%, hard |
| Time limit | 1 ms to 300 s, counted from when the program is built; HiGHS stops the SDK's stop margin before it (a tenth of the limit, at least 100 ms but at most half of it, at most 2 s); solve jobs supported, and cancelling one stops HiGHS |

Nothing in the definition is left out. The program is the definition's day-by-day simulation written as linear
constraints: receipts arrive before demand, demand is met from the oldest units first and what stock cannot meet
is lost, units are discarded at the end of their last sellable day, and holding cost is charged on the closing
stock. Binaries force "sell while there is stock, oldest first", so HiGHS cannot hold stock back to look better
than the evaluator would measure. Cover (`days_of_stock`) is piecewise linear in the stock; a soft instance picks
the piece with a binary.

The tests check this against brute force: on 80 small random inputs and selections, and 39 of them ranked, every
plan is measured with the reference evaluator, and the server reports `infeasible` exactly when no plan keeps the
hard constraints, and otherwise `optimal` at the brute-force optimum, except for 3 ranked selections whose optimum
lies exactly on a bucket's edge (see [Limitations](#limitations)): those are `feasible`, and each item of their
bound lists is checked against every plan.

## Ranked selections

A selection that gives its objectives and soft instances ranks is solved in stages, one per rank it uses, lowest
first, each given an equal share of the time left. A stage minimizes its rank's item of the combined objective, each
objective rounded down to its resolution by an integer variable, then keeps that item at most at the value found
(within 1e-9 of it) and starts the next stage from the plan found. The result is `optimal` only when HiGHS proves
every stage optimal and the evaluator counts the plan's buckets as HiGHS did; its bound lists each stage's bound, as
far as the stages ran and up to the first rank where the evaluator counts the plan a bucket higher. Lost sales first,
then total cost to the nearest 10 below:

```python
capability = client.get_capability()
selection = capability["suggestedSelection"]
selection["objectives"][1] |= {"rank": 1, "resolution": 0}    # minimize_lost_sales first
selection["objectives"][0] |= {"rank": 2, "resolution": 10}   # then minimize_total_cost, rounded down to 10
request = Client.solve_request(capability, json.load(open("examples/corner-shop.json")), selection)
result = client.solve(request)
print(result["status"], result["combinedObjective"], result["objectiveBound"])   # optimal [0.0, 150.0] [0.0, 150.0]
```

## Why this suggested selection

Total cost does not count a sale lost, so cost alone with a 95% fill rate turns away every sale the fill rate
allows whenever that saves anything: on the corner shop example it loses 26 sales (fill rate 95.4%) to save €6.76
(148.26 against 155.02). With each lost sale weighed at one currency unit, below every example product's price, the
plan meets all demand. The fill rate stays as the floor a planner would not go below; raise the weight towards
your margin per unit if a lost sale costs you more.

## Limitations

- `optimal` and `infeasible` are HiGHS's proofs, within its feasibility tolerance of 1e-9 and an absolute gap of
  1e-6 on the combined objective.
- No order arrives after the horizon, and no order is larger than the demand left from its arrival day, rounded
  up. Neither could lower the combined objective or help a constraint, so the optimum is unchanged.
- For a product whose units cannot expire within the horizon, and with no `days_of_stock` selected, the binaries
  that force selling are left out: selling while there is stock never makes a plan worse. The reported numbers
  still come from the evaluator, which always sells.
- The program grows with products times days squared. A few products over a month are usually proven optimal in
  seconds; tens of products over months, with shelf lives and a soft `days_of_stock`, usually stop at the time
  limit with a plan and a bound, or with no plan (`unknown`).
- When the hard constraints cannot all hold, the result is `infeasible` with no plan. Select them soft to get the
  best plan that breaks them.
- The time limit counts from when the program is built. HiGHS was seen to overrun its own limit by up to 130 ms
  in presolve, so it is given the limit less the SDK's stop margin and interrupted once that is reached; at 100 ms
  to 1 s on a 30-product, 60-day input every search ended at least 18 ms before the limit. Presolve itself cannot be
  interrupted.
- A ranked objective is counted in buckets with the definition's own edges, a value within 1e-9 of an edge below it
  counting as on it. HiGHS keeps them within its tolerances (1e-9), so it may count a value on an edge in the bucket
  below, never above, and its bounds stay bounds by the definition. Where the evaluator puts the plan a bucket higher
  than HiGHS counted it, mostly a value exactly on an edge near 0 (in the tests, 3 of 39 small ranked selections),
  the result is `feasible`, its bound list stops at that rank, and a limitation says so. A rank whose bound or value
  reaches 4e8 buckets of a resolution ends the bound list before it, and the result is `feasible`, since the
  definition counts to the nearest edge there (Solve, "Very fine buckets"). A resolution near 1e-9 of the
  objective's values can make HiGHS refuse the program.
- A ranked selection gives each rank an equal share of the time left; a stage that is not proved optimal ends the
  claim.

## Layout

| Path | What it is |
| --- | --- |
| `ocp_server_inventory_replenishment/server.py` | the offer and the solver |
| `ocp_server_inventory_replenishment/inventory.replenishment/` | the definition packages (0.3.0 with its lock, 0.2.0) and the Core schema, copied from the specification by `ocp-definition sync`, never edited |
| `examples/` | synthetic inputs: a corner shop over two weeks, spare parts over a month |
| `tests/` | every definition case over HTTP and MCP; the examples; brute-force checks of `optimal` and `infeasible`, weighted and ranked; time limit and cancellation |

```sh
uv run pytest
uv run ruff check && uv run ruff format --check
uv run ocp-definition sync ../../../optimizationcontextprotocol inventory.replenishment@0.3.0 ocp_server_inventory_replenishment/inventory.replenishment   # refresh a package
uv run ocp-definition sync ../../../optimizationcontextprotocol inventory.replenishment@0.2.0 ocp_server_inventory_replenishment/inventory.replenishment
```

## Conformance

No check failed in any run below. Every check of 0.3.0 passed or does not apply; 0.2.0 has three solves its cases do
not confirm: the [conformance runner](https://github.com/optimizationcontextprotocol/conformance) 0.1.0, on
2026-12-30, with the SDK 0.1.1, the server started from its folder as the
[repository README](../../README.md#check-conformance) says: with `--http PORT --mcp-http PORT` for the HTTP and the
MCP (Streamable HTTP, `--mcp-url`) columns, and by the runner with `--mcp` (`--mcp-command`) for MCP over stdio.
Passed checks per layer, with those that do not apply and those not tested:

| Start | Version | HTTP | MCP (stdio) | MCP (Streamable HTTP) |
| --- | --- | --- | --- | --- |
| as in Run | 0.3.0 | protocol 39 + 1 n/a, input 14, evaluation 86, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 14, evaluation 86, capability 17 + 15 n/a | protocol 33 + 2 n/a, input 14, evaluation 86, capability 17 + 15 n/a |
| as in Run | 0.2.0 | protocol 38 + 2 n/a, input 9, evaluation 27 + 4 not tested, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 9, evaluation 27 + 4 not tested, capability 17 + 15 n/a | protocol 32 + 3 n/a, input 9, evaluation 27 + 4 not tested, capability 17 + 15 n/a |

The checks not tested are 0.2.0's solves of `days-of-stock-short` (direct and as a job), `order-days-empty` and `zero-demand`, which the
server answers `infeasible`: no 0.2.0 case states that those inputs admit no plan, so the runner has nothing to
confirm the answer with and reports it not tested, which is not a pass. 0.2.0 is published whole and its cases
cannot change; 0.3.0 states all three (`days-of-stock-short`, and the combination cases `infeasible-no-order-days`
and `infeasible-stock-expires-unsold`), and its solves of them pass.

## Licences

This server: Apache-2.0. HiGHS and `highspy`: MIT. The OCP Python SDK, `jsonschema` and the MCP Python SDK: see
their packages.
