"""
Which route rule costs the time? Experiment H days solved with four rule sets.

    python -m experiments.route_ablation      # -> results/exp_h_route_ablation.jsonl + table

  base     no route data (R1-R9, as in the original study)
  R10+R11  distance and terrain data only (no daily limits)
  R14      daily distance limits only (no range or terrain data)
  full     R10, R11 and R14

Same days as Experiment H (70% load, hidden valid plan, mixed instructions).
"""
from __future__ import annotations
import json
import statistics as st
import time
from pathlib import Path

from core.json_validator import validate_constraints
from core.solver import solve
from experiments.complexity import build_base, build_instructions
from experiments.route_attrs import add_route_attributes

OUT = Path("results/exp_h_route_ablation.jsonl")
CELLS = [(2, 250), (2, 500), (10, 50), (10, 100)]
DENSITIES = [0, 1]
SEEDS = 3
LIMIT_S = 60


def variant(orders, vehicles, which):
    if which == "R10+R11":
        return orders, [v.model_copy(update={"daily_distance_limit_km": None}) for v in vehicles]
    if which == "R14":
        return ([o.model_copy(update={"terrain": None}) for o in orders],
                [v.model_copy(update={"max_distance_km": None}) for v in vehicles])
    return orders, vehicles


def main():
    rows = []
    with OUT.open("w") as f:
        for m, n in CELLS:
            for d in DENSITIES:
                for s in range(SEEDS):
                    o0, v0, ref = build_base(n, s, m)
                    instr = build_instructions(o0, v0, ref, round(d * n), "mixed", s)
                    o1, v1, _ = add_route_attributes(o0, v0, f"h:{n}:{s}:{m}", ref=ref)
                    for which in ("base", "R10+R11", "R14", "full"):
                        o, v = (o0, v0) if which == "base" else variant(o1, v1, which)
                        cs = validate_constraints(instr, o, v).constraints
                        t = time.perf_counter()
                        r = solve(o, v, cs, timeout_ms=LIMIT_S * 1000)
                        row = {"trucks": m, "n_orders": n, "density": d, "seed": s, "rules": which,
                               "verdict": "timeout" if r.timed_out else ("sat" if r.feasible else "unsat"),
                               "n_assertions": r.n_assertions,
                               "total_ms": round((time.perf_counter() - t) * 1000, 1)}
                        rows.append(row)
                        f.write(json.dumps(row) + "\n")
                        f.flush()
    print(f"{'trucks':>6} {'orders':>6} | " + " | ".join(f"{w:>9}" for w in ("base", "R10+R11", "R14", "full")))
    for m, n in CELLS:
        med = {w: st.median(r["total_ms"] for r in rows if (r["trucks"], r["n_orders"], r["rules"]) == (m, n, w)) / 1000
               for w in ("base", "R10+R11", "R14", "full")}
        print(f"{m:>6} {n:>6} | " + " | ".join(f"{med[w]:8.2f}s" for w in med))


if __name__ == "__main__":
    main()
