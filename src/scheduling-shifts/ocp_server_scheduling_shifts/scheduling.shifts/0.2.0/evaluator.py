"""Reference evaluator for scheduling.shifts 0.2.0.

Reads an EvaluatorRequest ({input, objectives, constraints, solution?}) as JSON on standard input and
writes an EvaluatorResponse ({valid, combinedObjective, metrics, constraints, issues}) as JSON on
standard output. Python standard library only.

The input, the solution and the selection's parameters are assumed to satisfy the definition's
JSON Schemas, which are checked before this program runs; it checks what the schemas cannot. In
order: the input's references, dates and duplicates; the selection against the definition's
objectives and constraints; the data the selection needs; and, given a solution, the rules. Only a
valid request with a solution is measured.

Times are local clock times without a time zone: every date has 24 hours. A shift belongs to the
date it starts on; one that ends at or before its start time ends the next day.
"""

import datetime
import json
import sys
from pathlib import Path

DEFINITION = json.loads((Path(__file__).resolve().parent / "definition.json").read_text(encoding="utf-8"))
OBJECTIVES = {o["id"]: o for o in DEFINITION["objectives"]}
CONSTRAINTS = {c["id"]: c for c in DEFINITION["constraints"]}
EMPLOYEE_SCOPED = ("min_rest", "max_consecutive_working_days", "max_shifts_per_week")


def issue(code, path, message, rule=None):
    found = {"code": code, "path": path, "message": message}
    if rule:
        found["rule"] = rule
    return found


# --- The input ---------------------------------------------------------------------------------

def day(text):
    return datetime.date.fromisoformat(text)


def clock(text):
    hours, minutes = text.split(":")
    return int(hours) * 60 + int(minutes)


def horizon_dates(problem):
    start, end = day(problem["horizon"]["start"]), day(problem["horizon"]["end"])
    return [start + datetime.timedelta(days=n) for n in range((end - start).days + 1)]


def check_input(problem):
    """What the schema cannot say: duplicates, references and dates."""
    issues = []
    for kind in ("employees", "shiftTypes"):
        seen = set()
        for i, item in enumerate(problem[kind]):
            if item["id"] in seen:
                issues.append(issue("DUPLICATE_ID", f"/input/{kind}/{i}/id", f"{item['id']} appears twice in {kind}"))
            seen.add(item["id"])
    start, end = day(problem["horizon"]["start"]), day(problem["horizon"]["end"])
    if end < start:
        issues.append(issue("DATE_OUT_OF_RANGE", "/input/horizon/end", "the horizon ends before it starts"))
        return issues
    employees = {e["id"] for e in problem["employees"]}
    shifts = {s["id"] for s in problem["shiftTypes"]}

    def known(path, value, names, what):
        if value is not None and value not in names:
            issues.append(issue("UNKNOWN_REFERENCE", path, f"{value} is not {what} in the input"))

    def within(path, text):
        if not start <= day(text) <= end:
            issues.append(issue("DATE_OUT_OF_RANGE", path, f"{text} is outside the horizon"))

    for i, row in enumerate(problem.get("coverage", [])):
        known(f"/input/coverage/{i}/shiftType", row["shiftType"], shifts, "a shift type")
        for j, text in enumerate(row.get("dates", [])):
            within(f"/input/coverage/{i}/dates/{j}", text)
        if "max" in row and row["max"] < row["min"]:
            issues.append(issue("MAX_BELOW_MIN", f"/input/coverage/{i}/max", "the row's max is below its min"))
    for list_name in ("requests", "fixed", "history"):
        pairs = set()
        for i, row in enumerate(problem.get(list_name, [])):
            base = f"/input/{list_name}/{i}"
            known(f"{base}/employee", row["employee"], employees, "an employee")
            known(f"{base}/shift", row["shift"], shifts, "a shift type")
            if list_name == "history":
                if day(row["date"]) >= start:
                    issues.append(issue("DATE_OUT_OF_RANGE", f"{base}/date", f"{row['date']} is not before the horizon"))
            else:
                within(f"{base}/date", row["date"])
            if list_name != "requests":
                if (row["employee"], row["date"]) in pairs:
                    issues.append(issue("DUPLICATE_ENTRY", base, f"a second entry for {row['employee']} on {row['date']}"))
                pairs.add((row["employee"], row["date"]))
    return issues


# --- The selection -----------------------------------------------------------------------------

def check_selection(problem, objectives, constraints):
    issues = []
    seen = set()
    for i, o in enumerate(objectives):
        if o["id"] not in OBJECTIVES:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/objectives/{i}", f"{o['id']} is not an objective of this problem"))
            continue
        if o["id"] in seen:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/objectives/{i}", f"{o['id']} is selected twice"))
        seen.add(o["id"])
    employees = {e["id"] for e in problem["employees"]}
    for i, c in enumerate(constraints):
        if c["id"] not in CONSTRAINTS:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/constraints/{i}", f"{c['id']} is not a constraint of this problem"))
            continue
        if c["id"] in EMPLOYEE_SCOPED:
            for j, name in enumerate(c.get("parameters", {}).get("employees", [])):
                if name not in employees:
                    issues.append(issue("UNKNOWN_REFERENCE", f"/constraints/{i}/parameters/employees/{j}", f"{name} is not an employee in the input"))
    return issues


def check_needed_data(problem, objectives, constraints):
    """Data a selection needs: hourly costs for labor cost, coverage rows, weights of soft requests."""
    issues = []
    if any(o["id"] == "minimize_labor_cost" for o in objectives):
        for i, e in enumerate(problem["employees"]):
            if "hourlyCost" not in e:
                issues.append(issue("MISSING_REQUIRED_DATA", f"/input/employees/{i}/hourlyCost", "minimize_labor_cost needs every employee's hourly cost"))
    if any(c["id"] == "coverage" for c in constraints) and "coverage" not in problem:
        issues.append(issue("MISSING_REQUIRED_DATA", "/input/coverage", "the coverage constraint needs coverage rows"))
    if any(c["id"] == "honor_requests" and c["hardness"] == "soft" for c in constraints):
        for i, r in enumerate(problem.get("requests", [])):
            if "weight" not in r:
                issues.append(issue("MISSING_REQUIRED_DATA", f"/input/requests/{i}/weight", "a soft honor_requests needs every request's weight"))
    return issues


# --- The solution and the rules ----------------------------------------------------------------

def check_solution(problem, solution):
    """The rules: every employee and date once, known IDs, no overlap, fixed entries held."""
    issues = []
    employees = [e["id"] for e in problem["employees"]]
    shifts = {s["id"] for s in problem["shiftTypes"]}
    dates = [d.isoformat() for d in horizon_dates(problem)]
    rows = {}
    for r, row in enumerate(solution["schedule"]):
        if row["employee"] not in employees:
            issues.append(issue("UNKNOWN_REFERENCE", f"/solution/schedule/{r}/employee", f"{row['employee']} is not an employee in the input", "known_ids_only"))
            continue
        if row["employee"] in rows:
            issues.append(issue("RULE_BROKEN", f"/solution/schedule/{r}", f"a second row for {row['employee']}", "each_employee_each_date_once"))
            continue
        rows[row["employee"]] = r
        listed = [entry["date"] for entry in row["days"]]
        if listed != dates:
            j = next((j for j, (a, b) in enumerate(zip(listed, dates)) if a != b), None)
            if j is not None:
                issues.append(issue("RULE_BROKEN", f"/solution/schedule/{r}/days/{j}", f"expected {dates[j]} here", "each_employee_each_date_once"))
            else:
                issues.append(issue("RULE_BROKEN", f"/solution/schedule/{r}/days", f"expected the horizon's {len(dates)} dates", "each_employee_each_date_once"))
        for j, entry in enumerate(row["days"]):
            if entry["shift"] is not None and entry["shift"] not in shifts:
                issues.append(issue("UNKNOWN_REFERENCE", f"/solution/schedule/{r}/days/{j}/shift", f"{entry['shift']} is not a shift type in the input", "known_ids_only"))
    for i, name in enumerate(employees):
        if name not in rows:
            issues.append(issue("RULE_BROKEN", f"/input/employees/{i}", f"{name} has no row", "each_employee_each_date_once"))
    if issues:
        return issues

    for name, shifts_worked in worked(problem, solution).items():
        for earlier, later in zip(shifts_worked, shifts_worked[1:]):
            if later["start"] < earlier["end"] and later["path"]:
                issues.append(issue("RULE_BROKEN", later["path"], f"{name}'s shift starts before the previous one ends", "no_overlapping_shifts"))
    for i, fixed in enumerate(problem.get("fixed", [])):
        r = rows[fixed["employee"]]
        j = dates.index(fixed["date"])
        if solution["schedule"][r]["days"][j]["shift"] != fixed["shift"]:
            issues.append(issue("RULE_BROKEN", f"/solution/schedule/{r}/days/{j}", f"fixed by /input/fixed/{i}", "fixed_assignments_held"))
    return issues


def worked(problem, solution):
    """Each employee's shifts, history first, in time order: start and end in minutes, the path, the date."""
    kinds = {s["id"]: (clock(s["start"]), clock(s["end"])) for s in problem["shiftTypes"]}

    def shift(date_text, kind, path):
        start, end = kinds[kind]
        base = day(date_text).toordinal() * 1440
        return {"start": base + start, "end": base + end + (1440 if end <= start else 0),
                "minutes": end - start + (1440 if end <= start else 0), "path": path, "date": day(date_text)}

    out = {e["id"]: [] for e in problem["employees"]}
    for h in problem.get("history", []):
        if h["shift"] is not None:
            out[h["employee"]].append(shift(h["date"], h["shift"], None))
    for r, row in enumerate(solution["schedule"]):
        for j, entry in enumerate(row["days"]):
            if entry["shift"] is not None:
                out[row["employee"]].append(shift(entry["date"], entry["shift"], f"/solution/schedule/{r}/days/{j}"))
    for shifts in out.values():
        shifts.sort(key=lambda s: s["start"])
    return out


# --- Measuring ---------------------------------------------------------------------------------

def in_scope(parameters, name):
    chosen = parameters.get("employees", [])
    return not chosen or name in chosen


def measure_coverage(problem, solution, parameters):
    dates = horizon_dates(problem)
    count = {}
    for row in solution["schedule"]:
        for entry in row["days"]:
            if entry["shift"] is not None:
                count[(entry["date"], entry["shift"])] = count.get((entry["date"], entry["shift"]), 0) + 1
    locations = []
    for i, row in enumerate(problem.get("coverage", [])):
        for text in row.get("dates", [d.isoformat() for d in dates]):
            n = count.get((text, row["shiftType"]), 0)
            amount = max(0, row["min"] - n) + (max(0, n - row["max"]) if "max" in row else 0)
            if amount:
                locations.append({"path": f"/input/coverage/{i}", "amount": amount, "detail": {"date": text}})
    return locations


def measure_min_rest(problem, solution, parameters):
    locations = []
    for name, shifts in worked(problem, solution).items():
        if not in_scope(parameters, name):
            continue
        for earlier, later in zip(shifts, shifts[1:]):
            short = parameters["minutes"] - (later["start"] - earlier["end"])
            if later["path"] and short > 0:
                locations.append({"path": later["path"], "amount": short})
    return locations


def measure_max_consecutive(problem, solution, parameters):
    dates = horizon_dates(problem)
    locations = []
    for name, shifts in worked(problem, solution).items():
        if not in_scope(parameters, name):
            continue
        working = {s["date"] for s in shifts}
        last_path = {s["date"]: s["path"] for s in shifts if s["path"]}
        for d in dates:
            if d not in working or (d + datetime.timedelta(days=1) in working and d != dates[-1]):
                continue
            length = 0
            while d - datetime.timedelta(days=length) in working:
                length += 1
            if length > parameters["days"]:
                locations.append({"path": last_path[d], "amount": length - parameters["days"]})
    return locations


def measure_max_per_week(problem, solution, parameters):
    dates = horizon_dates(problem)
    weeks = [dates[k:k + 7] for k in range(0, len(dates), 7)]
    rows = {row["employee"]: r for r, row in enumerate(solution["schedule"])}
    locations = []
    for employee in problem["employees"]:
        if not in_scope(parameters, employee["id"]):
            continue
        r = rows[employee["id"]]
        row = solution["schedule"][r]
        working = {entry["date"] for entry in row["days"] if entry["shift"] is not None}
        for week in weeks:
            n = sum(1 for d in week if d.isoformat() in working)
            if n > parameters["shifts"]:
                locations.append({"path": f"/solution/schedule/{r}", "amount": n - parameters["shifts"],
                                  "detail": {"from": week[0].isoformat(), "to": week[-1].isoformat()}})
    return locations


def measure_requests(problem, solution):
    held = {(row["employee"], entry["date"]): entry["shift"] for row in solution["schedule"] for entry in row["days"]}
    return [(k, r) for k, r in enumerate(problem.get("requests", [])) if held[(r["employee"], r["date"])] != r["shift"]]


def hours_per_employee(problem, solution):
    return {name: sum(s["minutes"] for s in shifts if s["path"]) / 60 for name, shifts in worked(problem, solution).items()}


def measure(problem, objectives, constraints, solution):
    hours = hours_per_employee(problem, solution)
    costs = {e["id"]: e.get("hourlyCost") for e in problem["employees"]}
    missing = [name for name, cost in costs.items() if cost is None]
    if missing:
        labor = {"id": "labor_cost", "value": None, "reason": f"no hourly cost for {', '.join(missing)}"}
    else:
        labor = {"id": "labor_cost", "value": sum(hours[n] * costs[n] for n in hours), "reason": None}
    spread = {"id": "workload_spread", "value": max(hours.values()) - min(hours.values()), "reason": None}
    metrics = [labor, spread]
    value = {"minimize_labor_cost": labor["value"], "minimize_workload_spread": spread["value"]}
    combined = sum(o["weight"] * value[o["id"]] / o.get("parameters", {}).get("scale", 1) for o in objectives)

    results = []
    for c in constraints:
        p = c.get("parameters", {})
        if c["id"] == "honor_requests":
            unmet = measure_requests(problem, solution)
            locations = [{"path": f"/input/requests/{k}", "amount": 1} for k, _ in unmet]
            violation = len(unmet)
            penalty = sum(r["weight"] for _, r in unmet) if c["hardness"] == "soft" else None
        else:
            locations = {"coverage": measure_coverage, "min_rest": measure_min_rest,
                         "max_consecutive_working_days": measure_max_consecutive,
                         "max_shifts_per_week": measure_max_per_week}[c["id"]](problem, solution, p)
            violation = sum(loc["amount"] for loc in locations)
            penalty = violation if c["hardness"] == "soft" else None
        if penalty is not None:
            combined += c["weight"] * penalty
        results.append({"instanceId": c["instanceId"], "violation": violation, "penalty": penalty,
                        "locations": locations, "reason": None})
    return combined, metrics, results


def evaluate(request):
    problem = request["input"]
    objectives, constraints = request["objectives"], request["constraints"]
    solution = request.get("solution")
    response = {"valid": False, "combinedObjective": None, "metrics": [], "constraints": [], "issues": []}
    found = check_input(problem)
    if not found:
        found = check_selection(problem, objectives, constraints)
    if not found:
        found = check_needed_data(problem, objectives, constraints)
    if not found and solution is not None:
        found = check_solution(problem, solution)
    response["issues"] = found
    response["valid"] = not found
    if not found and solution is not None:
        combined, metrics, results = measure(problem, objectives, constraints, solution)
        response.update(combinedObjective=combined, metrics=metrics, constraints=results)
    return response


if __name__ == "__main__":
    json.dump(evaluate(json.load(sys.stdin)), sys.stdout, indent=2)
    sys.stdout.write("\n")
