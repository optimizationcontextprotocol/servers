"""An OCP server for routing.vehicles 0.3.0 (and 0.2.0), solved with OR-Tools routing.

The OCP SDK does the protocol: it checks every request, runs the definition's reference evaluator on the plan,
decides the status and fills in the result. This file holds what a server author writes: the offer and a solver
that turns one valid request into a plan.

The solver builds an OR-Tools routing model from the request: the selected objectives and soft constraints
become one integer cost, the hard constraints become dimensions and bounds, and the definition's rules (required
skills, preassigned vehicles) restrict which vehicle may serve a visit. OR-Tools searches; the plan's numbers
come from the evaluator, never from the model.

A ranked selection (combined `lexicographic`) is searched by weights: each rank's terms are multiplied so that
one step of a rank outweighs everything every later rank can add. Its resolutions are not modelled, so this is a
search for good plans, like the weighted sum's, and never claims one optimal.

    ocp-server-routing-vehicles --http 8000   # HTTP on 127.0.0.1:8000
    ocp-server-routing-vehicles --mcp         # MCP over stdio
"""

from __future__ import annotations

import argparse
import math
import multiprocessing
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from importlib.metadata import version
from pathlib import Path
from typing import Any

from ocp_sdk import ConstraintOffer, Offer, Proposal, Server, Servers, SolveTask
from ocp_sdk.extensions import ServerExtension

from ocp_server_routing_vehicles import ortools_routing
from ocp_server_routing_vehicles.ortools_routing import enums_pb2

PACKAGE = Path(__file__).parent / "routing.vehicles" / "0.3.0"
EARLIER = Path(__file__).parent / "routing.vehicles" / "0.2.0"
"""Also served, for clients still on it. 0.3.0 is 0.2.0 built from a base and parts pinned by a lock; its page lists
the few requests it answers differently. Ranked selections need 0.3.0: 0.2.0, written whole, has the weighted sum
only."""
EVERY_HARDNESS = ("hard", "soft")
FIRST_SOLUTION = "PATH_CHEAPEST_ARC"
METAHEURISTICS = ["GUIDED_LOCAL_SEARCH", "GREEDY_DESCENT"]
Search = enums_pb2.RoutingSearchStatus
TIMED_OUT = (Search.ROUTING_FAIL_TIMEOUT, Search.ROUTING_PARTIAL_SUCCESS_LOCAL_OPTIMUM_NOT_REACHED)
NO_TIMES_ORIGIN = datetime(2000, 1, 1, tzinfo=UTC)  # no time in the input: a plan may start at any date-time
MAX_DECIMALS = 6  # loads are scaled by 10**k, k at most this
COST_RESOLUTION = 10**6  # the largest per-unit cost coefficient, after scaling
COST_CEILING = 2**60  # every cost the model can add up stays below this
TERMS = {
    "distance": "minimize_total_distance",
    "duration": "minimize_total_duration",
    "vehicle": "minimize_vehicles_used",
}


def stop_margin_ms(time_limit_ms: int) -> float:
    """How long before the time limit the search is told to stop: a tenth of the limit, at least 200 ms but never more
    than half the limit, at most 2 s. In a container held to one CPU (Docker's --cpus) and busy with eight other
    searches, every process of it was frozen for most of each 100 ms period, and a 1 s search stopped 90 ms after
    OR-Tools' own limit: 100 ms of room was not enough. Limits of 2 s and more keep the SDK's margin."""
    return min(time_limit_ms / 2, 2000.0, max(200.0, time_limit_ms / 10))


OFFER = Offer(
    server_info={"name": "ocp-server-routing-vehicles", "version": "0.1.0"},
    solver_info={"name": "OR-Tools routing", "version": version("ortools")},
    objectives=["minimize_total_distance", "minimize_total_duration", "minimize_vehicles_used"],
    constraints=[
        ConstraintOffer("weight_capacity", EVERY_HARDNESS),
        ConstraintOffer("volume_capacity", EVERY_HARDNESS),
        ConstraintOffer("time_windows", EVERY_HARDNESS),
        ConstraintOffer("shifts", EVERY_HARDNESS),
        ConstraintOffer("all_visits_assigned", EVERY_HARDNESS),
    ],
    # Distance in kilometres plus van time in minutes: an hour on the road weighs as much as 60 km. With distance
    # alone, vans wait at time windows for hours to save a few hundred metres (see the README).
    suggested_selection={
        "objectives": [
            {"id": "minimize_total_distance", "weight": 1, "parameters": {"scale": 1000}},
            {"id": "minimize_total_duration", "weight": 1, "parameters": {"scale": 60}},
        ],
        "constraints": [
            {"id": "weight_capacity", "hardness": "hard"},
            {"id": "time_windows", "hardness": "hard"},
            {"id": "shifts", "hardness": "hard"},
            {"id": "all_visits_assigned", "hardness": "hard"},
        ],
    },
    solve_parameters_schema={
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "firstSolutionStrategy": {
                "description": "How OR-Tools builds its first plan (FirstSolutionStrategy).",
                "const": FIRST_SOLUTION,
            },
            "localSearchMetaheuristic": {
                "description": "How OR-Tools improves the plan (LocalSearchMetaheuristic). GUIDED_LOCAL_SEARCH "
                "keeps searching until the time limit; GREEDY_DESCENT stops at the first local optimum.",
                "enum": METAHEURISTICS,
                "default": METAHEURISTICS[0],
            },
        },
        "additionalProperties": False,
    },
    budget={"minTimeLimitMs": 100, "maxTimeLimitMs": 300000},
    repeatable=True,  # OR-Tools routing searches in one thread: a search that ends before its limit repeats
    # Ranked selections, searched by weights (see `Model.costs`); never claimed optimal, so no certificate kind.
    lexicographic=True,
    job_support="optional",
    stop_margin_ms=stop_margin_ms,
    limitations=[
        "OR-Tools routing is a local search: plans are never claimed optimal, and no infeasibility is ever proven",
        "The search works on an integer stand-in for the combined objective: every term is multiplied by one "
        "common factor and rounded, per arc for distance and per second, vehicle, load unit or visit "
        "for the others; a term below a millionth of the largest may round to nothing",
        "A ranked selection is searched as one integer cost: each rank's terms have a common factor of their own, "
        "and are multiplied so that one step of a rank outweighs everything every later rank can add. The factors "
        "are made coarser until the largest cost fits in the model, so a later rank's small terms may round to "
        "nothing. Resolutions are not modelled: the search prefers a lower value at an earlier rank even within "
        "one of its resolution's steps, where the definition ranks plans by the later ranks",
        "Weights and volumes are scaled to integers, exactly when they have at most 6 decimal places; otherwise "
        "demands are rounded up and capacities down, so a hard capacity kept in the model is kept in the plan",
        "Times are whole seconds; a time window or shift bound with fractional seconds is rounded inward",
        "A hard all_visits_assigned is modelled as a very large cost per unassigned visit, so a plan is returned "
        "even when not every visit fits; the result then shows the constraint broken",
        "A visit with a preassigned vehicle is always served by it; when no plan does so within the hard "
        "constraints selected, no plan is returned",
        "Each route's stops are moved as late as the next stop and their time windows allow, and the route leaves "
        "the depot as late as its first stop allows; the stops' order and the route's return do not change",
        "With GUIDED_LOCAL_SEARCH the search ends at the time limit, so the plan can differ from run to run",
        "A cancelled job stops at the next plan the search finds, not at once",
    ],
)


def rank_of(item: dict[str, Any]) -> int:
    """The rank of an applied objective or soft instance: its own in a ranked selection, and 1 for every term of a
    weighted sum."""
    return item.get("rank", 1)


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("z", "Z"))


def _text(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _decimal(value: float) -> Fraction:
    """A JSON number as the decimal it was written as: 0.2 is 1/5, not the nearest binary fraction."""
    return Fraction(repr(value))


def _scale_for(values: list[float]) -> int:
    """10**k for the smallest k (at most MAX_DECIMALS) that makes every value a whole number."""
    for k in range(MAX_DECIMALS + 1):
        if all((_decimal(v) * 10**k).denominator == 1 for v in values):
            return 10**k
    return 10**MAX_DECIMALS


class Model:
    """One request as an OR-Tools routing model. Node 0 is the depot, node i the (i-1)th visit."""

    def __init__(self, task: SolveTask) -> None:
        problem = task.input
        self.task = task
        self.visits = problem["visits"]
        self.vehicles = problem["vehicles"]
        index = {node: i for i, node in enumerate(problem["matrix"]["nodes"])}
        self.nodes = [index[problem["depot"]]] + [index[v["id"]] for v in self.visits]
        self.distances, self.durations = problem["matrix"]["distances"], problem["matrix"]["durations"]
        self.service = [0] + [v.get("serviceTime", 0) for v in self.visits]
        self.objective = {o["id"]: o["weight"] / o["parameters"].get("scale", 1) for o in task.objectives}
        self.selected = {c["id"]: c for c in task.constraints}
        # Each selected objective's and constraint instance's rank: its own in a ranked selection, else 1.
        self.ranks = {item["id"]: rank_of(item) for item in (*task.objectives, *task.constraints)}
        self._times()

    # -- data in the model's units ----------------------------------------------------------------------------

    def distance(self, a: int, b: int) -> float:
        return self.distances[self.nodes[a]][self.nodes[b]]

    def travel(self, a: int, b: int) -> int:
        return self.durations[self.nodes[a]][self.nodes[b]]

    def _times(self) -> None:
        """Whole seconds from an origin early enough that no route needs to leave before it."""
        named = [_when(v["shift"][k]) for v in self.vehicles if "shift" in v for k in ("start", "end")]
        named += [_when(v["timeWindow"][k]) for v in self.visits if "timeWindow" in v for k in ("start", "end")]
        n = len(self.nodes)
        # Any route reaches any stop within this many seconds of leaving: every service and the longest leg out
        # of every node.
        lead = sum(self.service) + sum(max(self.travel(a, b) for b in range(n)) for a in range(n))
        earliest = min(named, default=NO_TIMES_ORIGIN).replace(microsecond=0)
        latest = max(named, default=NO_TIMES_ORIGIN)
        self.origin = earliest - timedelta(seconds=lead)
        self.horizon = math.ceil((latest - self.origin).total_seconds()) + lead + 1

    def seconds(self, text: str, rounding: Any) -> int:
        return int(rounding((_when(text) - self.origin).total_seconds()))

    def moment(self, seconds: int) -> str:
        return _text(self.origin + timedelta(seconds=seconds))

    def window(self, i: int) -> tuple[int, int] | None:
        """The service starts a visit's time window allows: start at or after its start, end at or before its end."""
        window = self.visits[i - 1].get("timeWindow")
        if window is None:
            return None
        return self.seconds(window["start"], math.ceil), self.seconds(window["end"], math.floor) - self.service[i]

    def allowed(self, i: int) -> list[int]:
        """The vehicles the definition's rules let serve a visit: required skills, preassigned vehicle."""
        visit = self.visits[i - 1]
        needed = set(visit.get("requiredSkills", []))
        return [
            v
            for v, vehicle in enumerate(self.vehicles)
            if needed <= set(vehicle.get("skills", []))
            and visit.get("preassignedVehicle", vehicle["id"]) == vehicle["id"]
        ]

    # -- the integer cost -------------------------------------------------------------------------------------

    def _rates(self) -> dict[str, float]:
        """Cost per model unit of every selected term, before the common factor."""
        rates = {
            "distance": self.objective.get("minimize_total_distance", 0),
            "duration": self.objective.get("minimize_total_duration", 0),
            "vehicle": self.objective.get("minimize_vehicles_used", 0),
        }
        for cid in ("time_windows", "shifts", "weight_capacity", "volume_capacity"):
            chosen = self.selected.get(cid)
            if chosen and chosen["hardness"] == "soft":
                rates[cid] = chosen["weight"] / self.load_scale.get(cid, 1)
        return rates

    def costs(self) -> None:
        """Integer coefficients. Each rank's terms get one common factor, chosen so the rank's largest rate has
        COST_RESOLUTION steps; each rank's costs are then multiplied so that one step of it outweighs the largest
        total every later rank can reach. With a weighted sum there is one rank. Every factor is divided by the same
        amount, so that the largest total falls about 1024 times each time, until the largest total cost the model
        can reach stays below COST_CEILING."""
        rates = self._rates()
        unassigned = self.selected.get("all_visits_assigned")
        soft_unassigned = unassigned is not None and unassigned["hardness"] == "soft"
        rank = {term: self.ranks.get(TERMS.get(term, term), 1) for term in [*rates, "all_visits_assigned"]}
        used = {rank[term] for term, rate in rates.items() if rate > 0}
        used = sorted(used | ({rank["all_visits_assigned"]} if soft_unassigned else set())) or [1]
        factors = {}
        for r in used:
            largest = max((rate for term, rate in rates.items() if rank[term] == r), default=0)
            factors[r] = COST_RESOLUTION / largest if largest > 0 else 1.0
        n = len(self.visits)
        while True:
            parts = {
                r: self._rank_costs(
                    {term: rate if rank[term] == r else 0 for term, rate in rates.items()},
                    unassigned["weight"] if soft_unassigned and rank["all_visits_assigned"] == r else 0,
                    factors[r],
                )
                for r in used
            }
            multiplier, total = {}, 0
            for r in reversed(used):  # one step of a rank costs more than every later rank's largest total
                multiplier[r] = total + 1
                total += multiplier[r] * parts[r]["bound"]
            # A hard all_visits_assigned: leaving a visit out costs more than any plan's other costs together.
            self.big = total + 1
            if (n + 1) * self.big < COST_CEILING or min(factors.values()) < 1e-12:
                break
            factors = {r: factor / 1024 ** (1 / len(used)) for r, factor in factors.items()}
        # Each rank, lowest first, with what one step of it costs and the most its terms can add, in steps.
        self.priority = [(r, multiplier[r], parts[r]["bound"]) for r in used]
        self.cost = {term: sum(parts[r]["cost"][term] * m for r, m in multiplier.items()) for term in rates}
        distance = rank["distance"] if rank["distance"] in parts else used[0]
        self.arc = [[c * multiplier[distance] for c in row] for row in parts[distance]["arc"]]
        self.drop = [sum(parts[r]["drop"][i] * m for r, m in multiplier.items()) for i in range(n + 1)]
        if unassigned is not None and not soft_unassigned:
            self.drop = [0] + [self.big] * n

    def _rank_costs(self, rates: dict[str, float], unassigned_weight: float, factor: float) -> dict[str, Any]:
        """One rank's integer costs at its factor (rates of terms at other ranks are 0), and the largest total they
        can reach in any plan."""
        cost = {term: round(rate * factor) for term, rate in rates.items()}
        arc = [
            [round(rates["distance"] * factor * self.distance(a, b)) for b in range(len(self.nodes))]
            for a in range(len(self.nodes))
        ]
        drop = [0] + [round(unassigned_weight * v.get("unassignedPenalty", 0) * factor) for v in self.visits]
        nv, n = len(self.vehicles), len(self.visits)
        loads = {cid: sum(self.demand[cid]) for cid in self.demand}
        bound = (
            sum(max(row) for row in arc[1:])
            + nv * max(arc[0])
            + nv * (cost["duration"] * self.horizon + cost["vehicle"])
            + cost.get("time_windows", 0) * self.horizon * n
            + cost.get("shifts", 0) * self.horizon * 2 * nv
            + sum(cost.get(cid, 0) * loads[cid] * nv for cid in loads)
            + sum(drop)
        )
        return {"cost": cost, "arc": arc, "drop": drop, "bound": bound}

    # -- the OR-Tools model -----------------------------------------------------------------------------------

    def build(self) -> str | None:
        """Build the routing model; a reason when no plan can keep the rules, else None."""
        self.demand: dict[str, list[int]] = {}
        self.load_scale: dict[str, int] = {}
        self.capacity: dict[str, list[int]] = {}
        for cid, dimension in (("weight_capacity", "weight"), ("volume_capacity", "volume")):
            if cid in self.selected:
                demands = [v["demand"][dimension] for v in self.visits]
                capacities = [v["capacity"][dimension] for v in self.vehicles]
                scale = _scale_for(demands + capacities)
                self.load_scale[cid] = scale
                self.demand[cid] = [0] + [math.ceil(_decimal(d) * scale) for d in demands]
                # A capacity above the total demand never binds; capping it keeps the numbers in OR-Tools' range.
                total = sum(self.demand[cid])
                self.capacity[cid] = [min(math.floor(_decimal(c) * scale), total) for c in capacities]
        self.costs()

        n = len(self.nodes)
        self.manager = ortools_routing.IndexManager(n, len(self.vehicles), 0)
        self.routing = routing = ortools_routing.Model(self.manager)
        # Every cost and transit is a matrix or vector by node, read in C++. A Python callback runs for every arc
        # the search looks at: on OR-Tools 9.15, RC101 at 10 s ended 8.0% above the best known with callbacks and
        # 3.9% with matrices.
        arc = routing.register_transit_matrix(self.arc)
        routing.set_arc_cost_evaluator_of_all_vehicles(arc)
        if self.cost["vehicle"]:
            routing.set_fixed_cost_of_all_vehicles(self.cost["vehicle"])

        step = routing.register_transit_matrix(
            [[self.service[a] + self.travel(a, b) for b in range(n)] for a in range(n)]
        )
        routing.add_dimension(step, self.horizon, self.horizon, False, "time")
        self.time = routing.get_dimension_or_die("time")
        if self.cost["duration"]:
            self.time.set_span_cost_coefficient_for_all_vehicles(self.cost["duration"])

        for cid, demand in self.demand.items():
            load = routing.register_unary_transit_vector(demand)
            if self.selected[cid]["hardness"] == "hard":
                routing.add_dimension_with_vehicle_capacity(load, 0, self.capacity[cid], True, cid)
            else:
                routing.add_dimension(load, 0, sum(demand), True, cid)
                dimension = routing.get_dimension_or_die(cid)
                for v, capacity in enumerate(self.capacity[cid]):
                    dimension.set_cumul_var_soft_upper_bound(routing.end(v), capacity, self.cost[cid])

        windows = self.selected.get("time_windows")
        for i in range(1, n):
            index = self.manager.node_to_index(i)
            visit = self.visits[i - 1]
            allowed = self.allowed(i)
            window = self.window(i) if windows else None
            unservable = not allowed or (window is not None and windows["hardness"] == "hard" and window[1] < window[0])
            if "preassignedVehicle" in visit:  # the rule: served, and by that vehicle; no disjunction
                if unservable:
                    return f"Visit {visit['id']} cannot be served by its preassigned vehicle under the hard constraints"
            else:
                routing.add_disjunction([index], self.drop[i])
                if unservable:
                    routing.active_var(index).set_max(0)
                    continue
            routing.set_allowed_vehicles_for_index(allowed, index)
            if window is None:
                continue
            cumul = self.time.cumul_var(index)
            if windows["hardness"] == "hard":
                cumul.set_range(*window)
            else:
                self.time.set_cumul_var_soft_lower_bound(index, window[0], self.cost["time_windows"])
                self.time.set_cumul_var_soft_upper_bound(index, max(window[1], 0), self.cost["time_windows"])

        shifts = self.selected.get("shifts")
        for v, vehicle in enumerate(self.vehicles):
            shift = vehicle.get("shift")
            if not (shifts and shift):
                continue
            start, end = self.seconds(shift["start"], math.ceil), self.seconds(shift["end"], math.floor)
            if shifts["hardness"] == "hard":
                self.time.cumul_var(routing.start(v)).set_min(start)
                self.time.cumul_var(routing.end(v)).set_max(end)
            else:
                self.time.set_cumul_var_soft_lower_bound(routing.start(v), start, self.cost["shifts"])
                self.time.set_cumul_var_soft_upper_bound(routing.end(v), end, self.cost["shifts"])
        for v in range(len(self.vehicles)):
            routing.add_variable_minimized_by_finalizer(self.time.cumul_var(routing.end(v)))
        # Read for every plan reported during the search: fetched once.
        self.next_vars = [routing.next_var(index) for index in range(routing.size())]
        self.cumul_vars = [self.time.cumul_var(index) for index in range(routing.size() + len(self.vehicles))]
        return None

    def latest(self, i: int, start: int) -> int:
        """The latest a visit's service may start without ending after its time window, or `start` if later."""
        window = self.window(i)
        return start if window is None else max(start, window[1])

    def routes(self, solution: Any) -> list[dict[str, Any]]:
        """The plan in the definition's form. Each route keeps its stops' order and its last stop's time; every
        earlier stop moves as late as the next stop and its own time window allow, and the route leaves as late as
        its first stop allows. No stop moves earlier and none past its window's end, so distance, load, windows and
        the return are as the model has them, and the route's duration can only shrink: a van waits at the depot,
        not between stops."""
        routes = []
        for v, vehicle in enumerate(self.vehicles):
            index = self.routing.start(v)
            departure = solution.value(self.cumul_vars[index])
            visits, starts = [], []
            index = solution.value(self.next_vars[index])
            while not self.routing.is_end(index):
                visits.append(self.manager.index_to_node(index))
                starts.append(solution.value(self.cumul_vars[index]))
                index = solution.value(self.next_vars[index])
            if not visits:
                continue
            for k in range(len(visits) - 2, -1, -1):
                i, after = visits[k], visits[k + 1]
                starts[k] = min(starts[k + 1] - self.service[i] - self.travel(i, after), self.latest(i, starts[k]))
            departure = max(departure, starts[0] - self.travel(0, visits[0]))
            stops = [
                {"visit": self.visits[i - 1]["id"], "start": self.moment(start)}
                for i, start in zip(visits, starts, strict=True)
            ]
            routes.append({"vehicle": vehicle["id"], "departure": self.moment(departure), "stops": stops})
        return routes


class Current:
    """The plan OR-Tools is at, inside a solution callback, read as a final solution is. The routes are fixed there;
    a time is not until the search ends, so each stop takes the earliest time the time dimension allows."""

    @staticmethod
    def value(variable: Any) -> int:
        return variable.value() if variable.bound() else variable.min()


# OR-Tools 9.15's routing binding holds Python's global interpreter lock through the whole search and lets it go
# only inside a solution callback. Searches running as threads of one process then take turns at each other's
# callbacks: under load a 1 s solve stopped up to 115 ms after OR-Tools' own limit, and past the time limit itself,
# while it waited for the lock. So each search runs in a process of its own (forked from a server that has already
# loaded OR-Tools, where the platform can), and this process only waits for it and relays what it reports.
SEARCHES = multiprocessing.get_context(
    "forkserver" if "forkserver" in multiprocessing.get_all_start_methods() else "spawn"
)
if SEARCHES.get_start_method() == "forkserver":
    SEARCHES.set_forkserver_preload(["ocp_server_routing_vehicles.server"])
POLL_S = 0.05  # how often a waiting solve looks for a cancellation request


def _search(pipe: Any, request: dict[str, Any], observed: bool, cancelled: Any) -> None:
    """In a search process: build the model, wait for the time left, search, and send back what is found. Messages:
    ("built", reason or None), ("plan", routes) for each better plan when observed, ("ended",), then ("done", routes
    or None, OR-Tools' status)."""
    task = SolveTask(**request, deadline=math.inf)
    model = Model(task)
    reason = model.build()
    pipe.send(("built", reason))
    if reason:
        return
    left_ms = pipe.recv()  # the solving process started the search's clock and says how long it may run
    routing = model.routing
    parameters = ortools_routing.default_routing_search_parameters()
    parameters.first_solution_strategy = getattr(enums_pb2.FirstSolutionStrategy, FIRST_SOLUTION)
    metaheuristic = task.solve_parameters["localSearchMetaheuristic"]
    parameters.local_search_metaheuristic = getattr(enums_pb2.LocalSearchMetaheuristic, metaheuristic)
    solver = ortools_routing.solver(routing)
    deadline = time.monotonic() + left_ms / 1000
    best = [math.inf]

    # Stops the search at a plan found once the time is up, should OR-Tools' own limit come later, or once the job is
    # cancelled: OR-Tools 10's Python binding has no CancelSearch, and finish_current_search() takes effect only from
    # a solution callback.
    def found() -> None:
        if cancelled.is_set() or time.monotonic() >= deadline:
            solver.finish_current_search()
            return
        if observed:  # each plan OR-Tools finds that lowers its cost is reported as it is found
            cost = routing.cost_var().value()
            if cost < best[0]:
                best[0] = cost
                pipe.send(("plan", model.routes(Current())))

    routing.add_at_solution_callback(found)
    solution: Any = None
    status = Search.ROUTING_NOT_SOLVED
    if left_ms > 0 and not cancelled.is_set():
        parameters.time_limit.FromMilliseconds(left_ms)
        solution = routing.solve_with_parameters(parameters)
        status = routing.status()
    pipe.send(("ended",))
    pipe.send(("done", model.routes(solution) if solution is not None else None, int(status)))


def solve(task: SolveTask) -> Proposal:
    if not task.input["visits"] or not task.input["vehicles"]:
        return Proposal(solution={"routes": []}, termination="completed")
    # One search for the whole time limit: guided local search keeps its penalties only within a search, so
    # restarting it from the best plan (as slices did) lost quality. The search process gets the time left with the
    # SDK's stop margin held back, so that it ends before the time limit.
    pipe, end = SEARCHES.Pipe()
    cancelled = SEARCHES.Event()
    request = {
        "input": task.input,
        "objectives": task.objectives,
        "constraints": task.constraints,
        "solve_parameters": task.solve_parameters,
        "time_limit_ms": task.time_limit_ms,
    }
    process = SEARCHES.Process(target=_search, args=(end, request, task.observed, cancelled), daemon=True)
    process.start()
    end.close()
    try:
        while True:
            while not pipe.poll(POLL_S):
                if task.stop_requested():
                    cancelled.set()
                if not process.is_alive() and not pipe.poll():
                    raise RuntimeError(f"the search process ended with exit code {process.exitcode}")
            message = pipe.recv()
            if message[0] == "built":
                if message[1]:
                    return Proposal(solution=None, termination="completed", notes=[message[1]])
                task.start_search()  # the model is built; the time limit counts from here
                pipe.send(0 if task.should_stop() else int(task.time_left_s() * 1000))
            elif message[0] == "plan":
                task.report_plan({"routes": message[1]})
            elif message[0] == "ended":
                task.end_search()
            else:
                routes, status = message[1], message[2]
                break
    finally:
        cancelled.set()
        pipe.close()
        process.join(5)
        if process.is_alive():
            process.kill()
            process.join()

    if task.stop_requested():
        termination = "cancelled"
    elif task.solve_parameters["localSearchMetaheuristic"] == "GUIDED_LOCAL_SEARCH" or task.should_stop():
        termination = "time_limit"  # guided local search only ever stops at the limit
    elif status in TIMED_OUT:
        termination = "time_limit"
    else:
        termination = "completed"
    if routes is None:
        return Proposal(
            solution=None,
            termination=termination,
            notes=["OR-Tools found no plan that serves every preassigned visit within the hard constraints"],
        )
    # Never a claim: OR-Tools routing proves neither optimality nor infeasibility.
    return Proposal(solution={"routes": routes}, termination=termination)


# 0.2.0 is written whole and offers the weighted sum only: ranked selections are 0.3.0's.
EARLIER_OFFER = replace(OFFER, lexicographic=False)


def make_server(extensions: list[ServerExtension] | tuple[ServerExtension, ...] = ()) -> Servers:
    """The server, serving 0.3.0 and 0.2.0; `extensions` are the extensions it supports, none by default."""
    return Servers([Server(PACKAGE, OFFER, solve, extensions), Server(EARLIER, EARLIER_OFFER, solve, extensions)])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="An OCP server for routing.vehicles 0.3.0 and 0.2.0, on OR-Tools routing"
    )
    parser.add_argument("--http", type=int, metavar="PORT", help="serve HTTP on 127.0.0.1:PORT")
    parser.add_argument("--mcp", action="store_true", help="serve MCP over stdio")
    parser.add_argument(
        "--mcp-http",
        type=int,
        metavar="PORT",
        help="serve MCP over Streamable HTTP on 127.0.0.1:PORT at /mcp; with --http, both from one process",
    )
    parser.add_argument(
        "--mcp-allowed-host",
        action="append",
        default=[],
        metavar="HOST",
        help="with --mcp-http: a Host it accepts besides loopback, such as the public name a reverse proxy keeps "
        "(ocp.example.org, or ocp.example.org:* for any port); may repeat",
    )
    parser.add_argument(
        "--mcp-allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="with --mcp-http: a browser Origin it accepts (none by default); may repeat",
    )
    args = parser.parse_args()
    if args.mcp == (args.http is not None or args.mcp_http is not None):
        parser.error("give --mcp, or --http PORT and/or --mcp-http PORT")
    if (args.mcp_allowed_host or args.mcp_allowed_origin) and args.mcp_http is None:
        parser.error("--mcp-allowed-host and --mcp-allowed-origin go with --mcp-http")
    server = make_server()
    if args.mcp:
        from ocp_sdk.mcp_binding import serve_mcp

        serve_mcp(server)
    elif args.mcp_http is not None:
        from ocp_sdk.http_binding import start_http
        from ocp_sdk.mcp_binding import serve_mcp_http

        if args.http is not None:  # the HTTP binding in the background, on its own port, the same server
            start_http(server, args.http)
        serve_mcp_http(
            server, args.mcp_http, allowed_hosts=args.mcp_allowed_host, allowed_origins=args.mcp_allowed_origin
        )
    else:
        from ocp_sdk.http_binding import serve_http

        serve_http(server, args.http)


if __name__ == "__main__":
    main()
