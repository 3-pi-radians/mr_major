"""
Distance, terrain and daily-distance attributes for the timing experiments (G, H).

Rules exercised (dup_constraints version):
  R10  order.distance_km must not exceed the truck's max_distance_km
  R11  order.terrain must be one of the truck's supported_terrains
  R14  a truck's total delivery distance for the day must not exceed daily_distance_limit_km

The attributes come from their own random stream (seeded by the instance key), so the
base day - weights, deadlines, fridge needs, availability, instructions - is exactly the
day the main version's experiments generate. Only these attributes are added.

Every order is given at least one truck that may carry it under R5, R10 and R11, so no
day becomes impossible just because one order fits no truck.
"""

from __future__ import annotations
import random

from core.schema import Order, Vehicle

TERRAINS = ["urban", "rural", "hilly", "mountainous"]
ORDER_TERRAIN_WEIGHTS = [0.50, 0.25, 0.15, 0.10]
TRUCK_TERRAIN_PROB = {"urban": 1.0, "rural": 0.75, "hilly": 0.5, "mountainous": 0.25}
TRUCK_RANGE_KM = (30, 60)       # max single-delivery distance per truck
ORDER_DISTANCE_KM = (2, 50)     # some orders are beyond a short-range truck
DISTANCE_LOAD = 0.7             # total order distance / total daily-distance budget


def _trucks(vehicles: list[Vehicle], rng: random.Random) -> list[dict]:
    out = []
    for _ in vehicles:
        terr = [t for t in TERRAINS if rng.random() < TRUCK_TERRAIN_PROB[t]]
        out.append({"terrains": terr, "range": float(rng.randint(*TRUCK_RANGE_KM))})
    return out


def _can_carry(o: Order, v: Vehicle) -> bool:
    """R5 only (refrigerated / oversized); fragile is a load rule, not a truck type."""
    return all(n == "fragile" or n == v.type for n in o.needs)


def add_route_attributes(orders: list[Order], vehicles: list[Vehicle], key: str,
                         ref: dict[str, tuple[str, str]] | None = None
                         ) -> tuple[list[Order], list[Vehicle], dict]:
    """Return copies of orders and vehicles with R10/R11/R14 attributes.

    ref (Experiment H): the hidden reference plan. Each order's terrain and distance are
    then drawn so that its reference truck may carry it, and every truck's daily budget
    covers its reference orders, so the day stays solvable by construction.
    """
    rng = random.Random(f"route:{key}")
    tr = _trucks(vehicles, rng)
    vidx = {v.id: i for i, v in enumerate(vehicles)}
    o_terr, o_dist = [], []
    for o in orders:
        if ref is not None:
            home = tr[vidx[ref[o.id][0]]]
            choices = [t for t in TERRAINS if t in home["terrains"]]
            w = [ORDER_TERRAIN_WEIGHTS[TERRAINS.index(t)] for t in choices]
            terr = rng.choices(choices, weights=w)[0]
            dist = round(rng.uniform(ORDER_DISTANCE_KM[0], min(ORDER_DISTANCE_KM[1], home["range"])), 1)
        else:
            terr = rng.choices(TERRAINS, weights=ORDER_TERRAIN_WEIGHTS)[0]
            dist = round(rng.uniform(*ORDER_DISTANCE_KM), 1)
            ok = [i for i, v in enumerate(vehicles) if _can_carry(o, v)
                  and terr in tr[i]["terrains"] and dist <= tr[i]["range"]]
            fit = [i for i, v in enumerate(vehicles) if _can_carry(o, v)]
            if not ok and fit:   # give one suitable truck the terrain / range this order needs
                i = rng.choice(fit)
                if terr not in tr[i]["terrains"]:
                    tr[i]["terrains"].append(terr)
                tr[i]["range"] = max(tr[i]["range"], float(-(-dist // 1)))
        o_terr.append(terr)
        o_dist.append(dist)

    total = sum(o_dist)
    if ref is not None:
        used = {v.id: 0.0 for v in vehicles}
        for o, d in zip(orders, o_dist):
            used[ref[o.id][0]] += d
        budget = {vid: round(max(u / DISTANCE_LOAD, 1.0), 1) for vid, u in used.items()}
    else:   # share of the day's budget in proportion to the truck's weight capacity
        cap = {v.id: v.capacity * len(v.available_slots) for v in vehicles}
        day = sum(cap.values())
        budget = {vid: round(total / DISTANCE_LOAD * c / day, 1) for vid, c in cap.items()}

    new_orders = [o.model_copy(update={"terrain": t, "distance_km": d})
                  for o, t, d in zip(orders, o_terr, o_dist)]
    new_vehicles = [v.model_copy(update={
        "supported_terrains": [t for t in TERRAINS if t in tr[i]["terrains"]],
        "max_distance_km": tr[i]["range"],
        "daily_distance_limit_km": budget[v.id]}) for i, v in enumerate(vehicles)]
    info = {"total_km": round(total, 1),
            "budget_km": round(sum(budget.values()), 1),
            "distance_load": round(total / sum(budget.values()), 3)}
    return new_orders, new_vehicles, info
