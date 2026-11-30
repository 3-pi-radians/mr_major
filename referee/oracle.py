"""
Ground-truth oracle for UNSAT verification.

Two independent methods:
1. Backtracking search — exhaustive for small cases (up to ~12-15 orders).
2. OR-Tools CP-SAT — independent second solver for larger cases.

Used only by the referee, never inside the pipeline being evaluated.
"""

from __future__ import annotations
from itertools import product

from core.schema import Order, Vehicle, VALID_SLOTS, VEHICLE_TYPE_NEEDS, FRAGILE_MAX_LOAD, AnyConstraint
from referee.checker import check_plan, CheckResult


def _all_valid_assignments(
    orders: list[Order],
    vehicles: list[Vehicle],
) -> list[dict[str, tuple[str, str]]]:
    """Enumerate all possible assignment dicts (ignoring constraints)."""
    choices = [(v.id, t) for v in vehicles for t in VALID_SLOTS]
    result = []
    for combo in product(choices, repeat=len(orders)):
        plan = {orders[i].id: combo[i] for i in range(len(orders))}
        result.append(plan)
    return result


def backtrack_oracle(
    orders: list[Order],
    vehicles: list[Vehicle],
    gold_constraints: list[AnyConstraint],
) -> tuple[bool, dict[str, tuple[str, str]] | None]:
    """
    Returns (feasible, plan_or_None).
    Feasible = True if any assignment passes the checker.
    Only practical for up to ~12 orders (15^12 ≈ 1.5e14 would be too slow;
    in practice the domain is much smaller: 2-3 vehicles × 4-6 slots).
    """
    for plan in _all_valid_assignments(orders, vehicles):
        result = check_plan(plan, orders, vehicles, gold_constraints)
        if result.valid:
            return True, plan
    return False, None


def ortools_oracle(
    orders: list[Order],
    vehicles: list[Vehicle],
    gold_constraints: list[AnyConstraint],
) -> tuple[bool, dict[str, tuple[str, str]] | None]:
    """
    Uses Google OR-Tools CP-SAT as an independent second solver.
    Returns (feasible, plan_or_None).
    """
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    slots = VALID_SLOTS
    slot_idx = {s: i for i, s in enumerate(slots)}

    # x[o, v, t] = 1 iff order o assigned to vehicle v at slot t
    x: dict[tuple[str, str, str], cp_model.IntVar] = {}
    for o in orders:
        for v in vehicles:
            for t in slots:
                x[(o.id, v.id, t)] = model.new_bool_var(f"x_{o.id}_{v.id}_{t}")

    # Same rule semantics as core/solver.py and referee/checker.py, written independently.
    from core.schema import (
        PrecedenceConstraint, ForbiddenVehicleConstraint, RequiredVehicleConstraint,
        ForbiddenSlotConstraint, VehicleUnavailableConstraint, DeadlineConstraint,
        TimeWindowConstraint, UrgentDeliveryConstraint, ChangeDeadlineConstraint,
    )

    # CP-SAT is integer-only: weights and capacities in hundredths of a kg
    W = {o.id: round(o.weight * 100) for o in orders}
    C = {v.id: round(v.capacity * 100) for v in vehicles}

    def load(vid: str, t: str) -> cp_model.LinearExprT:
        return sum(W[o.id] * x[(o.id, vid, t)] for o in orders)

    def slot_var(oid: str) -> cp_model.LinearExprT:
        return sum(slot_idx[t] * x[(oid, v.id, t)] for v in vehicles for t in slots)

    # R1
    for o in orders:
        model.add_exactly_one(x[(o.id, v.id, t)] for v in vehicles for t in slots)

    # R2
    for v in vehicles:
        for t in slots:
            model.add(load(v.id, t) <= C[v.id])

    # R3
    for o in orders:
        for v in vehicles:
            for t in slots:
                if t not in v.available_slots:
                    model.add(x[(o.id, v.id, t)] == 0)

    # R4: a dispatcher DEADLINE / CHANGE_DEADLINE replaces the order's own deadline and window
    deadline_overrides: dict[str, str] = {}
    for uc in gold_constraints:
        if isinstance(uc, ChangeDeadlineConstraint):
            deadline_overrides[uc.order] = uc.new_deadline
        elif isinstance(uc, DeadlineConstraint):
            deadline_overrides[uc.order] = uc.slot
    for o in orders:
        deadline = deadline_overrides.get(o.id, o.deadline)
        for v in vehicles:
            for t in slots:
                if deadline and slot_idx[t] > slot_idx[deadline]:
                    model.add(x[(o.id, v.id, t)] == 0)
                if o.time_window and o.id not in deadline_overrides:
                    early, late = o.time_window
                    if slot_idx[t] < slot_idx[early] or slot_idx[t] > slot_idx[late]:
                        model.add(x[(o.id, v.id, t)] == 0)

    # R5
    for o in orders:
        for need in o.needs:
            if need not in VEHICLE_TYPE_NEEDS:
                continue
            for v in vehicles:
                if need not in v.type:
                    for t in slots:
                        model.add(x[(o.id, v.id, t)] == 0)

    # R10: maximum delivery distance
    for o in orders:
        if o.distance_km is None:
            continue

        for v in vehicles:
            if v.max_distance_km is None:
                continue

            if o.distance_km > v.max_distance_km:
                for t in slots:
                    model.add(x[(o.id, v.id, t)] == 0)

    # R11: terrain compatibility
    for o in orders:
        if o.terrain is None:
            continue

        for v in vehicles:
            if o.terrain not in v.supported_terrains:
                for t in slots:
                    model.add(x[(o.id, v.id, t)] == 0)

    # R14: daily distance budget per vehicle
    DISTANCE_SCALE = 1000  # Represent distances in meters (km * 1000)

    for v in vehicles:
        if v.daily_distance_limit_km is None:
            continue

        distance_terms = []

        for o in orders:
            # Unknown distance cannot be assumed to be zero
            if o.distance_km is None:
                for t in slots:
                    model.add(x[(o.id, v.id, t)] == 0)
                continue

            distance_scaled = round(o.distance_km * DISTANCE_SCALE)

            for t in slots:
                distance_terms.append(
                    distance_scaled * x[(o.id, v.id, t)]
                )

        daily_limit_scaled = round(
            v.daily_distance_limit_km * DISTANCE_SCALE
        )

        if distance_terms:
            model.add(sum(distance_terms) <= daily_limit_scaled)

    # R6: an urgent order's own deadline holds even if a change request extends it
    for o in orders:
        if o.priority == "urgent" and o.deadline:
            model.add(slot_var(o.id) <= slot_idx[o.deadline])

    # R9: fragile handling (100 * load <= percent * capacity keeps it integer)
    pct = round(FRAGILE_MAX_LOAD * 100)
    for f in (o for o in orders if "fragile" in o.needs):
        for v in vehicles:
            for t in slots:
                model.add(100 * load(v.id, t) <= pct * C[v.id]).only_enforce_if(x[(f.id, v.id, t)])
                for g in orders:
                    if g.id != f.id and "oversized" in g.needs:
                        model.add(x[(f.id, v.id, t)] + x[(g.id, v.id, t)] <= 1)

    # Gold user constraints
    for uc in gold_constraints:
        if isinstance(uc, PrecedenceConstraint):
            model.add(slot_var(uc.before) < slot_var(uc.after))
        elif isinstance(uc, ForbiddenVehicleConstraint):
            for t in slots:
                model.add(x[(uc.order, uc.vehicle, t)] == 0)
        elif isinstance(uc, RequiredVehicleConstraint):
            model.add(sum(x[(uc.order, uc.vehicle, t)] for t in slots) == 1)
        elif isinstance(uc, ForbiddenSlotConstraint):
            for v in vehicles:
                model.add(x[(uc.order, v.id, uc.slot)] == 0)
        elif isinstance(uc, VehicleUnavailableConstraint):
            for o in orders:
                model.add(x[(o.id, uc.vehicle, uc.slot)] == 0)
        elif isinstance(uc, TimeWindowConstraint):
            model.add(slot_var(uc.order) >= slot_idx[uc.earliest])
            model.add(slot_var(uc.order) <= slot_idx[uc.latest])
        elif isinstance(uc, (DeadlineConstraint, ChangeDeadlineConstraint)):
            dl = uc.slot if isinstance(uc, DeadlineConstraint) else uc.new_deadline
            model.add(slot_var(uc.order) <= slot_idx[dl])
        elif isinstance(uc, UrgentDeliveryConstraint):
            model.add(slot_var(uc.order) <= slot_idx[uc.deadline])

    solver = cp_model.CpSolver()
    status = solver.solve(model)

    if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        plan: dict[str, tuple[str, str]] = {}
        for o in orders:
            for v in vehicles:
                for t in slots:
                    if solver.value(x[(o.id, v.id, t)]):
                        plan[o.id] = (v.id, t)
                        break
        return True, plan

    return False, None
