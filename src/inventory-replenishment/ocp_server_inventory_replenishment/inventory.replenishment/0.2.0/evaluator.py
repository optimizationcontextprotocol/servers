"""Reference evaluator for inventory.replenishment 0.2.0.

Reads one EvaluatorRequest ({input, objectives, constraints, solution?}) as JSON on standard input
and writes one EvaluatorResponse ({valid, combinedObjective, metrics, constraints, issues}) as JSON
on standard output. Python standard library only.

It receives only input, selections and solutions that their schemas in definition.json accept:
those are checked before it runs. It checks what the schemas cannot say, then the rules, and only
then simulates the plan day by day:

  for each day t and each product:
    1. receive the order placed on day t - lead time (with lead time 0, today's order);
    2. meet the day's demand from stock, oldest units first; demand not met is lost;
    3. discard units whose shelf life ends that day;
    4. what remains is the day's closing stock, on which holding cost is charged.
"""

import json
import sys
from pathlib import Path

DEFINITION = json.loads((Path(__file__).resolve().parent / "definition.json").read_text(encoding="utf-8"))
OBJECTIVES = {o["id"]: o for o in DEFINITION["objectives"]}
CONSTRAINTS = {c["id"]: c for c in DEFINITION["constraints"]}


def issue(code, path, message, rule=None):
    found = {"code": code, "path": path, "message": message}
    if rule:
        found["rule"] = rule
    return found


def with_defaults(schema, parameters):
    filled = {name: p["default"] for name, p in schema.get("properties", {}).items() if "default" in p}
    filled.update(parameters)
    return filled


# ---------------------------------------------------------------------------------------------
# Input and selection
# ---------------------------------------------------------------------------------------------

def check_input(problem):
    """What the input schema cannot say: unique IDs, one demand per day, order days in the horizon."""
    issues = []
    days = problem["horizon_days"]
    seen = set()
    for i, product in enumerate(problem["products"]):
        if product["id"] in seen:
            issues.append(issue("DUPLICATE_ID", f"/input/products/{i}/id", f"product {product['id']} appears twice"))
        seen.add(product["id"])
        if len(product["demand"]) != days:
            issues.append(issue("HORIZON_MISMATCH", f"/input/products/{i}/demand",
                                f"{len(product['demand'])} days of demand for a horizon of {days} days"))
        for k, day in enumerate(product.get("order_days", [])):
            if day >= days:
                issues.append(issue("UNKNOWN_REFERENCE", f"/input/products/{i}/order_days/{k}",
                                    f"day {day} is outside the horizon of {days} days"))
    return issues


def check_selection(problem, objectives, constraints):
    issues = []
    for i, objective in enumerate(objectives):
        if objective["id"] not in OBJECTIVES:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/objectives/{i}/id", f"no objective {objective['id']}"))
    ids = {p["id"] for p in problem["products"]}
    for i, constraint in enumerate(constraints):
        if constraint["id"] not in CONSTRAINTS:
            issues.append(issue("UNSUPPORTED_SELECTION", f"/constraints/{i}/id", f"no constraint {constraint['id']}"))
            continue
        parameters = constraint["parameters"]
        for k, product in enumerate(parameters.get("products", [])):
            if product not in ids:
                issues.append(issue("UNKNOWN_REFERENCE", f"/constraints/{i}/parameters/products/{k}",
                                    f"no product {product}"))
        # Input the selection needs.
        if constraint["id"] == "storage_capacity":
            if "storage_capacity" not in problem:
                issues.append(issue("MISSING_REQUIRED_DATA", "/input/storage_capacity",
                                    "storage_capacity is selected but the input has no storage capacity"))
            for k, product in enumerate(problem["products"]):
                if "unit_volume" not in product:
                    issues.append(issue("MISSING_REQUIRED_DATA", f"/input/products/{k}/unit_volume",
                                        "storage_capacity is selected but the product has no unit volume"))
        if constraint["id"] == "fill_rate" and constraint["hardness"] == "soft":
            for k, product in enumerate(problem["products"]):
                if "lost_sale_cost" not in product and in_scope(product, parameters):
                    issues.append(issue("MISSING_REQUIRED_DATA", f"/input/products/{k}/lost_sale_cost",
                                        "fill_rate is selected soft but the product has no lost sale cost"))
    return issues


def in_scope(product, parameters):
    scope = parameters.get("products") or []
    return not scope or product["id"] in scope


# ---------------------------------------------------------------------------------------------
# Solution
# ---------------------------------------------------------------------------------------------

def check_solution(problem, solution):
    """The rules: each product planned once, known products only, one quantity a day, order days."""
    issues = []
    days = problem["horizon_days"]
    products = {p["id"]: p for p in problem["products"]}
    planned = set()
    for k, line in enumerate(solution["orders"]):
        product = products.get(line["product_id"])
        if product is None:
            issues.append(issue("UNKNOWN_REFERENCE", f"/solution/orders/{k}/product_id",
                                f"no product {line['product_id']}", "known_products_only"))
            continue
        if line["product_id"] in planned:
            issues.append(issue("RULE_BROKEN", f"/solution/orders/{k}",
                                f"product {line['product_id']} has a second order line", "each_product_planned_once"))
            continue
        planned.add(line["product_id"])
        if len(line["quantities"]) != days:
            issues.append(issue("RULE_BROKEN", f"/solution/orders/{k}/quantities",
                                f"{len(line['quantities'])} quantities for a horizon of {days} days",
                                "one_quantity_per_day"))
            continue
        if "order_days" in product:
            allowed = set(product["order_days"])
            for t, quantity in enumerate(line["quantities"]):
                if quantity > 0 and t not in allowed:
                    issues.append(issue("RULE_BROKEN", f"/solution/orders/{k}/quantities/{t}",
                                        f"an order on day {t}, which is not an order day", "orders_on_order_days"))
    for i, product in enumerate(problem["products"]):
        if product["id"] not in planned:
            issues.append(issue("RULE_BROKEN", f"/input/products/{i}",
                                f"product {product['id']} has no order line", "each_product_planned_once"))
    return issues


def simulate(problem, solution):
    """Runs the plan day by day and returns, per product, what happened."""
    days = problem["horizon_days"]
    plan = {line["product_id"]: line["quantities"] for line in solution["orders"]}
    runs = []
    for product in problem["products"]:
        quantities = plan[product["id"]]
        life = product.get("shelf_life_days")
        lead = product["lead_time_days"]
        batches = []  # [last day it can be sold or None, units], oldest first
        if product["initial_stock"] > 0:
            batches.append([None if life is None else life - 1, product["initial_stock"]])
        run = {"met": 0, "demanded": 0, "lost": 0, "expired": 0, "orders": 0,
               "opening": [], "closing": []}
        for t in range(days):
            if t - lead >= 0 and quantities[t - lead] > 0:
                batches.append([None if life is None else t + life - 1, quantities[t - lead]])
            run["opening"].append(sum(units for _, units in batches))
            need = product["demand"][t]
            run["demanded"] += need
            for batch in batches:
                take = min(batch[1], need)
                batch[1] -= take
                need -= take
                run["met"] += take
                if need == 0:
                    break
            run["lost"] += need
            run["expired"] += sum(units for last, units in batches if last == t)
            batches = [b for b in batches if b[1] > 0 and b[0] != t]
            run["closing"].append(sum(units for _, units in batches))
        run["orders"] = sum(1 for q in quantities if q > 0)
        runs.append(run)
    return runs


def fill_rate(met, demanded):
    return 1 if demanded == 0 else met / demanded


def cover(stock, following):
    """Days of following demand the stock covers; None when it covers every remaining day."""
    days = 0
    for need in following:
        if stock >= need:
            stock -= need
            days += 1
        else:
            return days + stock / need
    return None


def measure(problem, objectives, constraints, solution):
    products = problem["products"]
    runs = simulate(problem, solution)
    ordering = sum(run["orders"] * p["order_cost"] for p, run in zip(products, runs))
    holding = sum(sum(run["closing"]) * p["holding_cost"] for p, run in zip(products, runs))
    waste = sum(run["expired"] * p["unit_price"] for p, run in zip(products, runs))
    met = sum(run["met"] for run in runs)
    demanded = sum(run["demanded"] for run in runs)
    volumes = None
    if all("unit_volume" in p for p in products):
        volumes = [sum(run["opening"][t] * p["unit_volume"] for p, run in zip(products, runs))
                   for t in range(problem["horizon_days"])]
    values = {
        "total_cost": ordering + holding + waste,
        "ordering_cost": ordering,
        "holding_cost": holding,
        "waste_cost": waste,
        "lost_sales": sum(run["lost"] for run in runs),
        "fill_rate": fill_rate(met, demanded),
        "expired_units": sum(run["expired"] for run in runs),
        "order_count": sum(run["orders"] for run in runs),
        "peak_storage_volume": None if volumes is None else max(volumes),
    }
    metrics = []
    for m in DEFINITION["metrics"]:
        value = values[m["id"]]
        reason = "a product has no unit_volume" if value is None else None
        metrics.append({"id": m["id"], "value": value, "reason": reason})

    combined = 0
    for objective in objectives:
        parameters = with_defaults(OBJECTIVES[objective["id"]]["parametersSchema"], objective["parameters"])
        metric = OBJECTIVES[objective["id"]]["metric"]
        combined += objective["weight"] * values[metric] / parameters["scale"]

    evaluated = []
    for constraint in constraints:
        parameters = with_defaults(CONSTRAINTS[constraint["id"]]["parametersSchema"], constraint["parameters"])
        locations, penalty = [], None
        if constraint["id"] == "fill_rate":
            penalty = 0
            for i, (p, run) in enumerate(zip(products, runs)):
                if not in_scope(p, parameters):
                    continue
                short = parameters["minimum"] - fill_rate(run["met"], run["demanded"])
                if short > 0:
                    locations.append({"path": f"/input/products/{i}", "amount": short})
                    if constraint["hardness"] == "soft":
                        penalty += short * run["demanded"] * p["lost_sale_cost"]
        elif constraint["id"] == "days_of_stock":
            for i, (p, run) in enumerate(zip(products, runs)):
                for t, stock in enumerate(run["closing"]):
                    days = cover(stock, p["demand"][t + 1:])
                    if days is not None and days < parameters["minimum_days"]:
                        locations.append({"path": f"/input/products/{i}",
                                          "amount": parameters["minimum_days"] - days, "detail": {"day": t}})
        elif constraint["id"] == "storage_capacity":
            for t, volume in enumerate(volumes):
                if volume > problem["storage_capacity"]:
                    locations.append({"path": "/input/storage_capacity",
                                      "amount": volume - problem["storage_capacity"], "detail": {"day": t}})
        elif constraint["id"] == "waste_limit":
            for i, run in enumerate(runs):
                if run["expired"] > parameters["maximum"]:
                    locations.append({"path": f"/input/products/{i}", "amount": run["expired"] - parameters["maximum"]})
        violation = sum(location["amount"] for location in locations)
        if constraint["hardness"] == "soft":
            if penalty is None:
                penalty = violation
            combined += constraint["weight"] * penalty
        else:
            penalty = None
        evaluated.append({"instanceId": constraint["instanceId"], "violation": violation, "penalty": penalty,
                          "locations": locations, "reason": None})
    return combined, metrics, evaluated


def evaluate(request):
    problem = request["input"]
    objectives, constraints = request["objectives"], request["constraints"]
    solution = request.get("solution")
    response = {"valid": False, "combinedObjective": None, "metrics": [], "constraints": [], "issues": []}
    issues = check_input(problem) + check_selection(problem, objectives, constraints)
    if not issues and solution is not None:
        issues = check_solution(problem, solution)
    response["issues"] = issues
    response["valid"] = not issues
    if not issues and solution is not None:
        combined, metrics, evaluated = measure(problem, objectives, constraints, solution)
        response.update(combinedObjective=combined, metrics=metrics, constraints=evaluated)
    return response


if __name__ == "__main__":
    json.dump(evaluate(json.load(sys.stdin)), sys.stdout, indent=2)
    sys.stdout.write("\n")
