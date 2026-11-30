"""
Experiment H — Z3 solve time vs number of orders AND number of dispatcher instructions.

    python -m experiments.complexity run       # grid -> results/exp_h_complexity.jsonl
    python -m experiments.complexity summary   # pivot tables from the results file
    python -m experiments.complexity plot      # results/plots/complexity_*.png

Experiment G (experiments.scaling) grows the orders together with the fleet and the day's
load. This one holds the load fixed and varies three things:

  n_orders  - 25 .. 1000
  density   - dispatcher instructions per order (0 = base rules R1–R9 only, up to 4 per order)
  trucks    - 2 or 10 (Boolean variables = orders x trucks x 4 slots)

and two kinds of instructions:

  mixed       - forbid / require a truck, forbid a slot, time window, deadline, precedence
                (equal shares). Most of these only remove choices for one order.
  precedence  - "X must go before Y" only. Each one ties two orders' times together,
                which is the kind of constraint that makes the search hard.

Every instance is solvable by construction: a hidden reference plan is built first
(respecting capacity, availability and refrigeration), and the order data and every
instruction are generated so that this plan satisfies them. Time differences therefore come
from the constraints, not from some instances being impossible. For a given (n, seed) the
instructions at a lower density are a prefix of those at a higher one (nested sets).

Recorded per instance: Boolean variables, constraints asserted in Z3 (n_assertions),
check / encode / total time and the verdict (sat or timeout).
"""

from __future__ import annotations
import argparse
import json
import math
import statistics
import sys
import time
from pathlib import Path
import random

from core.json_validator import validate_constraints
from core.schema import Order, Vehicle, VALID_SLOTS
from core.solver import solve
from experiments.route_attrs import add_route_attributes

_SUFFIX = {"base": "", "full": "_routes"}
RULES = "base"   # set by --rules: "full" adds R10/R11/R14 attributes, "base" leaves them out
from experiments.scaling import machine_info, LOAD_COLORS, SURFACE, INK, INK_2, GRID

LOAD = 0.7
FRIDGE_SHARE = 0.2            # of trucks, at least one
DEFAULT_TRUCKS = [2, 10]
DEFAULT_SIZES = [25, 50, 100, 250, 500, 1000]
DEFAULT_DENSITIES = [0, 0.25, 0.5, 1, 2, 4]
DEFAULT_MIXES = ["mixed", "precedence"]
DEFAULT_SEEDS = 3
DEFAULT_TIMEOUT_S = 60
OUT = Path("results/exp_h_complexity.jsonl")
PLOT_DIR = Path("results/plots")
MIXED_TYPES = ["FORBIDDEN_VEHICLE", "REQUIRED_VEHICLE", "FORBIDDEN_SLOT",
               "TIME_WINDOW", "DEADLINE", "PRECEDENCE"]


# ---------------------------------------------------------------------------
# Instances
# ---------------------------------------------------------------------------

def build_base(n: int, seed: int, n_trucks: int):
    """Fleet, orders and a hidden reference plan they all agree with."""
    rng = random.Random(f"base:{n}:{seed}:{n_trucks}")
    n_fridge = max(1, round(n_trucks * FRIDGE_SHARE))
    vehicles = []
    for i in range(n_trucks):
        avail = sorted(rng.sample(VALID_SLOTS, k=rng.randint(3, 4)), key=VALID_SLOTS.index)
        vehicles.append(Vehicle(id=f"T{i + 1}", capacity=float(rng.randint(80, 150)),
                                type="refrigerated" if i < n_fridge else "normal",
                                available_slots=avail))
    trips = [(v.id, t) for v in vehicles for t in v.available_slots]
    cap = {v.id: v.capacity for v in vehicles}
    day_capacity = sum(cap[v] for v, _ in trips)

    shares = [rng.uniform(0.5, 1.5) for _ in range(n)]
    scale = LOAD * day_capacity / sum(shares)
    max_item = 0.9 * min(cap.values())   # few orders on a big fleet: no order bigger than a truck
    weights = [max(0.1, min(round(s * scale, 1), max_item)) for s in shares]

    # Hidden plan: random trip with room, else the trip with the most room left
    room = {trip: cap[trip[0]] for trip in trips}
    plan: dict[int, tuple[str, str]] = {}
    for i in sorted(range(n), key=lambda i: -weights[i]):      # big orders first
        fits = [tr for tr in trips if room[tr] >= weights[i]]
        trip = rng.choice(fits) if fits else max(trips, key=lambda tr: room[tr])
        if room[trip] < weights[i]:
            raise RuntimeError("reference plan does not fit; lower LOAD")
        room[trip] -= weights[i]
        plan[i] = trip

    fridge_ids = {v.id for v in vehicles if v.type == "refrigerated"}
    orders = []
    for i in range(n):
        v, t = plan[i]
        p = VALID_SLOTS.index(t)
        orders.append(Order(
            id=f"O{i:04d}", weight=weights[i],
            deadline=VALID_SLOTS[rng.randint(p, len(VALID_SLOTS) - 1)],   # never before the plan
            priority="urgent" if rng.random() < 0.25 else "normal",
            needs=["refrigerated"] if v in fridge_ids and rng.random() < 0.5 else [],
        ))
    ref = {orders[i].id: plan[i] for i in range(n)}
    return orders, vehicles, ref


def build_instructions(orders, vehicles, ref, k: int, mix: str, seed: int) -> list[dict]:
    """k instructions the reference plan satisfies. Same (n, seed, mix) -> nested prefixes."""
    rng = random.Random(f"instr:{len(orders)}:{len(vehicles)}:{seed}:{mix}")
    ids = [o.id for o in orders]
    vids = [v.id for v in vehicles]
    by_slot: dict[int, list[str]] = {}
    for oid, (_, t) in ref.items():
        by_slot.setdefault(VALID_SLOTS.index(t), []).append(oid)
    slot_pairs = [(a, b) for a in by_slot for b in by_slot if a < b]

    out = []
    while len(out) < k:
        kind = "PRECEDENCE" if mix == "precedence" else rng.choice(MIXED_TYPES)
        o = rng.choice(ids)
        v, t = ref[o]
        p = VALID_SLOTS.index(t)
        if kind == "PRECEDENCE":
            a, b = rng.choice(slot_pairs)
            before, after = rng.choice(by_slot[a]), rng.choice(by_slot[b])
            out.append({"type": kind, "before": before, "after": after, "source": f"{before} before {after}"})
        elif kind == "FORBIDDEN_VEHICLE":
            u = rng.choice([x for x in vids if x != v])
            out.append({"type": kind, "order": o, "vehicle": u, "source": f"not {u} for {o}"})
        elif kind == "REQUIRED_VEHICLE":
            out.append({"type": kind, "order": o, "vehicle": v, "source": f"use {v} for {o}"})
        elif kind == "FORBIDDEN_SLOT":
            s = rng.choice([x for x in VALID_SLOTS if x != t])
            out.append({"type": kind, "order": o, "slot": s, "source": f"{o} not at {s}"})
        elif kind == "TIME_WINDOW":
            lo, hi = rng.randint(0, p), rng.randint(p, len(VALID_SLOTS) - 1)
            out.append({"type": kind, "order": o, "earliest": VALID_SLOTS[lo], "latest": VALID_SLOTS[hi],
                        "source": f"{o} between {VALID_SLOTS[lo]} and {VALID_SLOTS[hi]}"})
        elif kind == "DEADLINE":
            s = VALID_SLOTS[rng.randint(p, len(VALID_SLOTS) - 1)]
            out.append({"type": kind, "order": o, "slot": s, "source": f"{o} by {s}"})
    return out


def run_one(n: int, density: float, mix: str, seed: int, timeout_s: float, n_trucks: int) -> dict:
    orders, vehicles, ref = build_base(n, seed, n_trucks)
    k = round(density * n)
    instr = build_instructions(orders, vehicles, ref, k, mix, seed)
    rinfo = {}
    if RULES == "full":   # consistent with the hidden plan, so the day stays solvable
        orders, vehicles, rinfo = add_route_attributes(orders, vehicles, f"h:{n}:{seed}:{n_trucks}", ref=ref)
    cv = validate_constraints(instr, orders, vehicles)
    if not cv.ok:
        raise RuntimeError(f"generated instructions failed validation: {cv}")
    t0 = time.perf_counter()
    r = solve(orders, vehicles, cv.constraints, timeout_ms=int(timeout_s * 1000))
    total_ms = (time.perf_counter() - t0) * 1000
    verdict = "timeout" if r.timed_out else ("sat" if r.feasible else "unsat")
    return {
        "rules": RULES, **rinfo,
        "n_orders": n, "density": density, "mix": mix, "seed": seed,
        "n_instructions": k, "n_vehicles": len(vehicles),
        "actual_load": round(sum(o.weight for o in orders) / sum(v.capacity * len(v.available_slots) for v in vehicles), 3),
        "n_vars": n * len(vehicles) * len(VALID_SLOTS),
        "n_assertions": r.n_assertions,
        "verdict": verdict,
        "check_ms": round(r.solve_time_ms, 2),
        "encode_ms": round(total_ms - r.solve_time_ms, 2),
        "total_ms": round(total_ms, 2),
        "timeout_s": timeout_s,
    }


def sweep(trucks, sizes, densities, mixes, seeds, timeout_s, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = machine_info() | {"trucks": trucks, "sizes": sizes, "densities": densities, "mixes": mixes,
                             "seeds": seeds, "timeout_s": timeout_s, "load": LOAD, "rules": RULES}
    out.with_name(out.stem + "_meta.json").write_text(json.dumps(meta, indent=2))
    print(f"{meta['chip']} · Python {meta['python']} · Z3 {meta['z3']} · timeout {timeout_s}s", flush=True)
    with out.open("w") as f:
        for m in trucks:
            for mix in mixes:
                for n in sizes:
                    all_limit = True
                    for d in densities:
                        rows = [run_one(n, d, mix, s, timeout_s, m) for s in range(seeds)]
                        for r in rows:
                            f.write(json.dumps(r) + "\n")
                        f.flush()
                        tot = [r["total_ms"] for r in rows]
                        to = sum(r["verdict"] == "timeout" for r in rows)
                        bad = sum(r["verdict"] == "unsat" for r in rows)
                        print(f"trucks={m:<3} {mix:10} n={n:<5} density={d:<5} "
                              f"instr={rows[0]['n_instructions']:<5} assertions={rows[0]['n_assertions']:<7} "
                              f"median={statistics.median(tot):>10.1f} ms max={max(tot):>10.1f} ms "
                              f"timeouts={to}" + (f" UNSAT={bad} (generator bug!)" if bad else ""), flush=True)
                        all_limit &= to * 2 > seeds
                    # More instructions can make Z3 faster (they prune choices), so a whole row
                    # always runs; a bigger size is skipped only once every cell in a row hit the limit
                    if all_limit:
                        print(f"      stopping trucks={m} {mix}: every cell at n={n} hit the limit", flush=True)
                        break


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _cells(rows) -> dict[tuple[int, str, int, float], dict]:
    """(trucks, mix, n_orders, density) -> summary of its instances."""
    groups: dict[tuple[int, str, int, float], list[dict]] = {}
    for r in rows:
        groups.setdefault((r["n_vehicles"], r["mix"], r["n_orders"], r["density"]), []).append(r)
    return {key: {
        "median_total": statistics.median(r["total_ms"] for r in rs),
        "median_check": statistics.median(r["check_ms"] for r in rs),
        "median_encode": statistics.median(r["encode_ms"] for r in rs),
        "max_total": max(r["total_ms"] for r in rs),
        "assertions": round(statistics.median(r["n_assertions"] for r in rs)),
        "vars": rs[0]["n_vars"],
        "instructions": rs[0]["n_instructions"],
        "timeouts": sum(r["verdict"] == "timeout" for r in rs),
        "count": len(rs),
    } for key, rs in groups.items()}


def _limit(c: dict) -> bool:
    return c["timeouts"] * 2 > c["count"]


def _fmt_ms(ms: float) -> str:
    return f"{ms:.0f} ms" if ms < 1000 else f"{ms / 1000:.1f} s"


def _panels(cells) -> list[tuple[int, str]]:
    return sorted({(k[0], k[1]) for k in cells}, key=lambda p: (p[0], DEFAULT_MIXES.index(p[1])))


def _title(trucks: int, mix: str) -> str:
    return f"{trucks} trucks · " + ("mixed instructions" if mix == "mixed" else "precedence only")


def summary(path: Path) -> None:
    rows = _read(path)
    meta_p = path.with_name(path.stem + "_meta.json")
    if meta_p.exists():
        m = json.loads(meta_p.read_text())
        print(f"Machine: {m['chip']} ({m['cores']} cores, {m['memory_gb']} GB) · Python {m['python']} · "
              f"Z3 {m['z3']} · load {m['load']:.0%} · timeout {m['timeout_s']}s · {m['date']}\n")
    cells = _cells(rows)
    sizes = sorted({k[2] for k in cells})
    dens = sorted({k[3] for k in cells})
    for trucks, mix in _panels(cells):
        print(f"== {_title(trucks, mix)}: median total time (encode + solve) · T/O = most hit the limit ==")
        print(f"{'orders':>7} | {'vars':>6} | " + " | ".join(f"{d:>5g}/ord" for d in dens))
        for n in sizes:
            row = [cells.get((trucks, mix, n, d)) for d in dens]
            if not any(row):
                continue
            vals = [f"{'—':>9}" if c is None else f"{'T/O':>9}" if _limit(c) else f"{_fmt_ms(c['median_total']):>9}"
                    for c in row]
            vars_ = next(c["vars"] for c in row if c)
            print(f"{n:>7} | {vars_:>6} | " + " | ".join(vals))
        print("   Z3 constraints asserted (median):")
        for n in sizes:
            row = [cells.get((trucks, mix, n, d)) for d in dens]
            if any(row):
                print(f"{n:>7} | {'':>6} | " + " | ".join(f"{c['assertions']:>9}" if c else f"{'—':>9}" for c in row))
        for limit in (1_000, 10_000):
            ok = [n for n in sizes
                  if (trucks, mix, n, 0) in cells and not _limit(cells[(trucks, mix, n, 0)])
                  and cells[(trucks, mix, n, 0)]["max_total"] < limit]
            print(f"   largest order count solved under {limit / 1000:.0f} s with no instructions: "
                  f"{max(ok) if ok else 'none'}")
        print()


def plot(path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np
    from matplotlib.colors import LogNorm, LinearSegmentedColormap

    rows = _read(path)
    cells = _cells(rows)
    timeout_ms = max(r["timeout_s"] for r in rows) * 1000
    panels = _panels(cells)
    sizes = sorted({k[2] for k in cells})
    dens = sorted({k[3] for k in cells})
    ncols = len({p[1] for p in panels})
    nrows = math.ceil(len(panels) / ncols)
    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK_2,
                         "xtick.color": INK_2, "ytick.color": INK_2})

    # 1. Heatmaps: orders x instructions/order -> median time, one panel per (trucks, mix)
    ramp = LinearSegmentedColormap.from_list("blue", ["#cde2fb", "#6da7ec", "#256abf", "#0d366b"])
    norm = LogNorm(vmin=max(1.0, min(c["median_total"] for c in cells.values())), vmax=timeout_ms)
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.4 * ncols, 4.0 * nrows), squeeze=False,
                             facecolor=SURFACE, gridspec_kw={"hspace": 0.55, "wspace": 0.3})
    im = None
    for ax, (trucks, mix) in zip(axes.flat, panels):
        ax.set_facecolor(SURFACE)
        arr = np.full((len(sizes), len(dens)), np.nan)
        for i, n in enumerate(sizes):
            for j, d in enumerate(dens):
                c = cells.get((trucks, mix, n, d))
                if c is not None:
                    arr[i, j] = timeout_ms if _limit(c) else c["median_total"]
        im = ax.imshow(arr, cmap=ramp, norm=norm, aspect="auto", origin="lower")
        for i, n in enumerate(sizes):
            for j, d in enumerate(dens):
                c = cells.get((trucks, mix, n, d))
                if c is None:
                    ax.text(j, i, "skipped", ha="center", va="center", fontsize=7, color=INK_2)
                    continue
                label = "≥ limit" if _limit(c) else _fmt_ms(c["median_total"])
                ax.text(j, i, label, ha="center", va="center", fontsize=8,
                        color="#ffffff" if norm(arr[i, j]) > 0.55 else INK)
        ax.set_xticks(range(len(dens)), [f"{d:g}" for d in dens])
        ax.set_yticks(range(len(sizes)), [str(n) for n in sizes])
        ax.set_xlabel("Dispatcher instructions per order")
        ax.set_ylabel("Number of orders")
        ax.set_title(_title(trucks, mix), loc="left", fontsize=10, color=INK)
        for s in ax.spines.values():
            s.set_visible(False)
    for ax in list(axes.flat)[len(panels):]:
        ax.set_visible(False)
    cb = fig.colorbar(im, ax=axes.ravel().tolist(), shrink=0.8, pad=0.02)
    cb.set_label("Median time to plan (log scale)")
    cb.ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: _fmt_ms(v)))
    fig.suptitle(f"Z3 planning time by orders × instructions · Apple M1 · {LOAD:.0%} full day (25 orders on 10 trucks: 45–49%) · "
                 f"{timeout_ms / 1000:.0f} s limit{' · route rules R10, R11, R14' if RULES == 'full' else ''}", fontsize=10, x=0.01, ha="left", color=INK)
    out1 = PLOT_DIR / f"complexity_heatmap{_SUFFIX[RULES]}.png"
    out1.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out1, dpi=160, facecolor=SURFACE, bbox_inches="tight")
    plt.close(fig)

    # 2. Every instance: time vs Z3 constraints asserted, colour = number of orders
    order_colors = ["#86b6ef", "#5598e7", "#2a78d6", "#1c5cab", "#0d366b"]   # validated ordinal ramp
    shown = sizes[-len(order_colors):]
    color = {n: order_colors[i] for i, n in enumerate(shown)}
    fig, axes = plt.subplots(nrows, ncols, figsize=(5.4 * ncols, 3.6 * nrows), squeeze=False,
                             sharex=True, sharey=True, facecolor=SURFACE)
    for ax, (trucks, mix) in zip(axes.flat, panels):
        ax.set_facecolor(SURFACE)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        for spine in ("left", "bottom"):
            ax.spines[spine].set_color(GRID)
        ax.grid(True, color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for n in sizes:
            pts = [r for r in rows if r["n_vehicles"] == trucks and r["mix"] == mix and r["n_orders"] == n]
            if not pts:
                continue
            c = color.get(n, "#cde2fb")
            done = [r for r in pts if r["verdict"] != "timeout"]
            to = [r for r in pts if r["verdict"] == "timeout"]
            ax.scatter([r["n_assertions"] for r in done], [r["total_ms"] for r in done], s=34, color=c,
                       edgecolors=SURFACE, linewidths=1, label=f"{n} orders", zorder=3)
            if to:
                ax.scatter([r["n_assertions"] for r in to], [timeout_ms] * len(to), s=60, marker="X",
                           color=c, edgecolors=SURFACE, linewidths=1, zorder=4)
        ax.axhline(1000, color=INK_2, linestyle="--", linewidth=0.8)
        ax.axhline(timeout_ms, color=INK_2, linestyle=":", linewidth=1)
        ax.set_xscale("log")
        ax.set_yscale("log")
        ax.set_title(_title(trucks, mix), loc="left", fontsize=10, color=INK)
    for ax in list(axes.flat)[len(panels):]:
        ax.set_visible(False)
    for ax in axes[-1]:
        ax.set_xlabel("Constraints asserted in Z3 (log scale)")
    for ax in axes[:, 0]:
        ax.set_ylabel("Time to plan, ms (log)")
    handles, labels = axes.flat[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper left", bbox_to_anchor=(0.01, 0.955), fontsize=8, frameon=False, ncol=len(labels))
    fig.suptitle(f"Each instance: time vs problem size seen by Z3 · ✖ = hit the limit · dashed = 1 s{' · route rules R10, R11, R14' if RULES == 'full' else ''}",
                 fontsize=10, x=0.01, ha="left", color=INK)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    out2 = PLOT_DIR / f"complexity_scatter{_SUFFIX[RULES]}.png"
    fig.savefig(out2, dpi=160, facecolor=SURFACE)
    plt.close(fig)
    print(f"wrote {out1} and {out2}")


def main() -> None:
    p = argparse.ArgumentParser(description="Experiment H: time vs orders, instructions and fleet size")
    p.add_argument("what", choices=["run", "summary", "plot"])
    p.add_argument("--trucks", nargs="+", type=int, default=DEFAULT_TRUCKS)
    p.add_argument("--sizes", nargs="+", type=int, default=DEFAULT_SIZES)
    p.add_argument("--densities", nargs="+", type=float, default=DEFAULT_DENSITIES)
    p.add_argument("--mix", nargs="+", default=DEFAULT_MIXES, choices=DEFAULT_MIXES)
    p.add_argument("--seeds", type=int, default=DEFAULT_SEEDS)
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--rules", choices=["base", "full"], default="base",
                   help="full: add distance/terrain/daily-distance data so R10, R11, R14 apply")
    a = p.parse_args()
    global RULES
    RULES = a.rules
    if a.out is None:
        a.out = OUT if a.rules == "base" else OUT.with_name(OUT.stem + "_routes.jsonl")
    if a.what == "run":
        sweep(a.trucks, a.sizes, a.densities, a.mix, a.seeds, a.timeout, a.out)
        summary(a.out)
    elif a.what == "summary":
        summary(a.out)
    else:
        plot(a.out)


if __name__ == "__main__":
    sys.exit(main())
