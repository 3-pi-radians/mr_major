"""
Figures comparing the original rules (R1-R9) with the route rules (R10, R11, R14 added).

    python -m experiments.plot_routes   # -> results/plots/routes_scaling.png, routes_complexity.png

Palette (validated with the dataviz validator, light surface): original #257de0, route rules
#f47230; orange is below 3:1 contrast, so every series is also direct-labelled and dashed/solid.
"""
from __future__ import annotations
import json
import statistics as st
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

R = Path("results")
OUT = R / "plots"
ORIG, ROUTE = "#257de0", "#f47230"
SURFACE, INK, INK_2, GRID = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df"
LIMIT_MS = 60_000


def load(name):
    return [json.loads(l) for l in (R / name).read_text().splitlines() if l.strip()]


def style(ax):
    ax.set_facecolor(SURFACE)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.tick_params(colors=INK_2, labelsize=8)
    ax.set_yscale("log")
    ax.axhline(LIMIT_MS, color=INK_2, linestyle=":", linewidth=1)
    ax.axhline(1000, color=INK_2, linestyle="--", linewidth=0.8)


def series(ax, pts, color, dashed):
    """pts: [(n, median_ms, most_timed_out)]; returns the line's end point for its label."""
    xs = [p[0] for p in pts]
    ys = [min(p[1], LIMIT_MS) for p in pts]
    ax.plot(xs, ys, color=color, linewidth=2, linestyle="--" if dashed else "-", zorder=3)
    for x, y, to in zip(xs, ys, [p[2] for p in pts]):
        ax.plot(x, y, marker="X" if to else "o", markersize=9 if to else 6, color=color,
                markeredgecolor=SURFACE, markeredgewidth=1.5, zorder=4)
    return xs[-1], ys[-1]


def end_labels(ax, ends, log_x):
    """Direct labels at the line ends, pushed apart when the ends nearly meet."""
    (x1, y1, l1), (x2, y2, l2) = ends
    if max(y1, y2) / min(y1, y2) < 1.8:
        hi, lo = (1, 2) if y1 >= y2 else (2, 1)
        off = {hi: 7, lo: -7}
    else:
        off = {1: 0, 2: 0}
    for i, (x, y, lab) in enumerate(ends, 1):
        ax.annotate(lab, (x, y), xytext=(8, off[i]), textcoords="offset points",
                    fontsize=8, color=INK, va="center")
    right = max(x1, x2)
    ax.set_xlim(right=right * 1.9 if log_x else right * 1.28)


def cells(rows, keyf, sizef):
    groups = {}
    for r in rows:
        groups.setdefault(keyf(r), {}).setdefault(sizef(r), []).append(r)
    out = {}
    for k, by_n in groups.items():
        out[k] = [(n, st.median(r["total_ms"] for r in rs), sum(r["verdict"] == "timeout" for r in rs) * 2 > len(rs))
                  for n, rs in sorted(by_n.items())]
    return out


def fig_scaling():
    base, route = load("exp_g_scaling.jsonl"), load("exp_g_scaling_routes.jsonl")
    k = lambda r: (r["fleet"], r["load"])
    b, f = cells(base, k, lambda r: r["n_orders"]), cells(route, k, lambda r: r["n_orders"])
    panels = [("grow", 0.5, "Growing fleet (1 truck per 10 orders) · 50% load"),
              ("grow", 0.8, "Growing fleet · 80% load"),
              ("fixed", 0.5, "2 trucks · 50% load"),
              ("fixed", 0.8, "2 trucks · 80% load")]
    plt.rcParams.update({"font.size": 9, "text.color": INK})
    fig, axes = plt.subplots(2, 2, figsize=(10, 7), facecolor=SURFACE, sharey=True,
                             gridspec_kw={"hspace": 0.38, "wspace": 0.12})
    for ax, (fleet, ld, title) in zip(axes.ravel(), panels):
        style(ax)
        e1 = series(ax, b[(fleet, ld)], ORIG, True)
        e2 = series(ax, f[(fleet, ld)], ROUTE, False)
        end_labels(ax, [(*e1, "original"), (*e2, "route rules")], False)
        ax.set_title(title, loc="left", fontsize=10, color=INK)
        ax.set_xlabel("Number of orders", color=INK_2)
    for ax in axes[:, 0]:
        ax.set_ylabel("Median time to plan, ms (log scale)", color=INK_2)
    axes[0, 0].text(axes[0, 0].get_xlim()[0], LIMIT_MS * 1.15, "60 s limit", fontsize=7, color=INK_2)
    axes[0, 0].text(axes[0, 0].get_xlim()[0], 1150, "1 s", fontsize=7, color=INK_2)
    fig.suptitle("Experiment G · route rules mostly add time; at 80% load more days become quickly provable as impossible.  ✖ = most of 5 days hit the 60 s limit",
                 x=0.01, ha="left", fontsize=11, color=INK)
    fig.savefig(OUT / "routes_scaling.png", dpi=160, facecolor=SURFACE, bbox_inches="tight")


def fig_complexity():
    base, route = load("exp_h_complexity.jsonl"), load("exp_h_complexity_routes.jsonl")
    k = lambda r: (r["n_vehicles"], r["mix"])
    b, f = cells(base, k, lambda r: r["n_orders"]), cells(route, k, lambda r: r["n_orders"])
    titles = {"mixed": "mixed instructions", "precedence": "precedence only"}
    plt.rcParams.update({"font.size": 9, "text.color": INK})
    fig, axes = plt.subplots(2, 2, figsize=(10, 7), facecolor=SURFACE, sharey=True, sharex=True,
                             gridspec_kw={"hspace": 0.3, "wspace": 0.12})
    for ax, key in zip(axes.ravel(), [(2, "mixed"), (2, "precedence"), (10, "mixed"), (10, "precedence")]):
        style(ax)
        ax.set_xscale("log")
        e1 = series(ax, b[key], ORIG, True)
        e2 = series(ax, f[key], ROUTE, False)
        end_labels(ax, [(*e1, "original"), (*e2, "route rules")], True)
        ax.set_title(f"{key[0]} trucks · {titles[key[1]]}", loc="left", fontsize=10, color=INK)
        ax.set_xticks([25, 50, 100, 250, 500, 1000], ["25", "50", "100", "250", "500", "1000"])
        ax.tick_params(labelbottom=True)
    for ax in axes[1]:
        ax.set_xlabel("Number of orders (log scale)", color=INK_2)
    for ax in axes[:, 0]:
        ax.set_ylabel("Median time to plan, ms (log scale)", color=INK_2)
    axes[0, 0].text(25, LIMIT_MS * 1.15, "60 s limit", fontsize=7, color=INK_2)
    axes[0, 0].text(25, 1150, "1 s", fontsize=7, color=INK_2)
    fig.suptitle("Experiment H · every day solvable, 70% load: route rules take about 1.5× longer; "
                 "median over 18 days (6 instruction levels × 3)", x=0.01, ha="left", fontsize=11, color=INK)
    fig.savefig(OUT / "routes_complexity.png", dpi=160, facecolor=SURFACE, bbox_inches="tight")


if __name__ == "__main__":
    OUT.mkdir(parents=True, exist_ok=True)
    fig_scaling()
    fig_complexity()
    print("wrote", OUT / "routes_scaling.png", OUT / "routes_complexity.png")
