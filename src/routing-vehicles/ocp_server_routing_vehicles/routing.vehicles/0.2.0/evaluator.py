"""Reference evaluator for routing.vehicles 0.2.0.

Reads one EvaluatorRequest ({input, objectives, constraints, solution?}) as JSON on standard input
and writes one EvaluatorResponse ({valid, combinedObjective, metrics, constraints, issues}) as
JSON on standard output. Python standard library only; run it in the package's directory.

The evaluator receives only an input and a solution that satisfy the definition's schemas: those
are checked first, by the server or the definition check. The order of its own checks:
1. the input beyond its schema (DUPLICATE_ID, MATRIX_SHAPE, UNKNOWN_REFERENCE, EMPTY_TIME_WINDOW),
   the selection (UNSUPPORTED_SELECTION) and data the selection needs (MISSING_REQUIRED_DATA);
2. with a solution: the rule known_ids_only, then, if every ID is known, the other rules
   (RULE_BROKEN, naming the rule);
3. a valid solution is measured: every metric, and every selected constraint instance.
"""

import json
import sys
from datetime import datetime, timedelta
from math import fsum
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFINITION = json.loads((HERE / "definition.json").read_text(encoding="utf-8"))
# Loads may be decimal: a route is over capacity only when its excess is above this (satisfiedWithin).
CAPACITY_SLACK = 1e-9


def issue(code, path, message, rule=None):
    found = {"code": code, "path": path, "message": message}
    if rule:
        found["rule"] = rule
    return found


def number(x):
    """A whole float written as an integer, so that 6500.0 reads 6500."""
    return int(x) if isinstance(x, float) and x.is_integer() else x


def when(text):
    """An RFC 3339 date-time with its offset, or None."""
    if not isinstance(text, str) or len(text) < 20 or text[10] not in "Tt ":
        return None
    try:
        moment = datetime.fromisoformat(text.replace("z", "Z"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


# ---------------------------------------------------------------------------
# The input and the selection


def check_input(problem):
    issues = []
    nodes = problem["matrix"]["nodes"]
    for kind, ids in (("visits", [v["id"] for v in problem["visits"]]), ("vehicles", [v["id"] for v in problem["vehicles"]])):
        seen = set()
        for i, item_id in enumerate(ids):
            if item_id in seen:
                issues.append(issue("DUPLICATE_ID", f"/input/{kind}/{i}/id", f"{item_id} appears twice"))
            seen.add(item_id)
    for i, visit in enumerate(problem["visits"]):
        if visit["id"] == problem["depot"]:
            issues.append(issue("DUPLICATE_ID", f"/input/visits/{i}/id", "a visit has the depot's ID"))
    if len(set(nodes)) != len(nodes):
        issues.append(issue("DUPLICATE_ID", "/input/matrix/nodes", "a node appears twice"))
    for name in ("distances", "durations"):
        rows = problem["matrix"][name]
        if len(rows) != len(nodes) or any(len(row) != len(nodes) for row in rows):
            issues.append(issue("MATRIX_SHAPE", f"/input/matrix/{name}", "not one row and one column per node"))
    known = set(nodes)
    if problem["depot"] not in known:
        issues.append(issue("UNKNOWN_REFERENCE", "/input/depot", f"{problem['depot']} is not in the matrix"))
    for i, visit in enumerate(problem["visits"]):
        if visit["id"] not in known:
            issues.append(issue("UNKNOWN_REFERENCE", f"/input/visits/{i}/id", f"{visit['id']} is not in the matrix"))
    vehicles = {v["id"] for v in problem["vehicles"]}
    for i, visit in enumerate(problem["visits"]):
        if "preassignedVehicle" in visit and visit["preassignedVehicle"] not in vehicles:
            issues.append(issue("UNKNOWN_REFERENCE", f"/input/visits/{i}/preassignedVehicle",
                                f"{visit['preassignedVehicle']} is not a vehicle"))
    for kind, field in (("visits", "timeWindow"), ("vehicles", "shift")):
        for i, item in enumerate(problem[kind]):
            window = item.get(field)
            if window and when(window["end"]) <= when(window["start"]):
                issues.append(issue("EMPTY_TIME_WINDOW", f"/input/{kind}/{i}/{field}", "end is not after start"))
    return issues


def check_selection(selection, problem):
    issues = []
    objectives = {o["id"]: o for o in DEFINITION["objectives"]}
    constraints = {c["id"]: c for c in DEFINITION["constraints"]}
    seen = set()
    for i, chosen in enumerate(selection["objectives"]):
        offered = objectives.get(chosen["id"])
        if offered is None:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/objectives/{i}/id", f"no objective {chosen['id']}"))
            continue
        if chosen["id"] in seen:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/objectives/{i}", "an objective is selected at most once"))
        seen.add(chosen["id"])
        for name, value in chosen["parameters"].items():
            where = f"/objectives/{i}/parameters/{name}"
            if name != "scale":
                issues.append(issue("UNSUPPORTED_SELECTION", where, f"{name} is not a parameter"))
            elif isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                issues.append(issue("UNSUPPORTED_SELECTION", where, "scale is a number above 0"))
    for i, chosen in enumerate(selection["constraints"]):
        offered = constraints.get(chosen["id"])
        if offered is None:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/constraints/{i}/id", f"no constraint {chosen['id']}"))
            continue
        if chosen["parameters"]:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/constraints/{i}/parameters", f"{chosen['id']} takes no parameters"))
    # Data the selection needs: volumes for volume_capacity, penalties for a soft all_visits_assigned.
    chosen = {(c["id"], c["hardness"]) for c in selection["constraints"]}
    if any(c == "volume_capacity" for c, _ in chosen):
        for i, vehicle in enumerate(problem["vehicles"]):
            if "volume" not in vehicle["capacity"]:
                issues.append(issue("MISSING_REQUIRED_DATA", f"/input/vehicles/{i}/capacity/volume",
                                    "volume_capacity needs every vehicle's volume capacity"))
        for i, visit in enumerate(problem["visits"]):
            if "volume" not in visit["demand"]:
                issues.append(issue("MISSING_REQUIRED_DATA", f"/input/visits/{i}/demand/volume",
                                    "volume_capacity needs every visit's volume"))
    if ("all_visits_assigned", "soft") in chosen:
        for i, visit in enumerate(problem["visits"]):
            if "unassignedPenalty" not in visit:
                issues.append(issue("MISSING_REQUIRED_DATA", f"/input/visits/{i}/unassignedPenalty",
                                    "a soft all_visits_assigned needs every visit's penalty"))
    return issues


# ---------------------------------------------------------------------------
# The solution


class Plan:
    """The input's lookups, and each route's times as the solution states them."""

    def __init__(self, problem):
        self.problem = problem
        self.index = {node: i for i, node in enumerate(problem["matrix"]["nodes"])}
        self.visits = {v["id"]: v for v in problem["visits"]}
        self.vehicles = {v["id"]: v for v in problem["vehicles"]}

    def distance(self, a, b):
        return self.problem["matrix"]["distances"][self.index[a]][self.index[b]]

    def travel(self, a, b):
        return timedelta(seconds=self.problem["matrix"]["durations"][self.index[a]][self.index[b]])

    def service(self, visit_id):
        return timedelta(seconds=self.visits[visit_id].get("serviceTime", 0))

    def route_return(self, route):
        """When the route is back at the depot: its last service's end plus the travel home."""
        last = route["stops"][-1]
        return when(last["start"]) + self.service(last["visit"]) + self.travel(last["visit"], self.problem["depot"])


def check_solution(plan, solution):
    issues = []
    for r, route in enumerate(solution["routes"]):
        if route["vehicle"] not in plan.vehicles:
            issues.append(issue("UNKNOWN_REFERENCE", f"/solution/routes/{r}/vehicle", "unknown vehicle", "known_ids_only"))
        for s, stop in enumerate(route["stops"]):
            if stop["visit"] not in plan.visits:
                issues.append(issue("UNKNOWN_REFERENCE", f"/solution/routes/{r}/stops/{s}/visit", "unknown visit", "known_ids_only"))
    if issues:
        return issues  # the other rules read the input's data for each ID
    depot = plan.problem["depot"]
    vehicles_seen, served = set(), {}
    for r, route in enumerate(solution["routes"]):
        vehicle = plan.vehicles[route["vehicle"]]
        if vehicle["id"] in vehicles_seen:
            issues.append(issue("RULE_BROKEN", f"/solution/routes/{r}", "the vehicle has two routes", "one_route_per_vehicle"))
        vehicles_seen.add(vehicle["id"])
        clock, here = when(route["departure"]), depot
        for s, stop in enumerate(route["stops"]):
            path = f"/solution/routes/{r}/stops/{s}"
            visit = plan.visits[stop["visit"]]
            if visit["id"] in served:
                issues.append(issue("RULE_BROKEN", path, "the visit is served twice", "each_visit_at_most_once"))
            served.setdefault(visit["id"], vehicle["id"])
            missing = set(visit.get("requiredSkills", [])) - set(vehicle.get("skills", []))
            if missing:
                issues.append(issue("RULE_BROKEN", path, f"the vehicle lacks {', '.join(sorted(missing))}", "required_skills"))
            if visit.get("preassignedVehicle", vehicle["id"]) != vehicle["id"]:
                issues.append(issue("RULE_BROKEN", path, f"the visit is preassigned to {visit['preassignedVehicle']}", "preassigned_vehicle"))
            start = when(stop["start"])
            if start < clock + plan.travel(here, visit["id"]):
                issues.append(issue("RULE_BROKEN", f"{path}/start", "the service starts before the vehicle can arrive", "times_consistent"))
            clock, here = start + plan.service(visit["id"]), visit["id"]
    for i, visit in enumerate(plan.problem["visits"]):
        if "preassignedVehicle" in visit and visit["id"] not in served:
            issues.append(issue("RULE_BROKEN", f"/input/visits/{i}", "a preassigned visit is on no route", "preassigned_vehicle"))
    return issues


def measure(plan, selection, solution):
    problem, depot = plan.problem, plan.problem["depot"]
    routes = solution["routes"]
    served = {stop["visit"] for route in routes for stop in route["stops"]}
    unassigned = [(i, v) for i, v in enumerate(problem["visits"]) if v["id"] not in served]
    distance, duration = [], []
    for route in routes:
        path = [depot, *(stop["visit"] for stop in route["stops"]), depot]
        distance += [plan.distance(a, b) for a, b in zip(path, path[1:])]
        duration.append((plan.route_return(route) - when(route["departure"])).total_seconds())
    metrics = {
        "total_distance": fsum(distance),
        "total_duration": fsum(duration),
        "vehicles_used": len(routes),
        "unassigned_visits": len(unassigned),
        "unassigned_penalty": fsum(v.get("unassignedPenalty", 0) for _, v in unassigned),
    }

    def capacity(dimension):
        places = []
        for r, route in enumerate(routes):
            load = fsum(plan.visits[stop["visit"]]["demand"][dimension] for stop in route["stops"])
            excess = load - plan.vehicles[route["vehicle"]]["capacity"][dimension]
            if excess > CAPACITY_SLACK:
                places.append({"path": f"/solution/routes/{r}", "amount": excess})
        return places

    def time_windows():
        places = []
        for r, route in enumerate(routes):
            for s, stop in enumerate(route["stops"]):
                window = plan.visits[stop["visit"]].get("timeWindow")
                if not window:
                    continue
                start = when(stop["start"])
                early = (when(window["start"]) - start).total_seconds()
                late = (start + plan.service(stop["visit"]) - when(window["end"])).total_seconds()
                amount = max(early, 0) + max(late, 0)
                if amount > 0:
                    places.append({"path": f"/solution/routes/{r}/stops/{s}", "amount": amount})
        return places

    def shifts():
        places = []
        for r, route in enumerate(routes):
            shift = plan.vehicles[route["vehicle"]].get("shift")
            if not shift:
                continue
            early = (when(shift["start"]) - when(route["departure"])).total_seconds()
            late = (plan.route_return(route) - when(shift["end"])).total_seconds()
            for bound, amount in (("start", early), ("end", late)):
                if amount > 0:
                    places.append({"path": f"/solution/routes/{r}", "amount": amount, "detail": {"shiftBound": bound}})
        return places

    def all_visits_assigned():
        return [{"path": f"/input/visits/{i}", "amount": 1} for i, _ in unassigned]

    places_of = {
        "weight_capacity": lambda: capacity("weight"),
        "volume_capacity": lambda: capacity("volume"),
        "time_windows": time_windows,
        "shifts": shifts,
        "all_visits_assigned": all_visits_assigned,
    }
    combined = fsum(o["weight"] * metrics[OBJECTIVE_METRIC[o["id"]]] / o["parameters"].get("scale", 1) for o in selection["objectives"])
    evaluated = []
    for chosen in selection["constraints"]:
        places = places_of[chosen["id"]]()
        for place in places:
            place["amount"] = number(place["amount"])
        violation = number(fsum(place["amount"] for place in places))
        penalty = None
        if chosen["hardness"] == "soft":
            penalty = metrics["unassigned_penalty"] if chosen["id"] == "all_visits_assigned" else violation
            combined += chosen["weight"] * penalty
        evaluated.append({"instanceId": chosen["instanceId"], "violation": violation, "penalty": number(penalty),
                          "locations": places, "reason": None})
    metric_list = [{"id": m["id"], "value": number(metrics[m["id"]]), "reason": None} for m in DEFINITION["metrics"]]
    return number(combined), metric_list, evaluated


OBJECTIVE_METRIC = {o["id"]: o["metric"] for o in DEFINITION["objectives"]}


def evaluate(request):
    problem = request["input"]
    selection = {"objectives": request["objectives"], "constraints": request["constraints"]}
    response = {"valid": False, "combinedObjective": None, "metrics": [], "constraints": [], "issues": []}
    issues = check_input(problem) + check_selection(selection, problem)
    solution = request.get("solution")
    if not issues and solution is not None:
        plan = Plan(problem)
        issues = check_solution(plan, solution)
        if not issues:
            combined, metrics, constraints = measure(plan, selection, solution)
            response.update(combinedObjective=combined, metrics=metrics, constraints=constraints)
    response["valid"] = not issues
    response["issues"] = issues
    return response


if __name__ == "__main__":
    json.dump(evaluate(json.load(sys.stdin)), sys.stdout, indent=2)
    sys.stdout.write("\n")
