"""
Experiment G — Z3 solve time vs number of orders, up to where it blows up.

    python -m experiments.scaling run            # full sweep -> results/exp_g_scaling.jsonl
    python -m experiments.scaling summary        # tables + growth analysis from the results file
    python -m experiments.scaling plot           # results/plots/scaling_time.png

Each instance is solved with the project's own solver (core.solver.solve) exactly as the
app runs it, including UNSAT-core tracking. Two times are recorded per instance:
  check_ms  - Z3's s.check() only (what SolverResult.solve_time_ms reports)
  total_ms  - building the Z3 model in Python + s.check() (what a user waits for)

Instances are built here rather than by experiments.generator: the generator labels every
scenario with the OR-Tools oracle and has no time limit, so it would hang at the sizes this
experiment is meant to find. Correctness is covered by Experiment D; this one measures time.

Scaling knobs:
  fleet "grow"  - one truck per ORDERS_PER_TRUCK (10) orders: about 3 orders per trip and
                  ~30 kg orders at 80% load, close to the worked example
  fleet "fixed" - two trucks, as in Experiment D
  load          - total order weight / total capacity over the whole day (every truck, every
                  slot it runs). Near 1.0 is the hard region; 0.5 is a half-empty day.

For a given (n, seed) the instance shape is the same at every load (same trucks, deadlines,
fridge orders, precedence pairs); only the weights are scaled, so load is the only change.

--rules full adds distance, terrain and daily-distance data so rules R10, R11 and R14 apply;
--rules base (the default) runs the identical days without them, as in the original runs. Attributes come from experiments.route_attrs.
"""

from __future__ import annotations
import argparse
import json
import math
import platform
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path

from core.json_validator import validate_constraints
from core.schema import Order, Vehicle, VALID_SLOTS
from core.solver import solve
from experiments.route_attrs import add_route_attributes

RULES = "base"   # set by --rules

ORDERS_PER_TRUCK = 10
FRIDGE_FRACTION = 0.25        # of orders and (grow fleet) of trucks
URGENT_FRACTION = 0.25
DEFAULT_SIZES = [10, 20, 40, 60, 80, 120, 160, 240, 320, 480, 640]
DEFAULT_LOADS = [0.5, 0.8, 0.9, 0.95]
DEFAULT_SEEDS = 5
DEFAULT_TIMEOUT_S = 60
OUT = Path("results/exp_g_scaling.jsonl")
PLOT = Path("results/plots/scaling_time.png")


# ---------------------------------------------------------------------------
# Instances
# ---------------------------------------------------------------------------

def build_instance(n: int, load: float, seed: int, fleet: str):
    """Seeded instance with n orders at the given load. Returns (orders, vehicles, gold, info)."""
    rng = random.Random(f"{fleet}:{n}:{seed}")   # independent of load: only weights change
    m = max(2, math.ceil(n / ORDERS_PER_TRUCK)) if fleet == "grow" else 2
    n_fridge_trucks = max(1, round(m * FRIDGE_FRACTION))

    vehicles = []
    for i in range(m):
        avail = sorted(rng.sample(VALID_SLOTS, k=rng.randint(3, 4)), key=VALID_SLOTS.index)
        vehicles.append(Vehicle(
            id=f"T{i + 1}", capacity=float(rng.randint(80, 150)),
            type="refrigerated" if i < n_fridge_trucks else "normal",
            available_slots=avail,
        ))
    day_capacity = sum(v.capacity * len(v.available_slots) for v in vehicles)
    max_item = 0.9 * min(v.capacity for v in vehicles)   # every order fits on any truck

    shares = [rng.uniform(0.5, 1.5) for _ in range(n)]
    deadlines = [rng.choice(VALID_SLOTS) for _ in range(n)]
    urgent = [rng.random() < URGENT_FRACTION for _ in range(n)]
    fridge = [rng.random() < FRIDGE_FRACTION for _ in range(n)]

    scale = load * day_capacity / sum(shares)
    orders = [
        Order(
            id=f"O{i:04d}",
            weight=float(max(0.1, min(round(shares[i] * scale, 1), max_item))),
            deadline=deadlines[i],
            priority="urgent" if urgent[i] else "normal",
            needs=["refrigerated"] if fridge[i] else [],
        )
        for i in range(n)
    ]

    # Disjoint precedence pairs whose "after" order can leave after 9AM, so no pair is
    # impossible on its own (that would make the instance trivially UNSAT).
    k = max(2, n // 10)
    later = [o.id for o in orders if o.deadline != VALID_SLOTS[0]]
    rng.shuffle(later)
    afters = later[:k]
    pool = [o.id for o in orders if o.id not in set(afters)]
    rng.shuffle(pool)
    gold = [
        {"type": "PRECEDENCE", "before": b, "after": a, "source": f"{b} before {a}"}
        for b, a in zip(pool, afters)
    ]

    info = {"rules": RULES}
    if RULES == "full":   # same key at every load: only weights change with load
        orders, vehicles, rinfo = add_route_attributes(orders, vehicles, f"g:{fleet}:{n}:{seed}")
        info |= rinfo
    info |= {
        "n_vehicles": m,
        "n_vars": n * m * len(VALID_SLOTS),
        "actual_load": round(sum(o.weight for o in orders) / day_capacity, 3),
        "n_precedence": len(gold),
    }
    return orders, vehicles, gold, info


def run_one(n: int, load: float, seed: int, fleet: str, timeout_s: float) -> dict:
    orders, vehicles, gold, info = build_instance(n, load, seed, fleet)
    constraints = validate_constraints(gold, orders, vehicles).constraints
    t0 = time.perf_counter()
    r = solve(orders, vehicles, constraints, timeout_ms=int(timeout_s * 1000))
    total_ms = (time.perf_counter() - t0) * 1000
    verdict = "timeout" if r.timed_out else ("sat" if r.feasible else "unsat")
    return {
        "fleet": fleet, "load": load, "n_orders": n, "seed": seed, **info,
        "verdict": verdict,
        "check_ms": round(r.solve_time_ms, 2),
        "encode_ms": round(total_ms - r.solve_time_ms, 2),
        "total_ms": round(total_ms, 2),
        "timeout_s": timeout_s,
    }


# ---------------------------------------------------------------------------
# Sweep
# ---------------------------------------------------------------------------

def machine_info() -> dict:
    import z3

    def sysctl(key: str) -> str:
        try:
            return subprocess.run(["sysctl", "-n", key], capture_output=True, text=True).stdout.strip()
        except Exception:
            return ""

    mem = sysctl("hw.memsize")
    return {
        "chip": sysctl("machdep.cpu.brand_string") or platform.processor(),
        "cores": sysctl("hw.ncpu"),
        "memory_gb": round(int(mem) / 2**30, 1) if mem.isdigit() else None,
        "os": platform.platform(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "z3": z3.get_version_string(),
        "date": time.strftime("%Y-%m-%d %H:%M"),
    }


def _meta_path(out: Path) -> Path:
    return out.with_name(out.stem + "_meta.json")


def sweep(fleets, loads, sizes, seeds, timeout_s, out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    meta = machine_info() | {"fleets": fleets, "loads": loads, "sizes": sizes,
                             "seeds": seeds, "timeout_s": timeout_s,
                             "orders_per_truck": ORDERS_PER_TRUCK, "rules": RULES}
    _meta_path(out).write_text(json.dumps(meta, indent=2))
    print(f"{meta['chip']} · Python {meta['python']} · Z3 {meta['z3']} · timeout {timeout_s}s", flush=True)

    with out.open("w") as f:
        for fleet in fleets:
            for load in loads:
                for n in sizes:
                    rows = [run_one(n, load, s, fleet, timeout_s) for s in range(seeds)]
                    for r in rows:
                        f.write(json.dumps(r) + "\n")
                    f.flush()
                    totals = [r["total_ms"] for r in rows]
                    verdicts = {v: sum(r["verdict"] == v for r in rows) for v in ("sat", "unsat", "timeout")}
                    print(f"{fleet:5} load={load:<4} n={n:<4} trucks={rows[0]['n_vehicles']:<3} "
                          f"median={statistics.median(totals):>10.1f} ms  max={max(totals):>10.1f} ms  "
                          f"{verdicts}", flush=True)
                    # Larger n at this load only gets harder: stop once most instances time out
                    if verdicts["timeout"] * 2 > seeds:
                        print(f"      stopping {fleet} load={load}: most instances hit the {timeout_s}s limit",
                              flush=True)
                        break


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def _read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _series(rows: list[dict]) -> dict[tuple[str, float], list[dict]]:
    """(fleet, load) -> per-n summary points."""
    groups: dict[tuple[str, float, int], list[dict]] = {}
    for r in rows:
        groups.setdefault((r["fleet"], r["load"], r["n_orders"]), []).append(r)
    series: dict[tuple[str, float], list[dict]] = {}
    for (fleet, load, n), rs in sorted(groups.items()):
        totals = sorted(r["total_ms"] for r in rs)
        series.setdefault((fleet, load), []).append({
            "n": n,
            "trucks": rs[0]["n_vehicles"],
            "vars": rs[0]["n_vars"],
            "median_total": statistics.median(totals),
            "median_check": statistics.median(r["check_ms"] for r in rs),
            "median_encode": statistics.median(r["encode_ms"] for r in rs),
            "max_total": totals[-1],
            "sat": sum(r["verdict"] == "sat" for r in rs),
            "unsat": sum(r["verdict"] == "unsat" for r in rs),
            "timeout": sum(r["verdict"] == "timeout" for r in rs),
            "count": len(rs),
        })
    return series


def _fit(xs: list[float], ys: list[float]) -> tuple[float, float, float]:
    """Least squares y = a + b x. Returns (a, b, r2)."""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx if sxx else 0.0
    a = my - b * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (a + b * x)) ** 2 for x, y in zip(xs, ys))
    return a, b, (1 - ss_res / ss_tot) if ss_tot else 1.0


def summary(path: Path) -> None:
    rows = _read(path)
    if _meta_path(path).exists():
        m = json.loads(_meta_path(path).read_text())
        print(f"Machine: {m['chip']} ({m['cores']} cores, {m['memory_gb']} GB) · {m['arch']} · "
              f"Python {m['python']} · Z3 {m['z3']} · timeout {m['timeout_s']}s · {m['date']}\n")
    for (fleet, load), pts in _series(rows).items():
        print(f"== fleet={fleet}  load={load} ==")
        print(f"{'n':>5} {'trucks':>6} {'bool vars':>9} {'encode':>10} {'check':>10} {'total':>10} "
              f"{'max':>10} {'local k':>8}  sat/unsat/timeout")
        prev = None
        for p in pts:
            k = ""
            if prev and p["median_total"] > 0 and prev["median_total"] > 0 and not p["timeout"]:
                k = f"{math.log(p['median_total'] / prev['median_total']) / math.log(p['n'] / prev['n']):.2f}"
            print(f"{p['n']:>5} {p['trucks']:>6} {p['vars']:>9} {p['median_encode']:>8.1f}ms "
                  f"{p['median_check']:>8.1f}ms {p['median_total']:>8.1f}ms {p['max_total']:>8.1f}ms "
                  f"{k:>8}  {p['sat']}/{p['unsat']}/{p['timeout']}")
            prev = p

        clean = [p for p in pts if not p["timeout"] and p["median_total"] > 0]
        if len(clean) >= 3:
            ns = [p["n"] for p in clean]
            logt = [math.log10(p["median_total"]) for p in clean]
            _, b_pow, r2_pow = _fit([math.log10(x) for x in ns], logt)
            _, b_exp, r2_exp = _fit(ns, logt)
            print(f"   power law  t ~ n^{b_pow:.2f}            R2={r2_pow:.3f}")
            print(f"   exponential t ~ 10^({b_exp:.4f} n)  R2={r2_exp:.3f}  "
                  f"(time x10 every {1 / b_exp:.0f} orders)" if b_exp > 0 else "")
        for limit in (1_000, 10_000):
            hit = next((p["n"] for p in pts if p["median_total"] >= limit or p["timeout"] * 2 > p["count"]), None)
            print(f"   median first reaches {limit / 1000:.0f}s at n = {hit if hit else 'not reached'}")
        first_to = next((p["n"] for p in pts if p["timeout"]), None)
        print(f"   first timeout at n = {first_to if first_to else 'none'}\n")


# Ordinal blue ramp, light -> dark = lighter -> heavier day (validated: one hue, monotone
# lightness, light end clears the surface at 2:1)
LOAD_COLORS = ["#86b6ef", "#3987e5", "#1c5cab", "#0d366b"]
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"


def plot(path: Path, out: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = _read(path)
    series = _series(rows)
    timeout_ms = max(r["timeout_s"] for r in rows) * 1000
    loads = sorted({load for _, load in series})
    color = {load: LOAD_COLORS[i] for i, load in enumerate(loads[-len(LOAD_COLORS):])}
    fleets = [f for f in ("grow", "fixed") if any(k[0] == f for k in series)]

    plt.rcParams.update({"font.size": 9, "text.color": INK, "axes.labelcolor": INK_2,
                         "xtick.color": INK_2, "ytick.color": INK_2})
    fig, axes = plt.subplots(1, len(fleets), figsize=(6.0 * len(fleets), 4.3),
                             squeeze=False, sharey=True, facecolor=SURFACE)
    for ax, fleet in zip(axes[0], fleets):
        ends: dict[tuple[int, float], list[str]] = {}   # series ending at the same point share a label
        ax.set_facecolor(SURFACE)
        for spine in ("top", "right"):
            ax.spines[spine].set_visible(False)
        for spine in ("left", "bottom"):
            ax.spines[spine].set_color(GRID)
        ax.grid(True, which="major", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        ax.axhline(timeout_ms, color=INK_2, linestyle=":", linewidth=1)
        ax.axhline(1000, color=INK_2, linestyle="--", linewidth=0.8)

        for load in loads:
            pts = series.get((fleet, load))
            if not pts:
                continue
            ns = [p["n"] for p in pts]
            ys = [min(p["median_total"], timeout_ms) for p in pts]
            c = color[load]
            ax.plot(ns, ys, color=c, linewidth=2, marker="o", markersize=6,
                    markeredgecolor=SURFACE, markeredgewidth=1.5, label=f"{load:.0%} full", zorder=3)
            to = [(p["n"], timeout_ms) for p in pts if p["timeout"] * 2 > p["count"]]
            if to:
                ax.scatter(*zip(*to), marker="X", s=80, color=c, edgecolors=SURFACE,
                           linewidths=1.2, zorder=4)
            ends.setdefault((ns[-1], round(math.log10(ys[-1]), 1)), []).append(f"{load:.0%}")

        for (x, logy), names in ends.items():
            ax.annotate(", ".join(names), (x, 10 ** logy), xytext=(7, -9), textcoords="offset points",
                        va="center", fontsize=8, color=INK_2)

        ax.set_yscale("log")
        ax.set_xlabel("Number of orders")
        ax.set_title(f"Fleet grows with orders (1 truck per {ORDERS_PER_TRUCK})" if fleet == "grow"
                     else "Fixed fleet (2 trucks)", fontsize=10, color=INK, loc="left")
        x0 = ax.get_xlim()[0]
        ax.text(x0, timeout_ms * 1.12, f"{timeout_ms / 1000:.0f} s limit", fontsize=8, color=INK_2)
        ax.text(x0, 1000 * 1.12, "1 s", fontsize=8, color=INK_2)

    axes[0][0].set_ylabel("Median time to plan, ms (log scale)")
    axes[0][-1].legend(title="Day load", fontsize=8, title_fontsize=8, frameon=False, loc="lower right")
    fig.suptitle("Z3 planning time vs number of orders · Apple M1 · \u2716 = most instances hit the limit",
                 fontsize=10, color=INK, x=0.01, ha="left")
    fig.tight_layout()
    out.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out, dpi=160, facecolor=SURFACE)
    print(f"wrote {out}")


def main() -> None:
    p = argparse.ArgumentParser(description="Experiment G: Z3 solve time vs number of orders")
    p.add_argument("what", choices=["run", "summary", "plot"])
    p.add_argument("--fleet", nargs="+", default=["grow", "fixed"], choices=["grow", "fixed"])
    p.add_argument("--loads", nargs="+", type=float, default=DEFAULT_LOADS)
    p.add_argument("--sizes", nargs="+", type=int, default=DEFAULT_SIZES)
    p.add_argument("--seeds", type=int, default=DEFAULT_SEEDS)
    p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="per-instance limit, seconds")
    p.add_argument("--out", type=Path, default=None)
    p.add_argument("--rules", choices=["base", "full"], default="base",
                   help="full: add distance/terrain/daily-distance data so R10, R11, R14 apply")
    a = p.parse_args()
    global RULES
    RULES = a.rules
    if a.out is None:
        a.out = OUT if a.rules == "base" else OUT.with_name(OUT.stem + "_routes.jsonl")
    if a.what == "run":
        sweep(a.fleet, a.loads, a.sizes, a.seeds, a.timeout, a.out)
        summary(a.out)
    elif a.what == "summary":
        summary(a.out)
    else:
        plot(a.out, PLOT if a.rules == "base" else PLOT.with_name(PLOT.stem + "_routes.png"))


if __name__ == "__main__":
    sys.exit(main())
