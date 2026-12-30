"""An OCP reference server for scheduling.shifts 0.3.0 (and 0.2.0), solved with OR-Tools CP-SAT.

A server author writes two things (see the Python SDK's README): the `Offer`, which says what the server
offers, and a solver, which turns one valid request into a proposed plan. The SDK checks every request,
runs the definition's reference evaluator on the plan, decides the status and fills in everything else.

The solver states the definition exactly as a CP-SAT model: one Boolean per employee, date and shift type;
every rule and every selected hard constraint as a constraint; every selected objective and soft penalty in
the objective. All durations are whole minutes, so the constraints need no rounding. The objective is made
integer by multiplying it by the least common denominator of its coefficients, read as the decimal numbers
the client sent; only when that integer would be too large for the solver is it rounded, and then the
server claims no optimum (see `LIMITATIONS`).

A ranked selection (combined `lexicographic`) is solved in stages, one per rank used, lowest first: each stage
minimizes its rank's item, each objective rounded down to its resolution by an integer bucket variable, and the
next stage keeps every earlier item at most at the value found. The proof is then CP-SAT's, rank by rank.

    uv run ocp-server-scheduling-shifts --http 8000   # HTTP on 127.0.0.1:8000
    uv run ocp-server-scheduling-shifts --mcp         # MCP over stdio
"""

from __future__ import annotations

import argparse
import datetime
import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import ortools
from ocp_sdk import ConstraintOffer, Offer, Proposal, Server, Servers, SolveTask
from ocp_sdk.extensions import ServerExtension
from ortools.sat.python import cp_model

PACKAGE = Path(__file__).parent / "scheduling.shifts" / "0.3.0"
EARLIER = Path(__file__).parent / "scheduling.shifts" / "0.2.0"
"""Also served, for clients still on it. 0.3.0 is 0.2.0 built from a base and parts pinned by a lock; its page lists
the few requests it answers differently. Ranked selections need 0.3.0: 0.2.0, written whole, has the weighted sum
only."""
EVERY_HARDNESS = ("hard", "soft")
DAY = 1440  # minutes
NUM_WORKERS = 8
RANDOM_SEED = 0
# The largest integer objective the solver gets exactly: its values and bound pass through a double.
EXACT_LIMIT = 2**53

LIMITATIONS = [
    "The objective is made integer by multiplying it by the least common denominator of its coefficients, "
    "each number read as the decimal the request gives; when that integer could exceed 2^53, the objective "
    "is rounded instead, and the result then carries no optimality claim and no bound",
    f"CP-SAT searches with {NUM_WORKERS} workers in parallel, so runs are not repeatable: two runs can return "
    "different plans, of the same value when both prove optimality",
    "When the search proves that no plan keeps every rule and hard constraint, the result has no plan; the "
    "server does not return a best plan that breaks a hard constraint. Select constraints soft to get one",
    "The time limit counts from when the model is built; CP-SAT is given it less the SDK's stop margin (a tenth "
    "of the limit, at least 100 ms but at most half of it, at most 2 s), because it treats its own limit as a "
    "target and was seen to overrun it by a few milliseconds",
    "A ranked selection is solved in stages, one per rank used, lowest first, each given an equal share of the time "
    "left; a stage keeps every earlier rank at most at the value the stage before found. It is optimal only when "
    "every stage is proved optimal; otherwise the bound lists each stage's bound, as far as the stages ran",
    "A ranked objective is rounded down to its resolution read as the decimal the request gives, exactly; the "
    "specification's rule also counts a value within 1e-9 of a bucket's edge below it as on it, which CP-SAT then "
    "counts in the bucket below, never above. Where the plan returned has such a value, which takes costs of about "
    "1e5 or more with cents, the result is feasible, its bound list stops at that rank, and a limitation says so",
]

OFFER = Offer(
    server_info={"name": "ocp-server-scheduling-shifts", "version": "0.1.0"},
    solver_info={"name": "OR-Tools CP-SAT", "version": ortools.__version__},
    objectives=["minimize_labor_cost", "minimize_workload_spread"],
    constraints=[
        ConstraintOffer("coverage", EVERY_HARDNESS),
        ConstraintOffer("min_rest", EVERY_HARDNESS, multiple_instances=True),
        ConstraintOffer("max_consecutive_working_days", EVERY_HARDNESS, multiple_instances=True),
        ConstraintOffer("max_shifts_per_week", EVERY_HARDNESS, multiple_instances=True),
        ConstraintOffer("honor_requests", EVERY_HARDNESS),
    ],
    suggested_selection={
        "objectives": [
            {"id": "minimize_labor_cost", "weight": 1, "parameters": {"scale": 1000}},
            # An hour of difference between the busiest and the least busy employee weighs a hundredth of 1000 in
            # cost: enough to share shifts evenly, not enough to pay for shifts nobody needs to make hours equal.
            {"id": "minimize_workload_spread", "weight": 1, "parameters": {"scale": 10}},
        ],
        "constraints": [
            {"id": "coverage", "instanceId": "coverage", "hardness": "hard", "parameters": {}},
            {"id": "min_rest", "instanceId": "min_rest", "hardness": "hard", "parameters": {"minutes": 660}},
            {
                "id": "max_consecutive_working_days",
                "instanceId": "max_consecutive_working_days",
                "hardness": "hard",
                "parameters": {"days": 5},
            },
            {
                "id": "max_shifts_per_week",
                "instanceId": "max_shifts_per_week",
                "hardness": "hard",
                "parameters": {"shifts": 5},
            },
            {
                "id": "honor_requests",
                "instanceId": "honor_requests",
                "hardness": "soft",
                "weight": 10,
                "parameters": {},
            },
        ],
    },
    budget={"minTimeLimitMs": 100, "maxTimeLimitMs": 300000},
    # Fixed CP-SAT settings that can change the plan, declared so that a result says what produced it.
    solve_parameters_schema={
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "numWorkers": {"const": NUM_WORKERS, "description": "CP-SAT's num_workers"},
            "randomSeed": {
                "type": "integer",
                "minimum": 0,
                "maximum": 2147483647,
                "default": RANDOM_SEED,
                "description": "CP-SAT's random_seed: a different seed makes the workers choose differently",
            },
        },
    },
    job_support="optional",
    # CP-SAT with several workers can return a different plan of the same value even when it proves optimality.
    repeatable=False,
    # Ranked selections, solved in stages (see `solve`); every proof is CP-SAT's report, so no certificate kind.
    lexicographic=True,
    limitations=LIMITATIONS,
)


def number(value: int | float) -> Fraction:
    """A JSON number as the decimal it was written as (22.4 is 112/5, not the nearest double)."""
    return Fraction(repr(value)) if isinstance(value, float) else Fraction(value)


EDGE = Fraction(1, 10**9)
METRICS = {"minimize_labor_cost": "labor_cost", "minimize_workload_spread": "workload_spread"}


def bucket(value: float, resolution: int | float) -> int:
    """The rule's bucket of a value, in exact arithmetic as the reference Evaluator counts it (solve.mdx, "Ranked
    objectives"): floor(value / step), the step the resolution's nearest double, and a value within
    1e-9 * max(|e|, step) of the nearest edge e counting as on it. The model's floor with the decimal step is never
    above it (see Model._bucket)."""
    v, step = Fraction(value), Fraction(float(resolution))
    nearest = math.floor(v / step + Fraction(1, 2))
    if abs(v - nearest * step) <= EDGE * max(abs(nearest * step), step):
        return nearest
    return math.floor(v / step)


def clock(text: str) -> int:
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


@dataclass
class Shift:
    """A shift that is or may be worked: its date as an index from the horizon's start (negative in history)."""

    date: int
    kind: str
    start: int  # minutes from the horizon's start
    end: int
    literal: Any = None  # the model's Boolean; None for a shift in history, which is always worked


def rank_of(item: dict[str, Any]) -> int:
    """The rank of an applied objective or soft instance: its own in a ranked selection, and 1 for every term of a
    weighted sum, which is then the one stage."""
    return item.get("rank", 1)


@dataclass
class Stage:
    """One rank's item of the combined objective as an integer expression for CP-SAT: `expr` is `multiplier` times
    the item (None when nothing at the rank can be other than 0), exact unless it had to be rounded."""

    rank: int
    expr: Any
    multiplier: int
    exact: bool


@dataclass
class Model:
    """The CP-SAT model of one request, and the combined objective as exact (coefficient, variable) terms, by rank:
    one rank for a weighted sum, one per rank used for a ranked selection (solve.mdx, "Ranked objectives")."""

    task: SolveTask
    model: cp_model.CpModel = field(default_factory=cp_model.CpModel)
    terms: dict[int, list[tuple[Fraction, Any]]] = field(default_factory=dict)
    # Each ranked objective with a resolution: its bucket variable, rank, metric and resolution.
    bucketed: list[tuple[Any, int, str, int | float]] = field(default_factory=list)

    def __post_init__(self) -> None:
        problem = self.task.input
        start = datetime.date.fromisoformat(problem["horizon"]["start"])
        end = datetime.date.fromisoformat(problem["horizon"]["end"])
        self.dates = [start + datetime.timedelta(days=n) for n in range((end - start).days + 1)]
        self.index = {d.isoformat(): n for n, d in enumerate(self.dates)}
        self.start_date = start
        self.kinds = {s["id"]: (clock(s["start"]), clock(s["end"])) for s in problem["shiftTypes"]}
        self.employees = [e["id"] for e in problem["employees"]]
        m = self.model
        # x[e][d][s]: employee e works shift type s on date d. work[e][d]: e works on d at all.
        self.x = {
            e: [{s: m.new_bool_var(f"x[{e},{d},{s}]") for s in self.kinds} for d in range(len(self.dates))]
            for e in self.employees
        }
        self.work = {e: [m.new_bool_var(f"work[{e},{d}]") for d in range(len(self.dates))] for e in self.employees}
        for e in self.employees:
            for d, shifts in enumerate(self.x[e]):
                m.add(sum(shifts.values()) == self.work[e][d])  # rule each_employee_each_date_once
        self.history = self._history()
        self._rules()
        self.ranks = sorted(
            {rank_of(o) for o in self.task.objectives}
            | {rank_of(c) for c in self.task.constraints if c["hardness"] == "soft"}
        ) or [1]
        for objective in self.task.objectives:
            self._objective(objective)
        for instance in self.task.constraints:
            getattr(self, f"_{instance['id']}")(instance)

    # --- Shifts in time ------------------------------------------------------------------------------

    def shift(self, date: int, kind: str, literal: Any = None) -> Shift:
        start, end = self.kinds[kind]
        length = end - start + (DAY if end <= start else 0)
        return Shift(date, kind, date * DAY + start, date * DAY + start + length, literal)

    def _history(self) -> dict[str, list[Shift]]:
        worked: dict[str, list[Shift]] = {e: [] for e in self.employees}
        for entry in self.task.input.get("history", []):
            if entry["shift"] is not None:
                date = (datetime.date.fromisoformat(entry["date"]) - self.start_date).days
                worked[entry["employee"]].append(self.shift(date, entry["shift"]))
        return {e: sorted(shifts, key=lambda s: s.start) for e, shifts in worked.items()}

    def successive(self, employee: str):
        """Every pair (earlier, later, dates between) where `later` is a shift in the horizon and `earlier` is
        the shift right before it whenever both are worked and the dates between are off: a shift in the
        horizon up to two dates earlier, or the last shift in history. A shift lasts at most 24 hours, so a
        shift three or more dates earlier ends more than 24 hours, the longest rest a constraint asks for,
        before `later` starts."""
        candidates = [self.shift(d, s, self.x[employee][d][s]) for d in range(len(self.dates)) for s in self.kinds]
        if self.history[employee]:
            candidates.append(self.history[employee][-1])
        for later in candidates:
            if later.literal is None:
                continue
            for earlier in candidates:
                if earlier.date < later.date and later.date - earlier.date <= 2:
                    between = [self.work[employee][d] for d in range(max(earlier.date + 1, 0), later.date)]
                    yield earlier, later, between

    @staticmethod
    def worked(*shifts: Shift) -> list[Any]:
        return [s.literal for s in shifts if s.literal is not None]

    # --- Rules -----------------------------------------------------------------------------------------

    def _rules(self) -> None:
        m = self.model
        for e in self.employees:  # no_overlapping_shifts: the next shift starts at or after this one ends
            for earlier, later, between in self.successive(e):
                if later.start < earlier.end:
                    m.add_bool_or([lit.Not() for lit in self.worked(earlier, later)] + between)
        for entry in self.task.input.get("fixed", []):  # fixed_assignments_held
            self.hold(entry["employee"], self.index[entry["date"]], entry["shift"])

    def hold(self, employee: str, date: int, kind: str | None) -> None:
        if kind is None:
            self.model.add(self.work[employee][date] == 0)
        else:
            self.model.add(self.x[employee][date][kind] == 1)

    # --- Objectives ------------------------------------------------------------------------------------

    def _objective(self, objective: dict[str, Any]) -> None:
        """The objective's term: its weight over its scale times its metric's value, or under `lexicographic` times
        that value rounded down to the objective's resolution (solve.mdx, "Ranked objectives")."""
        factor = number(objective["weight"]) / number(objective["parameters"].get("scale", 1))
        value = self._metric(objective["id"])
        step = number(objective.get("resolution", 0))
        terms = self.terms.setdefault(rank_of(objective), [])
        if step == 0:
            terms += [(factor * coef, var) for coef, var in value]
        else:
            k = self._bucket(value, step, objective["id"])
            terms.append((factor * step, k))
            self.bucketed.append((k, rank_of(objective), METRICS[objective["id"]], objective["resolution"]))

    def _metric(self, objective: str) -> list[tuple[Fraction, Any]]:
        """The value of an objective's metric as exact (coefficient, variable) terms."""
        minutes = {s: self.shift(0, s).end - self.shift(0, s).start for s in self.kinds}
        if objective == "minimize_labor_cost":
            costs = {e["id"]: number(e["hourlyCost"]) for e in self.task.input["employees"]}
            return [
                (costs[e] * minutes[s] / 60, lit)
                for e in self.employees
                for shifts in self.x[e]
                for s, lit in shifts.items()
            ]
        m, most = self.model, len(self.dates) * DAY  # minimize_workload_spread, in hours
        longest, shortest = m.new_int_var(0, most, "most_minutes"), m.new_int_var(0, most, "fewest_minutes")
        for e in self.employees:
            total = sum(minutes[s] * lit for shifts in self.x[e] for s, lit in shifts.items())
            m.add(longest >= total)
            m.add(shortest <= total)
        return [(Fraction(1, 60), longest), (Fraction(-1, 60), shortest)]

    def _bucket(self, value: list[tuple[Fraction, Any]], step: Fraction, name: str) -> Any:
        """An integer k = floor(value / step): step * k <= value < step * (k + 1), in integers once both sides are
        multiplied by the common denominator of the value's coefficients and the step."""
        denominator = math.lcm(step.denominator, *(coef.denominator for coef, _ in value))
        scaled = sum(int(coef * denominator) * var for coef, var in value)
        low = sum(coef * (_bounds(var)[0] if coef > 0 else _bounds(var)[1]) for coef, var in value)
        high = sum(coef * (_bounds(var)[1] if coef > 0 else _bounds(var)[0]) for coef, var in value)
        k = self.model.new_int_var(math.floor(low / step), math.floor(high / step), f"bucket[{name}]")
        width = int(step * denominator)
        self.model.add(width * k <= scaled)
        self.model.add(scaled <= width * k + width - 1)
        return k

    # --- Constraints: each adds hard constraints, or penalty terms when soft ---------------------------

    def penalty(self, instance: dict[str, Any], amount: int | Fraction, var: Any) -> None:
        self.terms.setdefault(rank_of(instance), []).append((number(instance["weight"]) * amount, var))

    def scope(self, instance: dict[str, Any]) -> list[str]:
        return instance["parameters"].get("employees") or self.employees

    def _coverage(self, c: dict[str, Any]) -> None:
        m, soft = self.model, c["hardness"] == "soft"
        for i, row in enumerate(self.task.input.get("coverage", [])):
            for text in row.get("dates", [d.isoformat() for d in self.dates]):
                on = sum(self.x[e][self.index[text]][row["shiftType"]] for e in self.employees)
                if not soft:
                    m.add(on >= row["min"])
                    if "max" in row:
                        m.add(on <= row["max"])
                    continue
                short = m.new_int_var(0, row["min"], f"short[{i},{text}]")
                m.add(short >= row["min"] - on)
                self.penalty(c, 1, short)
                if "max" in row:
                    over = m.new_int_var(0, len(self.employees), f"over[{i},{text}]")
                    m.add(over >= on - row["max"])
                    self.penalty(c, 1, over)

    def _min_rest(self, c: dict[str, Any]) -> None:
        m, minutes = self.model, c["parameters"]["minutes"]
        for e in self.scope(c):
            for earlier, later, between in self.successive(e):
                short = minutes - (later.start - earlier.end)
                if short <= 0 or later.start < earlier.end:  # overlapping pairs are already ruled out
                    continue
                clause = [lit.Not() for lit in self.worked(earlier, later)] + between
                if c["hardness"] == "hard":
                    m.add_bool_or(clause)
                else:
                    broken = m.new_bool_var(f"rest_short[{e},{later.date},{later.kind}]")
                    m.add_bool_or([*clause, broken])
                    self.penalty(c, short, broken)

    def _max_consecutive_working_days(self, c: dict[str, Any]) -> None:
        m, limit = self.model, c["parameters"]["days"]
        for e in self.scope(c):
            before = {s.date for s in self.history[e]}
            history_run = next(n for n in range(len(before) + 1) if -(n + 1) not in before)
            for t in range(len(self.dates)):
                # The window of limit + 1 dates that ends on t: all worked is a run over the limit.
                if any(d not in before for d in range(t - limit, 0)):
                    continue
                window = self.work[e][max(t - limit, 0) : t + 1]
                if c["hardness"] == "hard":
                    m.add(sum(window) <= len(window) - 1)
                else:
                    over = m.new_bool_var(f"run_over[{e},{t}]")
                    m.add(over >= sum(window) - (len(window) - 1))
                    self.penalty(c, 1, over)
            if c["hardness"] == "soft" and history_run > limit:
                # The dates of a run in history beyond the limit count when the run goes on into the horizon.
                self.penalty(c, history_run - limit, self.work[e][0])

    def _max_shifts_per_week(self, c: dict[str, Any]) -> None:
        m, limit = self.model, c["parameters"]["shifts"]
        for e in self.scope(c):
            for k in range(0, len(self.dates), 7):
                worked = sum(self.work[e][k : k + 7])
                if c["hardness"] == "hard":
                    m.add(worked <= limit)
                else:
                    over = m.new_int_var(0, 7, f"week_over[{e},{k}]")
                    m.add(over >= worked - limit)
                    self.penalty(c, 1, over)

    def _honor_requests(self, c: dict[str, Any]) -> None:
        m = self.model
        for k, r in enumerate(self.task.input.get("requests", [])):
            e, d = r["employee"], self.index[r["date"]]
            if c["hardness"] == "hard":
                self.hold(e, d, r["shift"])
                continue
            unmet = m.new_bool_var(f"unmet[{k}]")
            if r["shift"] is None:
                m.add(unmet >= self.work[e][d])
            else:
                m.add(unmet >= 1 - self.x[e][d][r["shift"]])
            self.penalty(c, number(r["weight"]), unmet)

    # --- The objective and the plan --------------------------------------------------------------------

    def stages(self) -> list[Stage]:
        """Each rank's item as an integer expression: multiplied by the least common denominator of its
        coefficients, or rounded when that integer could exceed 2^53."""
        stages = []
        for rank in self.ranks:
            terms = [(coef, var) for coef, var in self.terms.get(rank, []) if coef != 0]
            if not terms:
                stages.append(Stage(rank, None, 1, True))
                continue
            multiplier = math.lcm(*(coef.denominator for coef, _ in terms))
            largest = sum(abs(coef) * max(map(abs, _bounds(var))) for coef, var in terms)
            exact = largest * multiplier <= EXACT_LIMIT
            if not exact:
                multiplier = max(1, math.floor(EXACT_LIMIT / largest))
            stages.append(Stage(rank, sum(round(coef * multiplier) * var for coef, var in terms), multiplier, exact))
        return stages

    def counted_lower(self, plan: dict[str, Any], counts: list[int], last: int) -> tuple[int, str] | None:
        """The first stage, up to `last`, at whose rank the rule puts the plan's value of an objective a bucket higher
        than CP-SAT counted it (`counts`, one per bucketed objective), by the reference Evaluator's metrics, and a note
        saying so; None if there is none. CP-SAT's bounds of later ranks are not bounds by the rule (solve.mdx, "A
        solver's tolerance at an edge"). It measures the plan, which takes time: between stages, the search's."""
        if not any(rank <= self.ranks[last] for _, rank, _, _ in self.bucketed):
            return None
        metrics = {m["id"]: m["value"] for m in self.task.measure(plan)["metrics"] if "parameters" not in m}
        for n, rank in enumerate(self.ranks[: last + 1]):
            for (_, at, metric, resolution), count in zip(self.bucketed, counts, strict=True):
                value = metrics.get(metric)
                if at == rank and isinstance(value, (int, float)) and bucket(value, resolution) > count:
                    return n, (
                        f"CP-SAT counted {metric} {value} in bucket {count} of {resolution}, the rule in bucket "
                        f"{bucket(value, resolution)}, which counts a value within 1e-9 of an edge below it as on it. "
                        f"The bound list stops at rank {rank}, and the plan is not proven optimal."
                    )
        return None

    def plan(self, solver: cp_model.CpSolver) -> dict[str, Any]:
        schedule = []
        for e in self.employees:
            days = []
            for d, date in enumerate(self.dates):
                kind = next((s for s, lit in self.x[e][d].items() if solver.boolean_value(lit)), None)
                days.append({"date": date.isoformat(), "shift": kind})
            schedule.append({"employee": e, "days": days})
        return {"schedule": schedule}


def _bounds(var: Any) -> tuple[int, int]:
    domain = list(var.proto.domain)
    return domain[0], domain[-1]


class Found(cp_model.CpSolverSolutionCallback):
    """Reports each plan CP-SAT finds in a stage (each improves on the one before in that stage) with the bound proved
    by then, as `bound_of` gives it."""

    def __init__(self, task: SolveTask, built: Model, bound_of: Callable[[float], Any]) -> None:
        super().__init__()
        self.task, self.built, self.bound_of = task, built, bound_of

    def on_solution_callback(self) -> None:
        self.task.report_plan(self.built.plan(self), self.bound_of(self.best_objective_bound))


@dataclass
class Search:
    """What the stages found: the plan of the last stage that found one, and each stage's item and bound."""

    plan: dict[str, Any] | None = None
    counts: list[int] = field(default_factory=list)  # CP-SAT's bucket of each ranked objective, in the plan
    values: list[float] = field(default_factory=list)
    bounds: list[float] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    proved: bool = True
    infeasible: bool = False
    status: str = ""


def search(
    task: SolveTask, built: Model, stages: list[Stage], ranked: bool, exact: bool, cancelled: Any, running: list[Any]
) -> Search:
    """One CP-SAT search per stage, lowest rank first, each given an equal share of the time left. A later stage keeps
    every earlier item at most at the value found, and starts from the plan found (a hint). `running` holds the
    solver searching now, for a cancellation."""
    found = Search()
    hint: list[tuple[Any, bool]] = []
    for n, stage in enumerate(stages):
        left = task.time_left_s()
        if cancelled.is_set() or left <= 0:
            found.proved = False
            break
        listed = len(found.bounds) == n  # every stage before has its bound in the list
        if stage.expr is None and found.plan is not None:  # nothing at this rank is other than 0, for any plan
            found.values.append(0.0)
            found.bounds += [0.0] if listed else []
            continue
        if stage.expr is None:
            built.model.clear_objective()  # only plans that keep the rules and hard constraints matter
        else:
            built.model.minimize(stage.expr)
        built.model.clear_hints()
        for lit, value in hint:
            built.model.add_hint(lit, value)
        solver = cp_model.CpSolver()
        # time_left_s() holds back the SDK's stop margin: CP-SAT treats its limit as a target, not a wall.
        solver.parameters.max_time_in_seconds = max(left / (len(stages) - n), 0.001)
        solver.parameters.num_workers = NUM_WORKERS
        solver.parameters.random_seed = task.solve_parameters["randomSeed"]
        solver.parameters.relative_gap_limit = 0.0
        solver.parameters.absolute_gap_limit = 0.0
        earlier = list(found.bounds)

        def bound_of(bound: float, earlier: list[float] = earlier, stage: Stage = stage, listed: bool = listed) -> Any:
            """The bound proved so far: none when the objective was rounded, 0 at a rank with nothing to minimize,
            and under lexicographic the earlier stages' bounds before it (solve.mdx, "Bound, gap and optimal")."""
            if not exact:
                return None
            if not listed:
                return earlier or None
            item = round(bound) / stage.multiplier if stage.expr is not None else 0.0
            return [*earlier, item] if ranked else item

        callback = None
        if task.observed:  # each plan CP-SAT finds, and each better bound it proves, is reported as it comes
            callback = Found(task, built, bound_of)
            if exact and stage.expr is not None and listed:
                solver.best_bound_callback = lambda bound, bound_of=bound_of: task.report_bound(bound_of(bound))
        running[:] = [solver]
        status = solver.solve(built.model, callback)
        found.status = solver.status_name(status)
        if status == cp_model.INFEASIBLE and found.plan is None:
            found.infeasible = True
            return found
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            found.proved = False
            break
        found.plan = built.plan(solver)
        found.counts = [solver.value(k) for k, *_ in built.bucketed]
        hint = [(lit, solver.boolean_value(lit)) for e in built.employees for day in built.x[e] for lit in day.values()]
        value = round(solver.objective_value) if stage.expr is not None else 0
        found.values.append(value / stage.multiplier)
        if listed:
            bound = round(solver.best_objective_bound) / stage.multiplier if stage.expr is not None else 0.0
            found.bounds.append(bound)
        found.proved = found.proved and status == cp_model.OPTIMAL and listed
        if n + 1 < len(stages) and listed and exact and (higher := built.counted_lower(found.plan, found.counts, n)):
            del found.bounds[higher[0] + 1 :]
            found.notes.append(higher[1])
            found.proved = False
        if stage.expr is not None and n + 1 < len(stages):
            built.model.add(stage.expr <= value)  # later stages keep this rank's item at most at its value
    return found


def solve(task: SolveTask) -> Proposal:
    """Build the CP-SAT model and search, one stage per rank used (one for a weighted sum), until every stage proves
    its optimum or the first proves infeasibility, the time limit, or a cancellation."""
    built = Model(task)
    stages = built.stages()
    exact = all(stage.exact for stage in stages)
    ranked = any("rank" in item for item in (*task.objectives, *task.constraints))
    task.start_search()  # the model is built; the time limit counts from here

    finished = threading.Event()
    cancelled = threading.Event()
    running: list[Any] = []  # the solver of the stage searching now

    def watch() -> None:  # CP-SAT stops on its own time limit; a cancelled job is stopped here, whichever stage runs
        while not finished.wait(0.05):
            if task.stop_requested():
                cancelled.set()
                for solver in running:
                    solver.stop_search()

    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        found = search(task, built, stages, ranked, exact, cancelled, running)
    finally:
        finished.set()
        watcher.join()
    task.end_search()

    if found.infeasible:
        return Proposal(
            solution=None,
            termination="completed",
            claim="infeasible",
            notes=["CP-SAT proved that no plan keeps every rule and every hard constraint selected"],
        )
    complete = found.proved and len(found.values) == len(stages)
    termination = "completed" if complete else ("cancelled" if cancelled.is_set() else "time_limit")
    if found.plan is None:
        return Proposal(solution=None, termination=termination, notes=[f"CP-SAT found no plan ({found.status})"])
    proposal = Proposal(solution=found.plan, termination=termination, notes=found.notes)
    if not exact:
        proposal.notes.append("The objective was rounded for the solver: no optimality claim and no bound")
        return proposal
    if higher := built.counted_lower(found.plan, found.counts, len(stages) - 1):
        del found.bounds[higher[0] + 1 :]
        proposal.notes += [higher[1]] if higher[1] not in proposal.notes else []
        complete = False
    proposal.bound = found.bounds if ranked else found.bounds[0]
    if complete and found.proved:  # CP-SAT proved every stage optimal, the lowest rank first
        proposal.claim = "optimal"
        proposal.objective = found.values if ranked else found.values[0]
    return proposal


# 0.2.0 is written whole and offers the weighted sum only: ranked selections are 0.3.0's.
EARLIER_OFFER = replace(OFFER, lexicographic=False)


def make_server(extensions: list[ServerExtension] | tuple[ServerExtension, ...] = ()) -> Servers:
    """The server, serving 0.3.0 and 0.2.0; `extensions` are the extensions it supports, none by default."""
    return Servers([Server(PACKAGE, OFFER, solve, extensions), Server(EARLIER, EARLIER_OFFER, solve, extensions)])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="An OCP reference server for scheduling.shifts 0.3.0 and 0.2.0 (CP-SAT)"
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
