"""Write the synthetic example inputs in this folder. Every number comes from a fixed seed; no real place or
company is behind them.

    uv run python examples/generate.py
"""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, datetime, timedelta
from pathlib import Path

HERE = Path(__file__).parent
DAY = datetime(2030, 3, 4, tzinfo=UTC)
SPEED_M_PER_S = 8  # about 29 km/h in town


def at(hour: float) -> str:
    return (DAY + timedelta(hours=hour)).isoformat().replace("+00:00", "Z")


def matrix(points: dict[str, tuple[float, float]]) -> dict:
    nodes = list(points)
    distances = [[round(math.dist(points[a], points[b])) for b in nodes] for a in nodes]
    durations = [[math.ceil(d / SPEED_M_PER_S) for d in row] for row in distances]
    return {"nodes": nodes, "distances": distances, "durations": durations}


def city_deliveries() -> dict:
    """Twelve deliveries, three vans, one with a refrigerated box; every visit fits."""
    rng = random.Random(20300304)
    points = {"depot": (0.0, 0.0)}
    visits = []
    for i in range(1, 13):
        vid = f"stop-{i:02d}"
        points[vid] = (rng.uniform(-6000, 6000), rng.uniform(-6000, 6000))
        visit = {
            "id": vid,
            "demand": {"weight": rng.choice([40, 60, 80, 120, 150]), "volume": rng.choice([0.2, 0.4, 0.6, 0.8])},
            "serviceTime": rng.choice([180, 300, 420]),
        }
        if i % 3 == 0:
            start = rng.choice([9, 10, 11, 13])
            visit["timeWindow"] = {"start": at(start), "end": at(start + 2)}
        if i in (4, 9):
            visit["requiredSkills"] = ["refrigerated"]
        if i == 7:
            visit["preassignedVehicle"] = "van-b"
        visits.append(visit)
    vehicles = [
        {"id": "van-a", "capacity": {"weight": 500, "volume": 3}, "shift": {"start": at(8), "end": at(16)}},
        {"id": "van-b", "capacity": {"weight": 500, "volume": 3}, "shift": {"start": at(8), "end": at(16)}},
        {
            "id": "van-c",
            "capacity": {"weight": 400, "volume": 2.5},
            "shift": {"start": at(9), "end": at(15)},
            "skills": ["refrigerated"],
        },
    ]
    return {"depot": "depot", "vehicles": vehicles, "visits": visits, "matrix": matrix(points)}


def too_many_visits() -> dict:
    """Ten pickups and one small truck that cannot take them all; each visit says what leaving it costs."""
    rng = random.Random(20300305)
    points = {"depot": (0.0, 0.0)}
    visits = []
    for i in range(1, 11):
        vid = f"pickup-{i:02d}"
        points[vid] = (rng.uniform(-4000, 4000), rng.uniform(-4000, 4000))
        visits.append(
            {
                "id": vid,
                "demand": {"weight": rng.choice([100, 150, 200])},
                "serviceTime": 240,
                "unassignedPenalty": rng.choice([500, 1000, 4000]),
            }
        )
    vehicles = [{"id": "truck-1", "capacity": {"weight": 800}, "shift": {"start": at(8), "end": at(12)}}]
    return {"depot": "depot", "currency": "EUR", "vehicles": vehicles, "visits": visits, "matrix": matrix(points)}


if __name__ == "__main__":
    for name, build in (("city-deliveries", city_deliveries), ("too-many-visits", too_many_visits)):
        (HERE / f"{name}.json").write_text(json.dumps(build(), indent=2) + "\n")
