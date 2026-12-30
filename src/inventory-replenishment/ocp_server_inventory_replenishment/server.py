"""An OCP server for inventory.replenishment 0.3.0 (and 0.2.0): a mixed-integer program solved by HiGHS.

The OCP SDK checks every request, runs the definition's reference evaluator on the plan and decides the status.
This file holds the two things a server author writes: the `Offer`, and a solver that turns one valid request
into a plan.

The program states the definition's day-by-day rules exactly, so HiGHS's optimum is the definition's optimum:

- each day, receipts arrive before demand; demand is met from stock, oldest units first, and what stock cannot
  meet is lost (binaries force "sell while there is stock, oldest first" where it matters);
- a unit received on day r can be sold until day r + shelf life - 1, and is discarded at the end of that day;
- holding cost is charged on the closing stock, after discards; an order costs its order cost when placed.

Every number in a result comes from the reference evaluator, run by the SDK on the plan; HiGHS's own objective
and bound are used only for the `optimal` claim, which the SDK checks against the evaluator's measure.

A ranked selection (combined `lexicographic`) is solved in stages, one per rank used, lowest first: each stage
minimizes its rank's item, each objective rounded down to its resolution by an integer bucket variable, and the
next stage keeps every earlier item at most at the value found, starting from the plan found.

    uv run ocp-server-inventory-replenishment --http 8000   # HTTP on 127.0.0.1:8000
    uv run ocp-server-inventory-replenishment --mcp         # MCP over stdio
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import time
from dataclasses import dataclass, field, replace
from fractions import Fraction
from pathlib import Path
from typing import Any

import highspy
from ocp_sdk import ConstraintOffer, Offer, Proposal, Server, Servers, SolveTask
from ocp_sdk.extensions import ServerExtension

PACKAGE = Path(__file__).parent / "inventory.replenishment" / "0.3.0"
EARLIER = Path(__file__).parent / "inventory.replenishment" / "0.2.0"
"""Also served, for clients still on it. 0.3.0 is 0.2.0 built from a base and parts pinned by a lock; its page lists
the few requests it answers differently. Ranked selections need 0.3.0: 0.2.0, written whole, has the weighted sum
only."""
EVERY_HARDNESS = ("hard", "soft")
MAX_QUANTITY = 1_000_000_000  # the solution schema's largest quantity
# A ranked objective counts its value in buckets of its resolution: floor(value / step), a value within 1e-9 of the
# nearest edge e (of e, or of the step at 0) counting as on it (solve.mdx, "Ranked objectives"). Both objectives are
# never negative, so bucket k holds the values from k * w to (k + 1) * w, w = step * (1 - 1e-9), and the program
# counts with exactly those edges, w rounded up to a double. HiGHS keeps them only within its tolerances (1e-9, on a
# row and on an integer), so it may count a value on an edge, or just above it, in the bucket below, never in the
# bucket above: its bound stays a bound by the rule, and where the rule puts the plan returned a bucket higher than
# HiGHS counted it, the bound list stops at that rank (solve.mdx, "A solver's tolerance at an edge"; Program.solve).
EDGE = Fraction(1, 10**9)
# The rule's edge windows reach half a bucket at 5e8 buckets, and from there it counts to the nearest edge, so the
# program can count a value a bucket higher than the rule (solve.mdx, "Very fine buckets"): a rank's bound is kept
# only while it is below 4e8 buckets of each objective in that rank, so that no plan counted too high could be below
# it, and a rank whose value reaches that ends the bound list before it, with no optimal claim.
FEW_BUCKETS = 400_000_000

# HiGHS settings that can change the plan. They are fixed, and declared as `const` solve parameters; the random seed
# is a solve parameter a client sets.
HIGHS_SETTINGS: dict[str, float | int] = {
    "mip_rel_gap": 0.0,  # stop only when the plan is proven optimal ...
    "mip_abs_gap": 1e-6,  # ... within the combined objective's absolute tolerance
    "mip_feasibility_tolerance": 1e-9,  # the constraints' satisfiedWithin
}
SOLVE_PARAMETERS_SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "properties": {
        **{
            name: {"const": value, "default": value, "description": f"HiGHS option {name}, fixed"}
            for name, value in HIGHS_SETTINGS.items()
        },
        "random_seed": {
            "type": "integer",
            "minimum": 0,
            "maximum": 2147483647,
            "default": 0,
            "description": "HiGHS option random_seed",
        },
    },
    "additionalProperties": False,
}


def _quiet_banner() -> None:
    """HiGHS prints a banner on standard output when the first Highs is made. Over MCP, standard output
    carries the protocol, so the first Highs is made here with standard output sent to standard error."""
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        highspy.Highs()
    finally:
        os.dup2(saved, 1)
        os.close(saved)


_quiet_banner()

OFFER = Offer(
    server_info={"name": "ocp-server-inventory-replenishment", "version": "0.1.0"},
    solver_info={
        "name": "HiGHS",
        "version": f"{highspy.HIGHS_VERSION_MAJOR}.{highspy.HIGHS_VERSION_MINOR}.{highspy.HIGHS_VERSION_PATCH}",
    },
    objectives=["minimize_total_cost", "minimize_lost_sales"],
    constraints=[
        ConstraintOffer("fill_rate", EVERY_HARDNESS, multiple_instances=True),
        ConstraintOffer("days_of_stock", EVERY_HARDNESS, multiple_instances=True),
        ConstraintOffer("storage_capacity", EVERY_HARDNESS),
        ConstraintOffer("waste_limit", EVERY_HARDNESS, multiple_instances=True),
    ],
    # Cost plus each unit of demand not met at one unit of the input's currency. With cost alone, a plan turns away
    # every sale the fill rate lets it, to save less than the sales are worth (see the README).
    suggested_selection={
        "objectives": [{"id": "minimize_total_cost", "weight": 1}, {"id": "minimize_lost_sales", "weight": 1}],
        "constraints": [{"id": "fill_rate", "hardness": "hard", "parameters": {"minimum": 0.95}}],
    },
    budget={"minTimeLimitMs": 1, "maxTimeLimitMs": 300000},
    solve_parameters_schema=SOLVE_PARAMETERS_SCHEMA,
    repeatable=True,  # HiGHS with a fixed seed repeats a search that ends before its time limit
    job_support="optional",
    limitations=[
        "One mixed-integer program solved by HiGHS. `optimal` is HiGHS's proof with relative gap 0 and absolute "
        "gap 1e-6 on the combined objective; `infeasible` is HiGHS's proof that no plan keeps every hard "
        "constraint. Both hold within HiGHS's feasibility tolerance of 1e-9.",
        "Orders that would arrive after the horizon are never placed, and no order is larger than the demand "
        "left in the horizon from its arrival day (rounded up): neither can lower the combined objective or "
        "help any constraint.",
        "The program grows with products times days squared; a soft days_of_stock adds binaries per product, "
        "day and covered day. A few products over a month are usually proven optimal in seconds; tens of "
        "products over months usually stop at the time limit with a plan and a bound, or without a plan.",
        "Quantities near the schemas' maxima (1e9) weaken HiGHS's numerical accuracy; a plan is then still "
        "measured by the reference evaluator, and may be reported feasible rather than optimal.",
        "The time limit counts from when the program is built. HiGHS is given it less the SDK's stop margin (a "
        "tenth of the limit, at least 100 ms but at most half of it, at most 2 s) and is interrupted at that point "
        "too, because it was seen to overrun its own limit by up to 130 ms in presolve; cancelling a solve job stops "
        "HiGHS at its next interrupt check.",
        "A ranked selection is solved in stages, one per rank used, lowest first, each given an equal share of the "
        "time left; a stage keeps every earlier rank's item at most at the value found, within 1e-9 of it. It is "
        "optimal only when HiGHS proves every stage optimal, each within the absolute gap of 1e-6; otherwise the "
        "bound lists each stage's bound, as far as the stages ran.",
        "A ranked objective is rounded down to its resolution by an integer variable, with the definition's bucket "
        "edges, 1e-9 of an edge below it counting as on it. HiGHS keeps them within its tolerances (1e-9 on a row "
        "and on an integer), so it may count a value on an edge, or just above it, in the bucket below, never above: "
        "its bounds stay bounds by the definition. Where the reference evaluator puts the plan returned a bucket "
        "higher than HiGHS counted it, mostly a value exactly on an edge, the bound "
        "list stops at that rank, the result is feasible, and a limitation says so. A rank whose bound or value "
        "reaches 4e8 buckets of an objective's resolution ends the bound list before it, and the result is feasible: "
        "there the definition counts to the nearest edge, which HiGHS can count a bucket higher. A resolution near "
        "1e-9 of the objective's values can make HiGHS refuse the program.",
    ],
    # Ranked selections, solved in stages (see `Program.solve`). Every proof is HiGHS's own report: HiGHS gives no
    # irreducible infeasible subsystem for a mixed-integer program, so no certificate kind is listed.
    lexicographic=True,
)


def width(step: float) -> float:
    """step * (1 - 1e-9), the double at or above it: a wider bucket counts a value lower, never higher."""
    exact = Fraction(step) * (1 - EDGE)
    rounded = float(exact)
    return rounded if Fraction(rounded) >= exact else math.nextafter(rounded, math.inf)


def bucket(value: float, step: float) -> int:
    """The rule's bucket of a value, in exact arithmetic as the reference Evaluator counts it (solve.mdx, "Ranked
    objectives"): floor(value / step), a value within 1e-9 * max(|e|, step) of the nearest edge e counting as on it."""
    v, s = Fraction(value), Fraction(step)
    nearest = math.floor(v / s + Fraction(1, 2))
    if abs(v - nearest * s) <= EDGE * max(abs(nearest * s), s):
        return nearest
    return math.floor(v / s)


@dataclass
class Bucketed:
    """A ranked objective's count of buckets in the program: the integer k, its rank, metric, step and factor."""

    k: Any
    rank: int
    metric: str
    step: float
    factor: float


@dataclass
class Batch:
    """Units received on one day: the initial stock (on day 0) or one order."""

    day: int
    units: Any  # a number, or the order's quantity variable
    most: float  # the most units it can hold
    placed: Any = None  # the order's binary; None for the initial stock


@dataclass
class Stock:
    """One product's stock in the program: per day, the stock after receipts (opening) and after demand and
    discards (closing), the demand lost, and the units that expire within the horizon."""

    orders: list[Any] = field(default_factory=list)  # per day: the quantity variable, or None
    placed: list[Any] = field(default_factory=list)  # per day: 1 when an order is placed, or None
    opening: list[Any] = field(default_factory=list)
    closing: list[Any] = field(default_factory=list)
    lost: list[Any] = field(default_factory=list)
    expired: list[Any] = field(default_factory=list)


class Stopped(Exception):
    """The time limit was reached, or cancellation asked for, while the program was being built."""


class Program:
    """The mixed-integer program for one solve request."""

    def __init__(self, task: SolveTask) -> None:
        self.highs = highspy.Highs()
        self.highs.silent()
        self.zero = self.highs.addVariable(0, 0)  # turns a constant into an expression HiGHS accepts
        problem = task.input
        self.days = problem["horizon_days"]
        self.products = problem["products"]
        # Holding back stock helps only days_of_stock; see _pooled.
        self.cover_selected = any(c["id"] == "days_of_stock" for c in task.constraints)
        self.stock = []
        for product in self.products:
            if task.should_stop():
                raise Stopped
            self.stock.append(self._stock(product))
        # The combined objective's terms by rank: one rank for a weighted sum, one per rank used for a ranked
        # selection (solve.mdx, "Ranked objectives"). A soft instance adds weight times its penalty.
        self.items: dict[int, list[Any]] = {}
        self.bucketed: list[Bucketed] = []
        for instance in task.constraints:
            getattr(self, "_" + instance["id"])(instance, problem)
        for objective in task.objectives:
            self.items.setdefault(rank_of(objective), []).append(self._objective(objective))
        # One stage per rank the selection uses, even where nothing at a rank can be other than 0.
        self.ranks = sorted(
            {rank_of(o) for o in task.objectives} | {rank_of(c) for c in task.constraints if c["hardness"] == "soft"}
        ) or [1]

    # -- Variables -----------------------------------------------------------------------------------------

    def _var(self, upper: float = math.inf) -> Any:
        return self.highs.addVariable(0, upper)

    def _stock(self, product: dict[str, Any]) -> Stock:
        h, days, demand = self.highs, self.days, product["demand"]
        left = [math.fsum(demand[t:]) for t in range(days + 1)]  # demand from day t to the horizon's end
        allowed = set(product.get("order_days", range(days)))
        lead = product["lead_time_days"]
        stock = Stock()
        # The initial stock counts as received at the start of day 0, before day 0's receipts.
        batches = [Batch(0, product["initial_stock"], product["initial_stock"])] if product["initial_stock"] else []
        for t in range(days):
            arrival = t + lead
            largest = min(math.ceil(left[arrival]), MAX_QUANTITY) if arrival < days and t in allowed else 0
            quantity = placed = None
            if largest > 0:
                quantity, placed = h.addIntegral(0, largest), h.addBinary()
                h.addConstr(quantity <= largest * placed)
                batches.append(Batch(arrival, quantity, largest, placed))
            stock.orders.append(quantity)
            stock.placed.append(placed)
        life = product.get("shelf_life_days")
        if life is None or life > days:  # nothing can expire within the horizon
            self._pooled(stock, demand, batches)
        else:
            self._expiring(stock, demand, batches, life)
        return stock

    def _sold(self, batch: Batch, need: float) -> Any:
        """A variable for the units of a batch sold on a day with this demand. None are sold from an order not
        placed: a bound that is redundant for whole plans but tightens HiGHS's relaxation a great deal, as in the
        facility-location form of lot sizing."""
        sold = self._var(min(need, batch.most))
        if batch.placed is not None:
            self.highs.addConstr(sold <= need * batch.placed)
        return sold

    def _pooled(self, stock: Stock, demand: list[float], batches: list[Batch]) -> None:
        """Stock with no expiry: one pool. Demand is lost only on a day the pool runs out.

        Without a days_of_stock instance, the binary that forces this is left out. Selling while there is
        stock then never makes a plan worse (less closing stock, less storage volume, fewer lost sales), so the
        program's optimum is still the definition's, and the reference evaluator, which always sells, measures
        the plan at most at the program's value."""
        h, closing, most = self.highs, 0, 0.0
        sold_from: list[list[Any]] = [[] for _ in batches]
        for t, need in enumerate(demand):
            arriving = [b for b in batches if b.day == t]
            opening = closing + sum(b.units for b in arriving)
            most += sum(b.most for b in arriving)
            closing = self._var(most)
            lost: Any = 0
            if need > 0:
                lost = self._var(need)
                sold = []
                for i, batch in enumerate(batches):
                    if batch.day <= t:
                        sold.append(self._sold(batch, need))
                        sold_from[i].append(sold[-1])
                h.addConstr(sum(sold) + lost == need)
                if self.cover_selected:
                    runs_out = h.addBinary()
                    h.addConstr(closing <= most * (1 - runs_out))
                    h.addConstr(lost <= need * runs_out)
            h.addConstr(closing == opening - need + lost)
            stock.opening.append(opening)
            stock.closing.append(closing)
            stock.lost.append(lost)
        for batch, sold in zip(batches, sold_from, strict=True):
            if sold:
                h.addConstr(sum(sold) <= batch.units)

    def _expiring(self, stock: Stock, demand: list[float], batches: list[Batch], life: int) -> None:
        """Stock that expires: batches sold oldest first. A batch received on day r is sold on days r to
        r + life - 1, and what remains of it is discarded at the end of that last day."""
        h = self.highs
        remaining: dict[int, Any] = {}  # batch index (oldest first) -> units left after the last day's demand
        closing: Any = 0
        for t, need in enumerate(demand):
            arriving = {i: b.units for i, b in enumerate(batches) if b.day == t}
            stock.opening.append(closing + sum(arriving.values()))
            remaining |= arriving
            live = sorted(remaining)
            lost: Any = 0
            if need > 0:
                sold = {i: self._sold(batches[i], need) for i in live}
                lost = self._var(need)
                h.addConstr(sum(sold.values()) + lost == need)
                for n, i in enumerate(live):
                    left = self._var(batches[i].most)
                    h.addConstr(left == remaining[i] - sold[i])
                    remaining[i] = left
                    # Oldest first: anything later in line (newer batches, then lost demand) only once batch i
                    # is empty.
                    empty = h.addBinary()
                    h.addConstr(left <= batches[i].most * (1 - empty))
                    h.addConstr(sum(sold[j] for j in live[n + 1 :]) + lost <= need * empty)
            stock.lost.append(lost)
            for i in live:
                if batches[i].day + life - 1 == t:
                    stock.expired.append(remaining.pop(i))
            closing = sum(remaining.values())
            stock.closing.append(closing)

    # -- Objectives and constraints ------------------------------------------------------------------------

    def total_cost(self) -> Any:
        terms = []
        for product, stock in zip(self.products, self.stock, strict=True):
            terms += [product["order_cost"] * placed for placed in stock.placed if placed is not None]
            terms += [product["holding_cost"] * closing for closing in stock.closing]
            terms += [product["unit_price"] * expired for expired in stock.expired]
        return sum(terms)

    def lost_sales(self) -> Any:
        return sum(sum(stock.lost) for stock in self.stock)

    def _objective(self, objective: dict[str, Any]) -> Any:
        """Weight over scale times the objective's metric, or under `lexicographic` times the metric rounded down to
        the objective's resolution: step times an integer k with k * w <= value <= (k + 1) * w (see EDGE)."""
        total = objective["id"] == "minimize_total_cost"
        value = self.total_cost() if total else self.lost_sales()
        factor = objective["weight"] / objective["parameters"]["scale"]
        step = objective.get("resolution", 0)
        if not step:
            return factor * value
        # Bucket k: from k * w to (k + 1) * w, both ends in (see EDGE); minimizing picks the lower k on an end.
        w = width(step)
        k = self.highs.addIntegral(0, highspy.kHighsInf)
        self.highs.addConstr(value + self.zero - w * k >= 0)
        self.highs.addConstr(value + self.zero - w * k <= w)
        metric = "total_cost" if total else "lost_sales"
        self.bucketed.append(Bucketed(k, rank_of(objective), metric, step, factor))
        return factor * step * k

    def _hard_or_soft(self, instance: dict[str, Any], excess: Any, price: float = 1.0) -> None:
        """excess <= 0 when hard; when soft, a penalty of price times max(0, excess)."""
        excess = excess + self.zero
        if instance["hardness"] == "hard":
            self.highs.addConstr(excess <= 0)
        else:
            over = self._var()
            self.highs.addConstr(over >= excess)
            self.items.setdefault(rank_of(instance), []).append(instance["weight"] * price * over)

    def _fill_rate(self, instance: dict[str, Any], problem: dict[str, Any]) -> None:
        """Each product in scope loses at most (1 - minimum) of its demand. A soft instance's penalty is the
        lost units beyond that, priced at the lost sale cost."""
        minimum, scope = instance["parameters"]["minimum"], instance["parameters"].get("products") or []
        for product, stock in zip(self.products, self.stock, strict=True):
            demanded = math.fsum(product["demand"])
            if (scope and product["id"] not in scope) or demanded == 0:
                continue
            excess = sum(stock.lost) - (1 - minimum) * demanded
            self._hard_or_soft(instance, excess, product.get("lost_sale_cost", 0.0))

    def _days_of_stock(self, instance: dict[str, Any], problem: dict[str, Any]) -> None:
        """Each day's closing stock covers `minimum_days` of the following demand."""
        minimum = instance["parameters"]["minimum_days"]
        for product, stock in zip(self.products, self.stock, strict=True):
            for t, closing in enumerate(stock.closing):
                following = product["demand"][t + 1 :]
                needed = _stock_covering(following, minimum)
                if needed <= 0:
                    continue
                if instance["hardness"] == "hard":
                    self.highs.addConstr(closing + self.zero >= needed)
                else:
                    shortfall = self._cover_shortfall(closing, following, minimum)
                    self.items.setdefault(rank_of(instance), []).append(instance["weight"] * shortfall)

    def _cover_shortfall(self, closing: Any, following: list[float], minimum: float) -> Any:
        """A variable equal, at the optimum, to the minimum minus the days the closing stock covers, where
        positive. Cover counts whole days while stock lasts, and a fraction of the first day it cannot meet:
        so it is piecewise linear in the stock, one piece per day with demand. A binary picks the piece."""
        h, closing = self.highs, closing + self.zero
        shortfall = self._var(minimum)
        enough = h.addBinary()  # the stock covers the minimum
        h.addConstr(closing >= _stock_covering(following, minimum) * enough)
        pieces = [enough]
        before = 0.0  # the demand of the days before day k
        for k, need in enumerate(following):
            if k >= minimum:
                break
            if need > 0:
                # The stock meets days 0 to k - 1 and part of day k: cover = k + min(1, (stock - before) / need).
                piece = h.addBinary()
                h.addConstr(closing >= before * piece)
                h.addConstr(shortfall >= (minimum - k + before / need) * piece - closing * (1 / need))
                h.addConstr(shortfall >= (minimum - k - 1) * piece)
                pieces.append(piece)
            before += need
        h.addConstr(sum(pieces) == 1)
        return shortfall

    def _storage_capacity(self, instance: dict[str, Any], problem: dict[str, Any]) -> None:
        """Each day, the stock after receipts takes at most the storage capacity."""
        for t in range(self.days):
            volume = sum(p["unit_volume"] * s.opening[t] for p, s in zip(self.products, self.stock, strict=True))
            self._hard_or_soft(instance, volume - problem["storage_capacity"])

    def _waste_limit(self, instance: dict[str, Any], problem: dict[str, Any]) -> None:
        """Each product has at most `maximum` units expire within the horizon."""
        for stock in self.stock:
            if stock.expired:
                self._hard_or_soft(instance, sum(stock.expired) - instance["parameters"]["maximum"])

    # -- Solving -------------------------------------------------------------------------------------------

    def solve(self, task: SolveTask) -> Proposal:
        """One HiGHS search per rank used, lowest first (one for a weighted sum), each given an equal share of the
        time left. A later stage keeps every earlier item at most at the value found and starts from the plan found."""
        h = self.highs
        for name, value in HIGHS_SETTINGS.items():
            h.setOptionValue(name, value)
        h.setOptionValue("random_seed", task.solve_parameters["random_seed"])
        ranked = any("rank" in item for item in (*task.objectives, *task.constraints))
        task.start_search()  # the program is built; the time limit counts from here
        # time_left_s() holds back the SDK's stop margin; HiGHS is also interrupted once should_stop() turns true, or
        # its stage's share of the time is up, since its own time limit can be overrun in presolve.
        stage_ends = [math.inf]
        h.cbMipInterrupt.subscribe(
            lambda event: event.interrupt() if task.should_stop() or time.monotonic() >= stage_ends[0] else None
        )
        earlier: list[float] = []  # the bounds of the stages before, under lexicographic
        stage = [0]  # the stage running

        def listed(bound: float) -> bool:
            """Whether a stage's bound goes in the list: every stage before it has its bound there, and it is kept."""
            return not ranked or (len(earlier) == stage[0] and self._kept(self.ranks[stage[0]], bound))

        if task.observed:  # each plan HiGHS finds, and each better bound it proves, is reported as it comes
            best_bound = [-math.inf]

            def reported(bound: float) -> Any:
                if not math.isfinite(bound) or not listed(bound):
                    return list(earlier) or None
                return [*earlier, bound] if ranked else bound

            def improved(event: Any) -> None:
                orders = [self._order_line(p, s, event.val) for p, s in zip(self.products, self.stock, strict=True)]
                task.report_plan({"orders": orders}, reported(event.data_out.mip_dual_bound))

            def bound_moved(event: Any) -> None:
                bound = event.data_out.mip_dual_bound
                if math.isfinite(bound) and bound > best_bound[0] and listed(bound):
                    best_bound[0] = bound
                    task.report_bound(reported(bound))

            h.cbMipImprovingSolution.subscribe(improved)
            h.cbMipInterrupt.subscribe(bound_moved)

        solution, values, bounds, termination, proved = None, [], [], "completed", True
        counts: list[int] = []  # HiGHS's count of buckets for each ranked objective, in the plan
        notes: list[str] = []
        start = None  # HiGHS's plan of the stage before, where the next stage starts
        for n, rank in enumerate(self.ranks):
            stage[0] = n
            left = task.time_left_s()
            if task.should_stop() or left <= 0:
                termination, proved = ("cancelled" if task.stop_requested() else "time_limit"), False
                break
            share = left / (len(self.ranks) - n)
            stage_ends[0] = time.monotonic() + share
            h.setOptionValue("time_limit", max(share, 0.001))
            if task.observed:
                best_bound[0] = -math.inf
            item = sum(self.items.get(rank, [])) + self.zero  # with nothing to optimize, any plan that keeps them
            if start is not None:
                h.setSolution(start)
            h.minimize(item)
            status, info = h.getModelStatus(), h.getInfo()
            if status not in TERMINATIONS:
                raise RuntimeError(f"HiGHS ended with model status {status.name}")
            if status == highspy.HighsModelStatus.kInfeasible and solution is None:
                return Proposal(solution=None, termination="completed", claim="infeasible")
            stopped = TERMINATIONS[status]
            if stopped == "cancelled" and not task.stop_requested():
                stopped = "time_limit"  # interrupted at the time limit, less the stop margin, or at the stage's share
            if stopped != "completed":
                termination, proved = stopped, False
            if info.primal_solution_status != highspy.SolutionStatus.kSolutionStatusFeasible:
                if solution is None:
                    return Proposal(solution=None, termination=termination, notes=[f"HiGHS stopped: {status.name}"])
                proved = False
                break
            start = h.getSolution()
            solution = {"orders": [self._order_line(p, s) for p, s in zip(self.products, self.stock, strict=True)]}
            counts = [round(h.val(b.k)) for b in self.bucketed]
            value = info.objective_function_value
            bound = info.mip_dual_bound if math.isfinite(info.mip_dual_bound) else None
            if info.mip_node_count < 0:  # solved as a linear program: no MIP bound, and an LP optimum is its own
                bound = value if status == highspy.HighsModelStatus.kOptimal else None
            values.append(value)
            # A rank whose values reach FEW_BUCKETS buckets: no bound from it on, and no optimal claim (solve.mdx,
            # "Very fine buckets"). Every term of the item is never negative, so an item below 4e8 buckets of each
            # objective in the rank keeps each objective's own count below that.
            fine = ranked and not self._kept(rank, value if bound is None else max(bound, value))
            if fine and len(earlier) == n:
                notes.append(
                    f"Rank {rank} reaches {FEW_BUCKETS} buckets of an objective's resolution, where the rule counts "
                    'to the nearest edge and HiGHS can count a value a bucket higher (solve.mdx, "Very fine '
                    f'buckets"): the bound list stops before rank {rank}, and the plan is not claimed optimal.'
                )
            if bound is None or fine or not listed(bound):
                proved = False
            else:
                bounds.append(bound)
                earlier.append(bound)
            proved = proved and status == highspy.HighsModelStatus.kOptimal
            if n + 1 < len(self.ranks):  # later stages keep this rank's item at most at its value
                if len(bounds) == n + 1 and (higher := self._counted_lower(task, solution, counts, n)):
                    del bounds[higher[0] + 1 :], earlier[higher[0] + 1 :]
                    notes.append(higher[1])
                    proved = False
                h.addConstr(item <= value + 1e-9 * max(1.0, abs(value)))
        task.end_search()
        if solution is not None and (higher := self._counted_lower(task, solution, counts, len(self.ranks) - 1)):
            del bounds[higher[0] + 1 :]
            notes += [higher[1]] if higher[1] not in notes else []
            proved = False
        if not bounds:
            return Proposal(solution=solution, termination=termination, notes=notes)
        bound = bounds if ranked else bounds[0]
        if proved and len(values) == len(self.ranks):  # HiGHS proved every stage optimal, the lowest rank first
            return Proposal(
                solution=solution,
                termination="completed",
                claim="optimal",
                objective=values if ranked else values[0],
                bound=bound,
                relative_gap_tolerance=HIGHS_SETTINGS["mip_rel_gap"],
                absolute_gap_tolerance=HIGHS_SETTINGS["mip_abs_gap"],
            )
        return Proposal(solution=solution, termination=termination, bound=bound, notes=notes)

    def _kept(self, rank: int, bound: float) -> bool:
        """Whether a rank's bound is below FEW_BUCKETS buckets of each objective in it, so a bound by the rule."""
        return all(bound < b.factor * b.step * FEW_BUCKETS for b in self.bucketed if b.rank == rank and b.factor > 0)

    def _counted_lower(
        self, task: SolveTask, solution: dict[str, Any], counts: list[int], last: int
    ) -> tuple[int, str] | None:
        """The first stage, up to `last`, at whose rank the rule puts the plan's value of an objective a bucket higher
        than HiGHS counted it, by the reference Evaluator's metrics, and a note saying so; None if there is none.
        HiGHS's bounds of later ranks are not bounds by the rule (solve.mdx, "A solver's tolerance at an edge"). It
        measures the plan, which takes time: between stages, that time is the search's."""
        if not any(b.rank <= self.ranks[last] for b in self.bucketed):
            return None
        metrics = {m["id"]: m["value"] for m in task.measure(solution)["metrics"] if "parameters" not in m}
        for n, rank in enumerate(self.ranks[: last + 1]):
            for b, count in zip(self.bucketed, counts, strict=True):
                value = metrics.get(b.metric)
                if b.rank == rank and isinstance(value, (int, float)) and bucket(value, b.step) > count:
                    return n, (
                        f"HiGHS counted {b.metric} {value} in bucket {count} of {b.step}, the rule in bucket "
                        f"{bucket(value, b.step)}: HiGHS's tolerances can put a value on an edge, or near one, in a "
                        f"bucket below. The bound list stops at rank {rank}, and the plan is not proven optimal."
                    )
        return None

    def _order_line(self, product: dict[str, Any], stock: Stock, value: Any = None) -> dict[str, Any]:
        """One product's orders, read with `value` (a callback's plan) or else from the plan HiGHS ended with."""
        value = value or self.highs.val
        quantities = [0 if q is None else round(value(q)) for q in stock.orders]
        return {"product_id": product["id"], "quantities": quantities}


Status = highspy.HighsModelStatus
TERMINATIONS = {
    Status.kOptimal: "completed",
    Status.kInfeasible: "completed",
    Status.kTimeLimit: "time_limit",
    Status.kInterrupt: "cancelled",
    Status.kSolutionLimit: "search_limit",
    Status.kIterationLimit: "search_limit",
}


def rank_of(item: dict[str, Any]) -> int:
    """The rank of an applied objective or soft instance: its own in a ranked selection, and 1 for every term of a
    weighted sum, which is then the one stage."""
    return item.get("rank", 1)


def _stock_covering(following: list[float], minimum: float) -> float:
    """The least stock that covers `minimum` days of the following demand, or all of it when the minimum
    reaches past the horizon: the demand of the first whole days, plus the fraction of the next."""
    if minimum >= len(following):
        return math.fsum(following)
    whole = math.floor(minimum)
    return math.fsum(following[:whole]) + (minimum - whole) * following[whole]


def solve(task: SolveTask) -> Proposal:
    try:
        program = Program(task)
    except Stopped:
        return Proposal(solution=None, termination="cancelled" if task.stop_requested() else "time_limit")
    return program.solve(task)


# 0.2.0 is written whole and offers the weighted sum only: ranked selections are 0.3.0's.
EARLIER_OFFER = replace(OFFER, lexicographic=False)


def make_server(extensions: list[ServerExtension] | tuple[ServerExtension, ...] = ()) -> Servers:
    """The server, serving 0.3.0 and 0.2.0; `extensions` are the extensions it supports, none by default."""
    return Servers([Server(PACKAGE, OFFER, solve, extensions), Server(EARLIER, EARLIER_OFFER, solve, extensions)])


def main() -> None:
    parser = argparse.ArgumentParser(
        description="An OCP server for inventory.replenishment 0.3.0 and 0.2.0, solved by HiGHS"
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
