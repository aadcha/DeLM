"""Generate all RESULTS.md figures with one consistent, validated style.

Palette (validated via dataviz six-checks, light surface):
  baseline #2a78d6 (blue) · treatment #eb6834 (orange) · legacy #1baf7a (aqua)
Fixed arm→hue assignment everywhere; direct value labels on every bar
(contrast-WARN relief for the aqua slot); recessive axes; no dual axes.
"""
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = Path(__file__).resolve().parent
OUT = HERE / "results"
ANALYSIS = json.load(open(OUT / "analysis.json"))

ARMS = ["baseline", "treatment", "legacy"]
COLOR = {"baseline": "#2a78d6", "treatment": "#eb6834", "legacy": "#1baf7a"}
INK, INK2 = "#1f1f1e", "#5f5e57"

plt.rcParams.update({
    "font.size": 9, "text.color": INK, "axes.labelcolor": INK2,
    "xtick.color": INK2, "ytick.color": INK2, "axes.edgecolor": "#d8d7cf",
    "figure.facecolor": "white", "axes.facecolor": "white",
})


def _style(ax):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.grid(axis="y", color="#eceae2", linewidth=0.8, zorder=0)
    ax.set_axisbelow(True)
    ax.tick_params(length=0)


def _bars(ax, values, fmt="{:.0f}", ylim_pad=1.18):
    xs = range(len(ARMS))
    ax.bar(xs, values, width=0.62, color=[COLOR[a] for a in ARMS], zorder=3)
    for i, v in enumerate(values):
        ax.text(i, v, " " + fmt.format(v), ha="center", va="bottom",
                fontsize=9, color=INK, fontweight="bold")
    ax.set_xticks(list(xs))
    ax.set_xticklabels(ARMS, fontsize=8.5)
    ax.set_ylim(0, max(values) * ylim_pad)
    _style(ax)


# ---------------------------------------------------------------- headline 1
def fig_compute():
    c = ANALYSIS["cost"]
    tool_calls = {a: sum(v["n_calls"] for v in ANALYSIS["der"]["per_arm"][a].values()) / 12
                  for a in ARMS}
    wall = {"baseline": 242, "treatment": 196, "legacy": 243}  # results.csv means
    panels = [
        ("LLM calls / task", [c[a]["llm_calls_per_task"] for a in ARMS], "{:.0f}"),
        ("tool commands / task", [tool_calls[a] for a in ARMS], "{:.0f}"),
        ("wall-clock / task (s)", [wall[a] for a in ARMS], "{:.0f}"),
        ("prompt tokens / task (k)", [c[a]["prompt_tokens_per_task"] / 1000 for a in ARMS], "{:.0f}"),
        ("output tokens / task (k)", [c[a]["completion_tokens_per_task"] / 1000 for a in ARMS], "{:.1f}"),
        ("cost / task ($)", [c[a]["cost_per_task"] for a in ARMS], "{:.3f}"),
    ]
    fig, axes = plt.subplots(2, 3, figsize=(9.2, 5.4))
    for ax, (title, vals, fmt) in zip(axes.flat, panels):
        _bars(ax, vals, fmt)
        ax.set_title(title, fontsize=9.5, color=INK, pad=6)
    fig.suptitle("Compute: every_step agents do ~20% less work; token overhead keeps dollars flat",
                 fontsize=11, color=INK, y=0.99)
    fig.tight_layout(rect=(0, 0, 1, 0.96))
    fig.savefig(OUT / "headline_compute.png", dpi=150)
    plt.close(fig)


# ---------------------------------------------------------------- headline 2
def fig_accuracy():
    threads = {"baseline": 23, "treatment": 27, "legacy": 24}
    regrade = {"baseline": 22, "treatment": 26, "legacy": 24}
    pass4 = {"baseline": 7, "treatment": 9, "legacy": 8}
    fig, axes = plt.subplots(1, 3, figsize=(9.2, 3.1))
    specs = [
        ("threads passed (of 48)\nin-loop grade", threads, 48),
        ("threads passed (of 48)\nindependent re-grade", regrade, 48),
        ("tasks solved, pass@4 (of 12)", pass4, 12),
    ]
    for ax, (title, d, denom) in zip(axes, specs):
        _bars(ax, [d[a] for a in ARMS], ylim_pad=1.28)
        ax.set_title(title, fontsize=9.5, color=INK, pad=6)
    fig.suptitle("Accuracy: treatment ahead in every view — directional only at n=12 "
                 "(paired CI on threads: −4 to +23 pts)", fontsize=11, color=INK, y=1.0)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(OUT / "headline_accuracy.png", dpi=150)
    plt.close(fig)


# ------------------------------------------------------------------- restyle
def fig_der():
    fig, axes = plt.subplots(1, 2, figsize=(9.2, 3.4))
    for ax, key, title in zip(axes, ("exact_hits", "emb_hits"),
                              ("DER — exact command match", "DER — observation embedding ≥ 0.9")):
        vals = []
        for a in ARMS:
            pt = ANALYSIS["der"]["per_arm"][a]
            vals.append(sum(v[key] for v in pt.values()) /
                        max(1, sum(v["n_calls"] for v in pt.values())))
        _bars(ax, vals, "{:.3f}")
        ax.set_title(title, fontsize=9.5, color=INK, pad=6)
    fig.suptitle("Duplicated-exploration rate (pre-registered primary metric): no reduction",
                 fontsize=11, color=INK, y=0.99)
    fig.tight_layout(rect=(0, 0, 1, 0.93))
    fig.savefig(OUT / "der.png", dpi=150)
    plt.close(fig)


def fig_staleness():
    labels = ["<30s", "30-60s", "1-2m", "2-5m", "5-10m", "10-20m", ">20m"]
    fig, ax = plt.subplots(figsize=(8.2, 3.4))
    width = 0.26
    for i, a in enumerate(ARMS):
        st = ANALYSIS["staleness"].get(a)
        counts = st["histogram_counts"]
        total = max(1, sum(counts))
        xs = [j + (i - 1) * width for j in range(len(counts))]
        ax.bar(xs, [c / total for c in counts], width=width - 0.02,
               color=COLOR[a], label=a, zorder=3)
    ax.set_xticks(range(len(labels)))
    ax.set_xticklabels(labels, fontsize=8.5)
    ax.set_ylabel("fraction of (entry → other thread) pairs")
    ax.set_title("How long before a board entry becomes visible to other threads",
                 fontsize=10.5, color=INK, pad=8)
    ax.legend(frameon=False, fontsize=9)
    _style(ax)
    fig.tight_layout()
    fig.savefig(OUT / "staleness.png", dpi=150)
    plt.close(fig)


def fig_delta_arrival():
    steps = ANALYSIS["delta_stats_treatment"]["arrival_steps"]
    fig, ax = plt.subplots(figsize=(6.4, 3.0))
    ax.hist(steps, bins=range(1, max(steps) + 2), color=COLOR["treatment"],
            rwidth=0.88, zorder=3)
    ax.set_xlabel("implementer step at delta arrival")
    ax.set_ylabel("delta events")
    ax.set_title("Treatment: board deltas land mid-task (median step 13)",
                 fontsize=10.5, color=INK, pad=8)
    _style(ax)
    fig.tight_layout()
    fig.savefig(OUT / "delta_arrival.png", dpi=150)
    plt.close(fig)


def fig_citation():
    """Stacked decomposition of DER: blind rediscovery vs informed re-runs.
    Bar total = the original pre-registered DER; the orange (blind) segment is
    the waste the hypothesis targeted. Legacy uses coverage-adjusted rates."""
    ca = json.load(open(OUT / "citation_analysis.json"))
    adj = ca["legacy_coverage_adjusted"]

    def rates(kind):
        out = []
        for a in ARMS:
            if a == "legacy":
                out.append((adj[f"{kind}_blind_rate"], adj[f"{kind}_informed_rate"]))
            else:
                s = ca["arms"][a]["summary"]
                out.append((s[f"{kind}_blind_rate"], s[f"{kind}_informed_rate"]))
        return out

    fig, axes = plt.subplots(1, 2, figsize=(9.2, 3.6))
    for ax, kind, title in zip(axes, ("exact", "emb"),
                               ("exact command match", "observation embedding ≥ 0.9")):
        vals = rates(kind)
        xs = range(len(ARMS))
        blind = [v[0] for v in vals]
        informed = [v[1] for v in vals]
        ax.bar(xs, blind, width=0.62, color="#eb6834", zorder=3,
               edgecolor="white", linewidth=1.5, label="blind rediscovery")
        ax.bar(xs, informed, bottom=blind, width=0.62, color="#c9c7bc", zorder=3,
               edgecolor="white", linewidth=1.5, label="informed re-run (peer entry visible)")
        for i, (b, inf) in enumerate(zip(blind, informed)):
            ax.text(i, b / 2, f"{b:.3f}", ha="center", va="center",
                    fontsize=8.5, color="white", fontweight="bold")
            ax.text(i, b + inf, f" {b + inf:.3f}", ha="center", va="bottom",
                    fontsize=8.5, color=INK2)
        ax.set_xticks(list(xs))
        ax.set_xticklabels(["baseline", "treatment", "legacy*"], fontsize=8.5)
        ax.set_title(f"DER decomposed — {title}", fontsize=9.5, color=INK, pad=6)
        ax.set_ylim(0, 0.52)
        _style(ax)
    axes[0].legend(frameon=False, fontsize=8, loc="upper left")
    fig.suptitle("Flat total DER hides a ~5× drop in blind rediscovery (orange); "
                 "informed re-runs replace it", fontsize=11, color=INK, y=0.99)
    fig.tight_layout(rect=(0, 0, 1, 0.92))
    fig.savefig(OUT / "citation_der.png", dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    fig_compute()
    fig_accuracy()
    fig_der()
    fig_staleness()
    fig_delta_arrival()
    fig_citation()
    print("wrote 6 figures to", OUT)
