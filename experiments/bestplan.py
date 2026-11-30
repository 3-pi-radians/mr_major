"""
Experiment I - is the best plan really the best? (Task 2)

    python -m experiments.bestplan run [quality partial exhaustive controls timing]
    python -m experiments.bestplan summary
    python -m experiments.bestplan plot      # results/plots/bestplan_{quality,timing}.png

  quality     90 generated days: Z3's best plan vs the first-found plan and vs CP-SAT's optimum
  partial     impossible days: the partial plan must be valid and match CP-SAT's optimum
  exhaustive  4-order days: every ordered, non-empty choice of goals (64) vs brute force
  controls    the same checks on deliberately broken solvers (must be flagged), the unmodified
              solver (must not be), the worked example, and empty plans by first goal
  timing      first-found vs best-plan time on solvable 70%-load days, and vs CP-SAT's optimum

Optimality is judged by two references that share no code with core.solver: CP-SAT, solved
once per goal with earlier goals fixed, and full enumeration filtered by referee.checker.
Their semantics of a dropped order: rules about it are waived (as in core.solver).
CP-SAT is itself checked against brute force in "exhaustive".
Output: results/exp_i_<part>.jsonl, results/exp_i_meta.json.
--rules full adds distance, terrain and daily-distance data (rules R10, R11, R14) to every
day and writes results/exp_i_<part>_routes.jsonl and bestplan_*_routes.png instead.
"""
from __future__ import annotations
import argparse
import json
import statistics as st
import time
from itertools import permutations, product
from pathlib import Path

from ortools.sat.python import cp_model

from core import schema as S
from core.json_validator import validate_constraints
from core.schema import VALID_SLOTS as SLOTS
from core.solver import DEFAULT_OBJECTIVES, plan_metrics, solve
from experiments.complexity import build_base
from experiments.generator import GeneratorConfig, generate
from experiments.scaling import machine_info
from experiments.route_attrs import add_route_attributes
from referee.checker import check_plan

RESULTS = Path("results")
PARTS = ("quality", "partial", "exhaustive", "controls", "timing")
IDX = {t: i for i, t in enumerate(SLOTS)}
TIMING = {2: [10, 20, 40, 80, 160], 10: [10, 20, 40, 80]}
TIMING_SEEDS, TIMING_LIMIT_S = 3, 60
RULES = "base"   # set by --rules
SUF = {"base": "", "full": "_routes"}


def own_metrics(plan) -> dict:
    """Recomputed here rather than taken from the solver."""
    return {"delivered": len(plan), "earliest": sum(IDX[t] for _, t in plan.values()),
            "trucks": len({v for v, _ in plan.values()}), "trips": len(set(plan.values()))}


def key(m, goals):
    return tuple(-m[g] if g == "delivered" else m[g] for g in goals)


def valid(plan, orders, vehicles, cs) -> bool:
    """check_plan on the delivered orders; its user rules skip orders not in the plan."""
    return check_plan(plan, [o for o in orders if o.id in plan], vehicles, cs).valid


def cpsat_best(orders, vehicles, cs, goals, limit_s=None):
    """(metrics, plan, proven) or (None, None, proven) if infeasible/undecided."""
    m = cp_model.CpModel()
    soft = "delivered" in goals
    over = {c.order: (c.slot if isinstance(c, S.DeadlineConstraint) else c.new_deadline)
            for c in cs if isinstance(c, (S.DeadlineConstraint, S.ChangeDeadlineConstraint))}
    allowed = {}
    for o in orders:
        ok = []
        for v in vehicles:
            for t in v.available_slots:
                i, dl = IDX[t], over.get(o.id, o.deadline)
                if dl and i > IDX[dl]: continue
                if o.priority == "urgent" and o.deadline and i > IDX[o.deadline]: continue
                if o.time_window and o.id not in over and not IDX[o.time_window[0]] <= i <= IDX[o.time_window[1]]: continue
                if any(n in S.VEHICLE_TYPE_NEEDS and n not in v.type for n in o.needs): continue
                # R10 range, R11 terrain, R14 (a truck with a daily budget needs a known distance)
                if o.distance_km is not None and v.max_distance_km is not None and o.distance_km > v.max_distance_km: continue
                if o.terrain is not None and o.terrain not in v.supported_terrains: continue
                if v.daily_distance_limit_km is not None and o.distance_km is None: continue
                bad = False
                for c in cs:
                    if isinstance(c, S.VehicleUnavailableConstraint):
                        bad |= (c.vehicle, c.slot) == (v.id, t)
                    elif getattr(c, "order", None) == o.id:
                        if isinstance(c, S.ForbiddenVehicleConstraint): bad |= c.vehicle == v.id
                        elif isinstance(c, S.RequiredVehicleConstraint): bad |= c.vehicle != v.id
                        elif isinstance(c, S.ForbiddenSlotConstraint): bad |= c.slot == t
                        elif isinstance(c, S.TimeWindowConstraint): bad |= not IDX[c.earliest] <= i <= IDX[c.latest]
                        elif isinstance(c, S.UrgentDeliveryConstraint): bad |= i > IDX[c.deadline]
                        elif isinstance(c, S.DeadlineConstraint): bad |= i > IDX[c.slot]
                        elif isinstance(c, S.ChangeDeadlineConstraint): bad |= i > IDX[c.new_deadline]
                if not bad:
                    ok.append((v.id, t))
        allowed[o.id] = ok
    x = {(o.id, *a): m.new_bool_var("") for o in orders for a in allowed[o.id]}
    done = {o.id: sum(x[(o.id, *a)] for a in allowed[o.id]) for o in orders}
    when = {o.id: sum(IDX[a[1]] * x[(o.id, *a)] for a in allowed[o.id]) for o in orders}
    for o in orders:
        m.add(done[o.id] <= 1) if soft else m.add(done[o.id] == 1)
    W = {o.id: round(o.weight * 100) for o in orders}
    by = {o.id: o for o in orders}
    trip = {}
    for v in vehicles:
        for t in SLOTS:
            here = [o.id for o in orders if (o.id, v.id, t) in x]
            load = sum(W[i] * x[(i, v.id, t)] for i in here)
            if here:
                m.add(load <= round(v.capacity * 100))
            for f in (i for i in here if "fragile" in by[i].needs):
                m.add(100 * load <= round(S.FRAGILE_MAX_LOAD * 100) * round(v.capacity * 100)).only_enforce_if(x[(f, v.id, t)])
                for g in here:
                    if g != f and "oversized" in by[g].needs:
                        m.add(x[(f, v.id, t)] + x[(g, v.id, t)] <= 1)
            trip[(v.id, t)] = b = m.new_bool_var("")
            m.add_max_equality(b, [x[(i, v.id, t)] for i in here] or [0])
    for v in vehicles:   # R14: daily distance budget, in metres to stay integer
        if v.daily_distance_limit_km is not None:
            terms = [round(by[i].distance_km * 1000) * b for (i, vid, _), b in x.items() if vid == v.id]
            if terms:
                m.add(sum(terms) <= round(v.daily_distance_limit_km * 1000))
    truck = {}
    for v in vehicles:
        truck[v.id] = b = m.new_bool_var("")
        m.add_max_equality(b, [trip[(v.id, t)] for t in SLOTS])
    for c in cs:
        if isinstance(c, S.PrecedenceConstraint):
            # binds only if both go out: relax by 4 slots per missing order
            m.add(when[c.before] + 1 <= when[c.after] + 4 * (2 - done[c.before] - done[c.after]))
    expr = {"delivered": sum(done.values()), "earliest": sum(when.values()),
            "trucks": sum(truck.values()), "trips": sum(trip.values())}
    end = time.perf_counter() + limit_s if limit_s else None
    plan = None
    for g in goals:
        m.maximize(expr[g]) if g == "delivered" else m.minimize(expr[g])
        s = cp_model.CpSolver()
        if end:
            s.parameters.max_time_in_seconds = max(0.1, end - time.perf_counter())
        status = s.solve(m)
        if status == cp_model.INFEASIBLE:
            return None, None, True
        if status != cp_model.OPTIMAL:
            return None, None, False
        plan = {i: (v, t) for (i, v, t), b in x.items() if s.value(b)}
        m.add(expr[g] == round(s.objective_value))
    return own_metrics(plan), plan, True


def judge(orders, vehicles, cs, goals=DEFAULT_OBJECTIVES) -> dict:
    first = solve(orders, vehicles, cs)
    best = solve(orders, vehicles, cs, objectives=goals)
    ref, ref_plan, proven = cpsat_best(orders, vehicles, cs, goals)
    r = {"first_feasible": first.feasible, "z3_plan": best.plan, "reported": best.objectives,
         "optimal_flag": best.optimal, "cpsat": ref, "cpsat_proven": proven,
         "cpsat_plan_valid": ref_plan is not None and valid(ref_plan, orders, vehicles, cs)}
    m = own_metrics(best.plan)
    r["z3"] = m
    r["valid"] = best.feasible and valid(best.plan, orders, vehicles, cs)
    r["metrics_match"] = best.objectives is not None and all(best.objectives[g] == m[g] for g in m)
    r["is_optimum"] = ref is not None and key(m, goals) == key(ref, goals)
    r["undelivered"] = len(orders) - len(best.plan)
    r["undelivered_list_ok"] = sorted(best.undelivered) == sorted(o.id for o in orders if o.id not in best.plan)
    if first.feasible:
        f = own_metrics(first.plan)
        r |= {"first": f, "worse": key(m, goals) > key(f, goals), "better": key(m, goals) < key(f, goals),
              "first_is_optimum": ref is not None and key(f, goals) == key(ref, goals)}
    r["ok"] = all((r["valid"], r["metrics_match"], r["is_optimum"], r["undelivered_list_ok"],
                   r["cpsat_plan_valid"], best.optimal is True, not r.get("worse", False),
                   (r["undelivered"] == 0) == first.feasible))
    return r


def scenario(**kw):
    sc = generate(GeneratorConfig(**kw))
    orders, vehicles = sc.orders, sc.vehicles
    if RULES == "full":
        orders, vehicles, _ = add_route_attributes(orders, vehicles, "i:" + repr(sorted(kw.items())))
    return orders, vehicles, validate_constraints(sc.gold_constraints, orders, vehicles).constraints


def run_quality():
    for seed in range(30):
        for fam in ("feasible", "barely_feasible", "planted_infeasible"):
            yield {"seed": seed, "family": fam, **judge(*scenario(seed=seed, family=fam, n_orders=10))}


def run_partial():
    for seed in range(40):
        for fam in ("planted_infeasible", "barely_feasible"):
            for frag in (0.0, 0.3):
                inst = scenario(seed=seed, family=fam, n_orders=10, fragile_fraction=frag, oversized_fraction=frag)
                if solve(*inst).feasible:
                    continue
                yield {"seed": seed, "family": fam, "fragile": frag, **judge(*inst)}


def run_exhaustive():
    """Each row: one instance, all 64 ordered goal choices."""
    names = list(DEFAULT_OBJECTIVES)
    choices = [p for k in range(1, 5) for p in permutations(names, k)]
    for seed in range(20):
        for fam in ("feasible", "planted_infeasible"):
            for frag in (0.0, 0.4):
                orders, vehicles, cs = scenario(seed=seed, family=fam, n_orders=4, tightness=1.5,
                                                fragile_fraction=frag, oversized_fraction=frag)
                places = [None] + [(v.id, t) for v in vehicles for t in SLOTS]
                found = {}
                for combo in product(places, repeat=len(orders)):
                    plan = {o.id: a for o, a in zip(orders, combo) if a}
                    m = own_metrics(plan)
                    sig = tuple(m[g] for g in names)
                    if sig not in found and valid(plan, orders, vehicles, cs):
                        found[sig] = m
                z_bad, c_bad, empty = [], [], 0
                for goals in choices:
                    pool = [m for m in found.values() if "delivered" in goals or m["delivered"] == len(orders)]
                    want = min((key(m, goals) for m in pool), default=None)
                    b = solve(orders, vehicles, cs, objectives=goals)
                    got = key(own_metrics(b.plan), goals) if b.feasible else None
                    if got != want or (b.feasible and not valid(b.plan, orders, vehicles, cs)):
                        z_bad.append([goals, got, want])
                    c, _, _ = cpsat_best(orders, vehicles, cs, goals)
                    if (key(c, goals) if c else None) != want:
                        c_bad.append([goals, want])
                    empty += b.feasible and not b.plan
                yield {"seed": seed, "family": fam, "fragile": frag, "choices": len(choices),
                       "enumerated": len(places) ** len(orders),
                       "full_plan_exists": any(m["delivered"] == len(orders) for m in found.values()),
                       "z3_mismatch": z_bad, "cpsat_mismatch": c_bad, "empty_plans": empty,
                       "ok": not z_bad and not c_bad}


def run_controls():
    global solve
    real = solve

    def ignoring(goal):
        return lambda *a, objectives=None, **k: real(
            *a, **k, objectives=[g for g in objectives if g != goal] if objectives else None)

    def wrong_order(*a, objectives=None, **k):
        return real(*a, **k, objectives=("delivered", "trips", "trucks", "earliest") if objectives else None)

    def moved(*a, objectives=None, **k):
        r = real(*a, objectives=objectives, **k)
        if objectives and r.plan:
            r.plan[next(iter(r.plan))] = ("T1", "3PM")
        return r

    def lost(*a, objectives=None, **k):
        r = real(*a, objectives=objectives, **k)
        if objectives and r.plan:
            r.plan.pop(next(iter(r.plan)))
        return r

    variants = {"unmodified": real, **{f"ignores {g}": ignoring(g) for g in DEFAULT_OBJECTIVES},
                "wrong priority order": wrong_order, "one order moved": moved, "one order dropped": lost}
    for name, fake in variants.items():
        solve = fake
        try:
            flagged = sum(not judge(*scenario(seed=s, family=f, n_orders=10))["ok"]
                          for s in range(10) for f in ("feasible", "barely_feasible", "planted_infeasible"))
        finally:
            solve = real
        yield {"control": name, "flagged": flagged, "days": 30, "ok": (flagged == 0) == (name == "unmodified")}

    from core.data_validator import validate_fleet, validate_orders
    case = Path("data/cases/case_000")
    load = lambda f: json.loads((case / f).read_text())
    orders, _ = validate_orders(load("orders.json"))
    vehicles, _ = validate_fleet(load("fleet.json"))
    yield {"control": "worked example", **judge(
        orders, vehicles, validate_constraints(load("gold_constraints.json"), orders, vehicles).constraints)}

    # a goal ranked above "delivered" can be met best by delivering nothing
    names, tally = list(DEFAULT_OBJECTIVES), {}
    for s in range(8):
        inst = scenario(seed=s, family="feasible", n_orders=4, tightness=1.5)
        for k in range(1, 5):
            for p in permutations(names, k):
                if "delivered" in p:
                    t = tally.setdefault(p[0], [0, 0])
                    t[0] += not solve(*inst, objectives=p).plan
                    t[1] += 1
    for g, (empty, total) in tally.items():
        yield {"control": f"empty plan, first goal {g}", "empty": empty, "total": total,
               "ok": g != "delivered" or empty == 0}


def run_timing():
    for trucks, sizes in TIMING.items():
        for n in sizes:
            rows = []
            for seed in range(TIMING_SEEDS):
                orders, vehicles, ref = build_base(n, seed, trucks)
                if RULES == "full":   # consistent with the hidden plan: days stay solvable
                    orders, vehicles, _ = add_route_attributes(orders, vehicles, f"h:{n}:{seed}:{trucks}", ref=ref)
                def timed(**kw):
                    t = time.perf_counter()
                    return solve(orders, vehicles, [], timeout_ms=TIMING_LIMIT_S * 1000, **kw), (time.perf_counter() - t) * 1000
                first, t_first = timed()
                best, t_best = timed(objectives=DEFAULT_OBJECTIVES)
                t = time.perf_counter()
                ref, _, proven = cpsat_best(orders, vehicles, [], DEFAULT_OBJECTIVES, TIMING_LIMIT_S)
                row = {"trucks": trucks, "n_orders": n, "seed": seed, "first_ms": round(t_first, 1),
                       "first_found": first.feasible, "best_ms": round(t_best, 1),
                       "best_status": "optimal" if best.optimal else ("partial_search" if best.feasible else "no_plan"),
                       "valid": valid(best.plan, orders, vehicles, []) if best.feasible else None,
                       "first": own_metrics(first.plan) if first.feasible else None,
                       "best": own_metrics(best.plan) if best.feasible else None,
                       "cpsat": ref, "cpsat_proven": proven, "cpsat_ms": round((time.perf_counter() - t) * 1000, 1)}
                row["matches_cpsat"] = key(row["best"], DEFAULT_OBJECTIVES) == key(ref, DEFAULT_OBJECTIVES) if ref and row["best"] else None
                # fails only on a wrong answer, not on running out of time
                row["ok"] = row["valid"] is not False and not (best.optimal and row["matches_cpsat"] is False)
                rows.append(row)
                yield row
            if sum(r["best_status"] != "optimal" for r in rows) * 2 > TIMING_SEEDS:
                break


def run(parts):
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / f"exp_i_meta{SUF[RULES]}.json").write_text(json.dumps(machine_info() | {
        "goals": DEFAULT_OBJECTIVES, "timing": TIMING, "timing_seeds": TIMING_SEEDS,
        "timing_limit_s": TIMING_LIMIT_S, "rules": RULES}, indent=2))
    for p in parts:
        with (RESULTS / f"exp_i_{p}{SUF[RULES]}.jsonl").open("w") as f:
            for row in globals()[f"run_{p}"]():
                f.write(json.dumps(row) + "\n")
                f.flush()
    summary()


def summary():
    for p in PARTS:
        path = RESULTS / f"exp_i_{p}{SUF[RULES]}.jsonl"
        if not path.exists():
            continue
        R = [json.loads(l) for l in path.read_text().splitlines()]
        print(f"\n== {p}: {len(R)} rows, {sum(not r['ok'] for r in R)} failures")
        if p in ("quality", "partial"):
            F = [r for r in R if r["first_feasible"]]
            for k in ("valid", "is_optimum", "metrics_match", "cpsat_plan_valid", "cpsat_proven"):
                print(f"   {k}: {sum(r[k] for r in R)}/{len(R)}")
            if F:
                print(f"   days with a full plan: {len(F)}; best strictly better {sum(r['better'] for r in F)}, "
                      f"equal {sum(not r['better'] and not r['worse'] for r in F)}, worse {sum(r['worse'] for r in F)}")
                print(f"   control, first-found plan already optimal: {sum(r['first_is_optimum'] for r in F)}/{len(F)}")
                for g in ("earliest", "trucks", "trips"):
                    print(f"   mean {g}: first {st.mean(r['first'][g] for r in F):.2f} -> best {st.mean(r['z3'][g] for r in F):.2f}")
            d = [r["undelivered"] for r in R if not r["first_feasible"]]
            if d:
                print(f"   impossible days: {len(d)}; orders dropped min {min(d)} median {st.median(d)} max {max(d)}")
        elif p == "exhaustive":
            print(f"   goal choices tested: {sum(r['choices'] for r in R)}; Z3 mismatches {sum(len(r['z3_mismatch']) for r in R)}, "
                  f"CP-SAT mismatches {sum(len(r['cpsat_mismatch']) for r in R)}; plans enumerated {sum(r['enumerated'] for r in R)}; "
                  f"instances with a full plan {sum(r['full_plan_exists'] for r in R)}; empty 'best' plans {sum(r['empty_plans'] for r in R)}")
        elif p == "controls":
            for r in R:
                print("  ", r["control"], *(f"{k}={r[k]}" for k in ("flagged", "days", "empty", "total", "z3_plan") if k in r), "ok" if r["ok"] else "FAIL")
        else:
            for tr, n in sorted({(r["trucks"], r["n_orders"]) for r in R}):
                q = [r for r in R if (r["trucks"], r["n_orders"]) == (tr, n)]
                print(f"   {tr:>2} trucks {n:>3} orders: first {st.median(r['first_ms'] for r in q):>8.0f} ms  "
                      f"best {st.median(r['best_ms'] for r in q):>8.0f} ms  cpsat {st.median(r['cpsat_ms'] for r in q):>8.0f} ms  "
                      f"{[r['best_status'] for r in q]} matches_cpsat={[r['matches_cpsat'] for r in q]}")


def plot():
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from experiments.scaling import GRID, INK, INK_2, SURFACE
    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK_2,
                         "xtick.color": INK_2, "ytick.color": INK_2, "axes.facecolor": SURFACE})
    read = lambda p: [json.loads(l) for l in (RESULTS / f"exp_i_{p}{SUF[RULES]}.jsonl").read_text().splitlines()]

    def bare(ax, axis):
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        for s in ("left", "bottom"):
            ax.spines[s].set_color(GRID)
        ax.set_axisbelow(True)
        ax.grid(axis=axis, color=GRID, linewidth=0.8)

    F = [r for r in read("quality") if r["first_feasible"]]
    fig, axes = plt.subplots(1, 3, figsize=(9, 3.6))
    for ax, (g, title) in zip(axes, (("trips", "Trips"), ("trucks", "Trucks used"),
                                     ("earliest", "Total departure slot"))):
        vals = [st.mean(r[k][g] for r in F) for k in ("first", "z3")]
        ax.bar(["First plan", "Best plan"], vals, width=0.5, color=["#86b6ef", "#1c5cab"])
        for i, v in enumerate(vals):
            ax.text(i, v + max(vals) * 0.02, f"{v:.2f}", ha="center", color=INK)
        ax.set_ylim(0, max(vals) * 1.15)
        ax.set_title(title, loc="left", fontsize=10, color=INK)
        bare(ax, "y")
    axes[0].set_ylabel("Mean per day")
    fig.suptitle(f"First valid plan vs best plan: {len(F)} days, 10 orders, all delivered (lower is better){' · route rules R10, R11, R14' if RULES == 'full' else ''}",
                 x=0.01, ha="left", fontsize=10, color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    plots = RESULTS / "plots"
    plots.mkdir(exist_ok=True)
    fig.savefig(plots / f"bestplan_quality{SUF[RULES]}.png", dpi=160, facecolor=SURFACE)
    plt.close(fig)

    T = read("timing")
    series = (("first_ms", "Z3, any valid plan", "#2a78d6"), ("best_ms", "Z3, best plan", "#eb6834"),
              ("cpsat_ms", "CP-SAT, best plan", "#1baf7a"))
    trucks = sorted({r["trucks"] for r in T})
    fig, axes = plt.subplots(1, len(trucks), figsize=(9, 4.2), sharey=True, squeeze=False)
    for ax, tr in zip(axes[0], trucks):
        ns = sorted({r["n_orders"] for r in T if r["trucks"] == tr})
        for j, (k, label, c) in enumerate(series):
            for i, n in enumerate(ns):
                q = [r for r in T if (r["trucks"], r["n_orders"]) == (tr, n)]
                for m, r in enumerate(q):
                    hit = k == "best_ms" and r["best_status"] != "optimal"
                    ax.plot(i + (j - 1) * 0.25 + (m - 1) * 0.06, r[k] / 1000, color=c,
                            marker="X" if hit else "o", markersize=9 if hit else 7, linestyle="",
                            markeredgecolor=SURFACE, label=label if i == m == 0 else None)
        ax.axhline(TIMING_LIMIT_S, color=INK_2, linestyle=":", linewidth=1)
        ax.set_xticks(range(len(ns)), [str(n) for n in ns])
        ax.set_xlim(-0.6, len(ns) - 0.4)
        ax.set_yscale("log")
        ax.set_ylim(0.005, 200)
        ax.set_yticks([0.01, 0.1, 1, 10, 100], ["10 ms", "100 ms", "1 s", "10 s", "100 s"])
        ax.set_xlabel("Number of orders")
        ax.set_title(f"{tr} trucks", loc="left", fontsize=10, color=INK)
        bare(ax, "y")
    axes[0][0].set_ylabel("Time per day (log scale)")
    axes[0][0].text(-0.55, TIMING_LIMIT_S * 1.15, "60 s limit", fontsize=8, color=INK_2)
    h = [plt.Line2D([], [], color=c, marker="o", linestyle="", markersize=7, label=l) for _, l, c in series]
    h.append(plt.Line2D([], [], color=INK_2, marker="X", linestyle="", markersize=9, label="Hit the limit, not proven optimal"))
    fig.legend(handles=h, loc="upper left", bbox_to_anchor=(0.005, 0.94), ncol=4, frameon=False, fontsize=8)
    fig.suptitle(f"Time to find a plan vs time to prove the best plan (each mark is one day){' · route rules R10, R11, R14' if RULES == 'full' else ''}",
                 x=0.01, ha="left", fontsize=10, color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.89))
    fig.savefig(plots / f"bestplan_timing{SUF[RULES]}.png", dpi=160, facecolor=SURFACE)
    plt.close(fig)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["run", "summary", "plot"])
    ap.add_argument("parts", nargs="*")
    ap.add_argument("--rules", choices=["base", "full"], default="base")
    a = ap.parse_args()
    RULES = a.rules
    bad = set(a.parts) - set(PARTS)
    if bad:
        ap.error(f"unknown parts {bad}")
    run(a.parts or PARTS) if a.cmd == "run" else plot() if a.cmd == "plot" else summary()
