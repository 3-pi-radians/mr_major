from core.data_validator import validate_orders, validate_fleet
from core.solver import solve
from referee.checker import check_plan
from referee.oracle import backtrack_oracle, ortools_oracle


SLOTS = ["9AM", "11AM", "1PM", "3PM"]


def run_test(
    name,
    orders_raw,
    fleet_raw,
    expected_feasible,
    expected_vehicle=None,
):
    print(f"\n{'=' * 70}")
    print(f"EXPERIMENT: {name}")
    print("=" * 70)

    # --------------------------------------------------
    # Validate input data
    # --------------------------------------------------
    orders, order_validation = validate_orders(orders_raw)
    vehicles, fleet_validation = validate_fleet(fleet_raw)

    if not order_validation.ok:
        print("Order validation failed:")
        print(order_validation)
        raise AssertionError("Invalid experiment order data")

    if not fleet_validation.ok:
        print("Fleet validation failed:")
        print(fleet_validation)
        raise AssertionError("Invalid experiment fleet data")

    # --------------------------------------------------
    # 1. Z3 Solver
    # --------------------------------------------------
    result = solve(orders, vehicles, [])

    print("\n--- Z3 Solver ---")
    print(f"Feasible: {result.feasible}")
    print(f"Plan: {result.plan}")
    print(f"UNSAT core: {result.unsat_core_labels}")

    assert result.feasible == expected_feasible, (
        f"Z3 expected feasible={expected_feasible}, "
        f"got {result.feasible}"
    )

    # --------------------------------------------------
    # 2. Referee
    # --------------------------------------------------
    if result.feasible:
        referee_result = check_plan(
            result.plan,
            orders,
            vehicles,
            [],
        )

        print("\n--- Referee ---")
        print(f"Valid: {referee_result.valid}")
        print(f"Violations: {referee_result.violations}")

        assert referee_result.valid, (
            "Referee rejected the Z3-generated plan!"
        )

        if expected_vehicle:
            actual_vehicle = result.plan["O1"][0]

            assert actual_vehicle == expected_vehicle, (
                f"Expected Z3 to select {expected_vehicle}, "
                f"but selected {actual_vehicle}"
            )

    # --------------------------------------------------
    # 3. Backtracking Oracle
    # --------------------------------------------------
    backtrack_feasible, backtrack_plan = backtrack_oracle(
        orders,
        vehicles,
        [],
    )

    print("\n--- Backtracking Oracle ---")
    print(f"Feasible: {backtrack_feasible}")
    print(f"Plan: {backtrack_plan}")

    assert backtrack_feasible == expected_feasible, (
        "Backtracking Oracle returned an unexpected result"
    )

    if backtrack_feasible:
        backtrack_check = check_plan(
            backtrack_plan,
            orders,
            vehicles,
            [],
        )

        assert backtrack_check.valid, (
            "Backtracking Oracle returned an invalid plan!"
        )

    # --------------------------------------------------
    # 4. CP-SAT Oracle
    # --------------------------------------------------
    cp_feasible, cp_plan = ortools_oracle(
        orders,
        vehicles,
        [],
    )

    print("\n--- CP-SAT Oracle ---")
    print(f"Feasible: {cp_feasible}")
    print(f"Plan: {cp_plan}")

    assert cp_feasible == expected_feasible, (
        "CP-SAT Oracle returned an unexpected result"
    )

    if cp_feasible:
        cp_check = check_plan(
            cp_plan,
            orders,
            vehicles,
            [],
        )

        assert cp_check.valid, (
            "CP-SAT Oracle returned an invalid plan!"
        )

    # --------------------------------------------------
    # Final agreement
    # --------------------------------------------------
    assert (
        result.feasible
        == backtrack_feasible
        == cp_feasible
    ), "The reasoning systems disagree!"

    print("\n" + "=" * 70)
    print(f"RESULT: {name} PASSED")
    print("=" * 70)

# ============================================================
# EXPERIMENT A: DISTANCE CONSTRAINT
# ============================================================

run_test(
    name="Distance constraint",
    orders_raw=[
        {
            "id": "O1",
            "weight": 10,
            "distance_km": 40,
        }
    ],
    fleet_raw=[
        {
            "id": "V_SHORT",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 20,
            "supported_terrains": ["urban", "rural"],
        },
        {
            "id": "V_LONG",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 60,
            "supported_terrains": ["urban", "rural"],
        },
    ],
    expected_feasible=True,
    expected_vehicle="V_LONG",
)


# ============================================================
# EXPERIMENT B: TERRAIN CONSTRAINT
# ============================================================

run_test(
    name="Terrain constraint",
    orders_raw=[
        {
            "id": "O1",
            "weight": 10,
            "terrain": "hilly",
        }
    ],
    fleet_raw=[
        {
            "id": "V_URBAN",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "supported_terrains": ["urban", "rural"],
        },
        {
            "id": "V_HILL",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "supported_terrains": ["hilly", "mountainous"],
        },
    ],
    expected_feasible=True,
    expected_vehicle="V_HILL",
)


# ============================================================
# EXPERIMENT C: DISTANCE + TERRAIN -> UNSAT
# ============================================================

run_test(
    name="Distance and terrain conflict",
    orders_raw=[
        {
            "id": "O1",
            "weight": 10,
            "distance_km": 40,
            "terrain": "hilly",
        }
    ],
    fleet_raw=[
        {
            "id": "V1",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 20,
            "supported_terrains": ["urban"],
        }
    ],
    expected_feasible=False,
)


# ============================================================
# EXPERIMENT D: DAILY DISTANCE BUDGET (R14)
# ============================================================

run_test(
    name="R14 - Aggregate daily distance budget",
    orders_raw=[
        {
            "id": "O1",
            "weight": 10,
            "distance_km": 40,
        },
        {
            "id": "O2",
            "weight": 10,
            "distance_km": 35,
        },
        {
            "id": "O3",
            "weight": 10,
            "distance_km": 30,
        },
    ],
    fleet_raw=[
        {
            "id": "V1",
            "capacity": 200,
            "type": "normal",
            "available_slots": SLOTS,
            "daily_distance_limit_km": 100,
        },
    ],
    expected_feasible=False,
)


# ============================================================
# EXPERIMENT E: COMBINED R10, R11 AND R14
# ============================================================

run_test(
    name="Combined R10, R11 and R14 constraints",
    orders_raw=[
        {
            "id": "O1",
            "weight": 10,
            "distance_km": 20,
            "terrain": "hilly",
        }
    ],
    fleet_raw=[
        {
            "id": "V_BAD_RANGE",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 15,
            "supported_terrains": ["hilly"],
            "daily_distance_limit_km": 30,
        },
        {
            "id": "V_BAD_TERRAIN",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 30,
            "supported_terrains": ["urban"],
            "daily_distance_limit_km": 30,
        },
        {
            "id": "V_BAD_BUDGET",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 30,
            "supported_terrains": ["hilly"],
            "daily_distance_limit_km": 10,
        },
        {
            "id": "V_GOOD",
            "capacity": 100,
            "type": "normal",
            "available_slots": SLOTS,
            "max_distance_km": 30,
            "supported_terrains": ["hilly"],
            "daily_distance_limit_km": 30,
        },
    ],
    expected_feasible=True,
    expected_vehicle="V_GOOD",
)

print("\n\nALL EXPERIMENTS COMPLETED")