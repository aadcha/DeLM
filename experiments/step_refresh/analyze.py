"""Analysis for the step-refresh experiment.

Subcommands:
  smoke-check --baseline DIR --treatment DIR
      Mechanism verification on the smoke tasks: deltas present in treatment
      prompts, per-delegation prefix stability, cache-hit parity, log
      completeness. Prints projected micro-run OpenRouter cost.
  analyze --baseline DIR --treatment DIR --out RESULTS_DIR
      Full micro-run metrics: DER (exact + embedding matchers) with a
      paired-by-task bootstrap CI, staleness histograms, delta-arrival stats,
      cost/tokens/cache per arm. Writes JSON + printable summary.

DER operationalization (fixed before the micro run):
  A tool call c by thread T "re-derives" a board fact if some entry e admitted
  by thread U != T BEFORE c's LLM step has a producing call pc (the last tool
  call of U's delegation before e's admission) that matches c:
    (a) exact:    normalize(c.command) == normalize(pc.command)
    (b) semantic: cosine(embed(c.observation), embed(pc.observation)) >= 0.9
  DER = matched calls / all aci tool calls. Reported separately per matcher.
Staleness caveat: dispatch-time "first sight" means the entry was AVAILABLE at
snapshot render (index < high-water mark), not necessarily selected into the
windowed block; delta-based sight (treatment) is exact.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sys
from collections import defaultdict
from pathlib import Path

_WS_RE = re.compile(r"\s+")


def normalize_command(command: str) -> str:
    """Mirror of src.step_refresh.normalize_command (kept dependency-free so
    the analysis venv doesn't need the repo's requirements)."""
    s = _WS_RE.sub(" ", str(command or "").strip())
    if not s:
        return s
    parts = s.split(" ", 1)
    head = parts[0].lower()
    return head if len(parts) == 1 else f"{head} {parts[1]}"

PRICE_IN, PRICE_OUT, PRICE_CACHED = 0.50e-6, 3.00e-6, 0.05e-6  # $/token


def read_jsonl(path: Path):
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except Exception:
            pass
    return out


def load_run(folder: Path) -> dict:
    folder = Path(folder)
    run = {
        "folder": folder,
        "events": read_jsonl(folder / "events.jsonl"),
        "deltas": read_jsonl(folder / "deltas.jsonl"),
        "tool_calls": read_jsonl(folder / "tool_calls.jsonl"),
        "lessons": {},
    }
    lessons_dir = folder / "lessons"
    if lessons_dir.exists():
        for f in lessons_dir.glob("*.jsonl"):
            if f.name.endswith("_lifecycle.jsonl"):
                continue
            run["lessons"][f.stem] = read_jsonl(f)
    return run


def task_of(event_task_id: str) -> str:
    return str(event_task_id or "").split("#")[0]


# ---------------------------------------------------------------- cost/tokens

def cost_stats(run: dict) -> dict:
    per_task = defaultdict(lambda: {"cost": 0.0, "prompt_tokens": 0,
                                    "completion_tokens": 0, "cached_tokens": 0,
                                    "calls": 0})
    for e in run["events"]:
        t = task_of(e.get("task_id"))
        d = per_task[t]
        d["cost"] += float(e.get("cost") or 0.0)
        d["prompt_tokens"] += int(e.get("prompt_tokens") or 0)
        d["completion_tokens"] += int(e.get("completion_tokens") or 0)
        d["cached_tokens"] += int(e.get("cache_read_tokens") or 0)
        d["calls"] += 1
    tasks = dict(per_task)
    n = max(1, len(tasks))
    agg = {
        "n_tasks": len(tasks),
        "cost_total": sum(d["cost"] for d in tasks.values()),
        "cost_per_task": sum(d["cost"] for d in tasks.values()) / n,
        "prompt_tokens_per_task": sum(d["prompt_tokens"] for d in tasks.values()) / n,
        "completion_tokens_per_task": sum(d["completion_tokens"] for d in tasks.values()) / n,
        "llm_calls_per_task": sum(d["calls"] for d in tasks.values()) / n,
        "cache_hit_rate": (
            sum(d["cached_tokens"] for d in tasks.values())
            / max(1, sum(d["prompt_tokens"] for d in tasks.values()))
        ),
        "per_task": tasks,
    }
    return agg


# ---------------------------------------------------------------------- DER

def _producing_calls(run: dict) -> dict:
    """{task: [(entry, producing_call_or_None)]} for admitted entries."""
    calls_by_td = defaultdict(list)
    for tc in run["tool_calls"]:
        calls_by_td[(tc["task_id"], tc["thread_id"], tc["delegation_id"])].append(tc)
    for lst in calls_by_td.values():
        lst.sort(key=lambda x: x["ts"])
    out = defaultdict(list)
    for task_key, entries in run["lessons"].items():
        for e in entries:
            task_id = None
            # lessons file stem is task id with '/'->'_'; tool_calls carry the
            # real instance_id, which contains no '/', so stems match directly.
            task_id = task_key
            tid = e.get("thread_id")
            did = e.get("delegation_id")
            cands = calls_by_td.get((task_id, tid, did), [])
            pc = None
            for tc in cands:
                if tc["ts"] < float(e.get("ts", 0)):
                    pc = tc
                else:
                    break
            out[task_id].append((e, pc))
    return out


def der_for_run(run: dict, embedder=None) -> dict:
    prod = _producing_calls(run)
    calls_by_task = defaultdict(list)
    for tc in run["tool_calls"]:
        calls_by_task[tc["task_id"]].append(tc)

    per_task = {}
    emb_cache = {}

    def embed(texts):
        new = [t for t in texts if t not in emb_cache]
        if new and embedder is not None:
            vecs = embedder.encode(new, normalize_embeddings=True,
                                   show_progress_bar=False)
            for t, v in zip(new, vecs):
                emb_cache[t] = v

    for task_id, calls in calls_by_task.items():
        pairs = prod.get(task_id, [])
        n = 0
        exact_hits = 0
        emb_hits = 0
        if embedder is not None:
            embed([(tc.get("observation") or "")[:1500] for tc in calls]
                  + [((pc.get("observation") or "")[:1500]) for _e, pc in pairs if pc])
        for tc in sorted(calls, key=lambda x: x["ts"]):
            n += 1
            nc = tc.get("normalized_command") or normalize_command(tc.get("command", ""))
            matched_exact = False
            matched_emb = False
            for e, pc in pairs:
                if pc is None:
                    continue
                if e.get("thread_id") == tc.get("thread_id"):
                    continue
                if float(e.get("ts", 0)) >= float(tc["ts"]):
                    continue
                pnc = pc.get("normalized_command") or normalize_command(pc.get("command", ""))
                if not matched_exact and pnc and pnc == nc:
                    matched_exact = True
                if (embedder is not None and not matched_emb):
                    a = emb_cache.get((tc.get("observation") or "")[:1500])
                    b = emb_cache.get((pc.get("observation") or "")[:1500])
                    if a is not None and b is not None and float(a @ b) >= 0.9:
                        matched_emb = True
                if matched_exact and (matched_emb or embedder is None):
                    break
            exact_hits += int(matched_exact)
            emb_hits += int(matched_emb)
        per_task[task_id] = {"n_calls": n, "exact_hits": exact_hits, "emb_hits": emb_hits}
    return per_task


def paired_bootstrap(base_pt: dict, treat_pt: dict, key: str, iters=10000, seed=42):
    tasks = sorted(set(base_pt) & set(treat_pt))
    if not tasks:
        return None
    rng = random.Random(seed)

    def der(sample, pt):
        calls = sum(pt[t]["n_calls"] for t in sample)
        hits = sum(pt[t][key] for t in sample)
        return hits / max(1, calls)

    point = der(tasks, treat_pt) - der(tasks, base_pt)
    diffs = []
    for _ in range(iters):
        s = [tasks[rng.randrange(len(tasks))] for _ in tasks]
        diffs.append(der(s, treat_pt) - der(s, base_pt))
    diffs.sort()
    lo = diffs[int(0.025 * iters)]
    hi = diffs[int(0.975 * iters) - 1]
    return {"tasks": len(tasks), "diff": point, "ci95": [lo, hi],
            "base": der(tasks, base_pt), "treat": der(tasks, treat_pt)}


# ----------------------------------------------------------------- staleness

def staleness(run: dict, arm: str) -> dict:
    """Per admitted entry x per other thread: admission -> first availability.

    Availability = dispatch snapshot of a delegation whose first LLM call is
    after admission (both arms), or delta arrival (treatment only, exact).
    Uses events meta (step==1 marks a delegation's dispatch render).
    """
    first_llm = {}
    for e in run["events"]:
        m = e.get("meta") or {}
        if m.get("phase") != "implementer" or m.get("step") != 1:
            continue
        key = (task_of(e.get("task_id")), m.get("thread_id"), m.get("delegation_id"))
        # events lack epoch ts in a convenient numeric form; parse ISO ts
        try:
            from datetime import datetime
            ts = datetime.fromisoformat(e["ts"]).timestamp()
        except Exception:
            continue
        if key not in first_llm or ts < first_llm[key]:
            first_llm[key] = ts

    delta_seen = defaultdict(dict)  # (task, viewer_thread) -> {entry_idx: ts}
    for d in run["deltas"]:
        for ent in d.get("entries", []):
            k = (d["task_id"], d["thread_id"])
            idx = ent.get("index")
            if idx is not None and idx not in delta_seen[k]:
                delta_seen[k][idx] = d["ts"]

    lat = []
    censored = 0
    for task_key, entries in run["lessons"].items():
        threads = sorted({e.get("thread_id") for e in entries} |
                         {k[1] for k in first_llm if k[0] == task_key})
        for idx, e in enumerate(entries):
            ets = float(e.get("ts", 0))
            for v in threads:
                if v is None or v == e.get("thread_id"):
                    continue
                cands = []
                for (t, tid, did), ts in first_llm.items():
                    if t == task_key and tid == v and ts >= ets:
                        cands.append(ts)
                ds = delta_seen.get((task_key, v), {}).get(idx)
                if ds is not None:
                    cands.append(ds)
                if cands:
                    lat.append(min(cands) - ets)
                else:
                    censored += 1
    lat.sort()

    def pct(p):
        return lat[min(len(lat) - 1, int(p * len(lat)))] if lat else None
    return {
        "arm": arm, "n_pairs": len(lat), "censored": censored,
        "p50_s": pct(0.5), "p90_s": pct(0.9), "mean_s": (sum(lat) / len(lat)) if lat else None,
        "histogram_edges_s": [0, 30, 60, 120, 300, 600, 1200, 1e9],
        "histogram_counts": [
            sum(1 for x in lat if lo <= x < hi)
            for lo, hi in zip([0, 30, 60, 120, 300, 600, 1200],
                              [30, 60, 120, 300, 600, 1200, 1e9])
        ],
    }


def delta_stats(run: dict) -> dict:
    per_task = defaultdict(lambda: {"deltas": 0, "entries": 0, "steps": []})
    for d in run["deltas"]:
        t = per_task[d["task_id"]]
        t["deltas"] += 1
        t["entries"] += int(d.get("n_new") or 0)
        t["steps"].append(d.get("arrival_step"))
    n = max(1, len(per_task))
    return {
        "tasks_with_deltas": len(per_task),
        "deltas_per_task": sum(t["deltas"] for t in per_task.values()) / n,
        "entries_per_delta": (
            sum(t["entries"] for t in per_task.values())
            / max(1, sum(t["deltas"] for t in per_task.values()))
        ),
        "arrival_steps": sorted(
            s for t in per_task.values() for s in t["steps"] if s is not None
        ),
        "per_task": {k: {kk: vv for kk, vv in v.items()} for k, v in per_task.items()},
    }


# -------------------------------------------------------------- smoke checks

def smoke_check(base_dir: Path, treat_dir: Path) -> int:
    ok = True
    base, treat = load_run(base_dir), load_run(treat_dir)

    def check(name, cond, detail=""):
        nonlocal ok
        print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))
        ok = ok and bool(cond)

    print("== Log completeness ==")
    for arm, run in (("baseline", base), ("treatment", treat)):
        check(f"{arm}: events.jsonl", len(run["events"]) > 0, f"{len(run['events'])} events")
        check(f"{arm}: tool_calls.jsonl", len(run["tool_calls"]) > 0, f"{len(run['tool_calls'])} calls")
        check(f"{arm}: lessons files", len(run["lessons"]) > 0, f"{len(run['lessons'])} tasks")

    print("== Refresh-mode wiring ==")
    modes_b = {(e.get("meta") or {}).get("refresh_mode") for e in base["events"]} - {None}
    modes_t = {(e.get("meta") or {}).get("refresh_mode") for e in treat["events"]} - {None}
    check("baseline events tagged dispatch_only", modes_b == {"dispatch_only"}, str(modes_b))
    check("treatment events tagged every_step", modes_t == {"every_step"}, str(modes_t))

    print("== Deltas appear in treatment prompts ==")

    def count_delta_prompts(run_dir: Path) -> int:
        n = 0
        for traj in sorted(Path(run_dir).glob("trajectories/*.json")):
            if traj.name.endswith("_divergence.json"):
                continue
            try:
                data = json.loads(traj.read_text())
            except Exception:
                continue
            for att in data.get("attempts", []) or []:
                impl = att.get("implementer_agent") or {}
                for st in impl.get("trace", []) or []:
                    if "==== BOARD UPDATE" in (st.get("raw_input") or ""):
                        n += 1
        return n

    delta_prompts_t = count_delta_prompts(treat_dir)
    delta_prompts_b = count_delta_prompts(base_dir)
    check("treatment prompts contain BOARD UPDATE sections", delta_prompts_t > 0,
          f"{delta_prompts_t} prompts")
    check("baseline prompts contain NO BOARD UPDATE", delta_prompts_b == 0,
          f"{delta_prompts_b} prompts")
    check("treatment deltas.jsonl non-empty", len(treat["deltas"]) > 0,
          f"{len(treat['deltas'])} delta events")
    check("baseline has NO delta events", len(base["deltas"]) == 0,
          f"{len(base['deltas'])} delta events")

    print("== Prefix stability per delegation ==")
    for arm, run in (("baseline", base), ("treatment", treat)):
        shas = defaultdict(set)
        for e in run["events"]:
            m = e.get("meta") or {}
            if m.get("phase") == "implementer" and m.get("prefix_sha"):
                shas[(task_of(e.get("task_id")), m.get("thread_id"),
                      m.get("delegation_id"))].add(m["prefix_sha"])
        bad = {k: v for k, v in shas.items() if len(v) > 1}
        check(f"{arm}: prefix_sha constant within each delegation",
              len(bad) == 0 and len(shas) > 0,
              f"{len(shas)} delegations, {len(bad)} unstable")

    print("== Cost + cache ==")
    cb, ct = cost_stats(base), cost_stats(treat)
    for arm, c in (("baseline", cb), ("treatment", ct)):
        print(f"  {arm}: {c['n_tasks']} tasks | ${c['cost_total']:.3f} total "
              f"| ${c['cost_per_task']:.3f}/task | cache_hit={c['cache_hit_rate']:.1%} "
              f"| {c['llm_calls_per_task']:.0f} calls/task")

    smoke_avg = (cb["cost_per_task"] + ct["cost_per_task"]) / 2 if cb["n_tasks"] and ct["n_tasks"] else 0
    # micro: 12 tasks x 2 arms; smoke tasks are easy — medium-heavy micro set,
    # scale by 1.5x as a planning buffer.
    proj = smoke_avg * 12 * 2 * 1.5
    print(f"\n  Projected micro-run OpenRouter cost: ~${proj:.2f} "
          f"(12 tasks x 2 arms x 1.5 difficulty buffer; smoke avg ${smoke_avg:.3f}/task)")
    print(f"  Hard cap: $40 OpenRouter — {'WITHIN' if proj <= 40 else 'EXCEEDS'} cap")
    return 0 if ok else 1


# ------------------------------------------------------------------ analyze

def evaluate_gate(result: dict) -> dict:
    """Pre-registered gate (decided before data): proceed to 50-task pilot iff
    (1) treatment DER < baseline DER on BOTH matchers with paired 95% CI
        excluding zero (CI entirely below 0),
    (2) treatment cost/task did not increase by more than 5%,
    (3) deltas actually arrived mid-task (else UNPOWERED, revisit task
        selection, not the hypothesis)."""
    be = result["der"]["paired_bootstrap_exact"] or {}
    bm = result["der"]["paired_bootstrap_embedding"] or {}
    der_ok = bool(be and bm
                  and be["diff"] < 0 and bm["diff"] < 0
                  and be["ci95"][1] < 0 and bm["ci95"][1] < 0)
    cb = result["cost"]["baseline"]["cost_per_task"]
    ct = result["cost"]["treatment"]["cost_per_task"]
    cost_ok = ct <= cb * 1.05 if cb else False
    ds = result["delta_stats_treatment"]
    steps = ds.get("arrival_steps") or []
    powered = bool(steps) and ds.get("tasks_with_deltas", 0) >= 6
    if not powered:
        verdict = "UNPOWERED"
    elif der_ok and cost_ok:
        verdict = "PROCEED"
    else:
        verdict = "NULL"
    return {"verdict": verdict, "der_ok": der_ok, "cost_ok": cost_ok,
            "powered": powered,
            "cost_delta_pct": ((ct - cb) / cb * 100) if cb else None}


def write_plots(result: dict, out_dir: Path) -> list:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    made = []
    arms = [a for a in ("baseline", "treatment", "legacy") if a in result["der"]["per_arm"]]

    # DER bars per matcher
    fig, axes = plt.subplots(1, 2, figsize=(9, 3.6))
    for ax, key, title in zip(axes, ("exact_hits", "emb_hits"),
                              ("DER — exact command match", "DER — embedding >= 0.9")):
        vals = []
        for arm in arms:
            pt = result["der"]["per_arm"][arm]
            calls = sum(v["n_calls"] for v in pt.values())
            hits = sum(v[key] for v in pt.values())
            vals.append(hits / max(1, calls))
        ax.bar(arms, vals, color=["#888", "#2b6cb0", "#b08b2b"][:len(arms)])
        for i, v in enumerate(vals):
            ax.text(i, v, f"{v:.3f}", ha="center", va="bottom", fontsize=9)
        ax.set_title(title, fontsize=10)
        ax.set_ylabel("DER")
    fig.tight_layout()
    p = out_dir / "der.png"
    fig.savefig(p, dpi=150)
    plt.close(fig)
    made.append(p)

    # Staleness histograms
    fig, ax = plt.subplots(figsize=(7, 3.6))
    edges = [0, 30, 60, 120, 300, 600, 1200]
    labels = ["<30s", "30-60s", "1-2m", "2-5m", "5-10m", "10-20m", ">20m"]
    width = 0.8 / max(1, len(arms))
    for i, arm in enumerate(arms):
        st = result["staleness"].get(arm)
        if not st:
            continue
        counts = st["histogram_counts"]
        total = max(1, sum(counts))
        xs = [j + i * width for j in range(len(counts))]
        ax.bar(xs, [c / total for c in counts], width=width, label=arm)
    ax.set_xticks([j + 0.4 for j in range(len(labels))])
    ax.set_xticklabels(labels, fontsize=8)
    ax.set_ylabel("fraction of (entry, thread) pairs")
    ax.set_title("Staleness: admission → first availability to other threads", fontsize=10)
    ax.legend()
    fig.tight_layout()
    p = out_dir / "staleness.png"
    fig.savefig(p, dpi=150)
    plt.close(fig)
    made.append(p)

    # Delta arrival steps
    steps = result["delta_stats_treatment"].get("arrival_steps") or []
    if steps:
        fig, ax = plt.subplots(figsize=(6, 3.2))
        ax.hist(steps, bins=range(1, max(steps) + 2), color="#2b6cb0", rwidth=0.9)
        ax.set_xlabel("implementer step at delta arrival")
        ax.set_ylabel("delta events")
        ax.set_title("Treatment: when board deltas arrive", fontsize=10)
        fig.tight_layout()
        p = out_dir / "delta_arrival.png"
        fig.savefig(p, dpi=150)
        plt.close(fig)
        made.append(p)
    return made


def staleness_legacy(run: dict) -> dict:
    """Legacy arm: board re-renders every step, so availability = next
    implementer LLM call of the other thread after admission."""
    from datetime import datetime
    calls_by_thread = defaultdict(list)
    for e in run["events"]:
        m = e.get("meta") or {}
        if m.get("phase") != "implementer":
            continue
        try:
            ts = datetime.fromisoformat(e["ts"]).timestamp()
        except Exception:
            continue
        calls_by_thread[(task_of(e.get("task_id")), m.get("thread_id"))].append(ts)
    for v in calls_by_thread.values():
        v.sort()
    lat, censored = [], 0
    for task_key, entries in run["lessons"].items():
        threads = {k[1] for k in calls_by_thread if k[0] == task_key}
        for e in entries:
            ets = float(e.get("ts", 0))
            for v in threads:
                if v is None or v == e.get("thread_id"):
                    continue
                later = [t for t in calls_by_thread.get((task_key, v), []) if t >= ets]
                if later:
                    lat.append(later[0] - ets)
                else:
                    censored += 1
    lat.sort()

    def pct(p):
        return lat[min(len(lat) - 1, int(p * len(lat)))] if lat else None
    return {
        "arm": "legacy", "n_pairs": len(lat), "censored": censored,
        "p50_s": pct(0.5), "p90_s": pct(0.9),
        "mean_s": (sum(lat) / len(lat)) if lat else None,
        "histogram_edges_s": [0, 30, 60, 120, 300, 600, 1200, 1e9],
        "histogram_counts": [
            sum(1 for x in lat if lo <= x < hi)
            for lo, hi in zip([0, 30, 60, 120, 300, 600, 1200],
                              [30, 60, 120, 300, 600, 1200, 1e9])
        ],
    }


def analyze(base_dir: Path, treat_dir: Path, out_dir: Path,
            legacy_dir: Path = None) -> int:
    base, treat = load_run(base_dir), load_run(treat_dir)
    legacy = load_run(legacy_dir) if legacy_dir else None
    out_dir.mkdir(parents=True, exist_ok=True)

    print("Loading sentence-transformers (local) ...")
    from sentence_transformers import SentenceTransformer
    embedder = SentenceTransformer("all-MiniLM-L6-v2")

    print("Computing DER (baseline) ...")
    der_b = der_for_run(base, embedder)
    print("Computing DER (treatment) ...")
    der_t = der_for_run(treat, embedder)
    per_arm = {"baseline": der_b, "treatment": der_t}
    if legacy:
        print("Computing DER (legacy, supplementary) ...")
        per_arm["legacy"] = der_for_run(legacy, embedder)

    boot_exact = paired_bootstrap(der_b, der_t, "exact_hits")
    boot_emb = paired_bootstrap(der_b, der_t, "emb_hits")

    result = {
        "der": {"per_arm": per_arm,
                "paired_bootstrap_exact": boot_exact,
                "paired_bootstrap_embedding": boot_emb},
        "staleness": {"baseline": staleness(base, "baseline"),
                      "treatment": staleness(treat, "treatment")},
        "delta_stats_treatment": delta_stats(treat),
        "cost": {"baseline": cost_stats(base), "treatment": cost_stats(treat)},
    }
    if legacy:
        result["staleness"]["legacy"] = staleness_legacy(legacy)
        result["cost"]["legacy"] = cost_stats(legacy)
        result["der"]["paired_bootstrap_exact_legacy_vs_treatment"] = (
            paired_bootstrap(per_arm["legacy"], der_t, "exact_hits"))
        result["der"]["paired_bootstrap_embedding_legacy_vs_treatment"] = (
            paired_bootstrap(per_arm["legacy"], der_t, "emb_hits"))
    result["gate"] = evaluate_gate(result)

    plots = write_plots(result, out_dir)
    (out_dir / "analysis.json").write_text(json.dumps(result, indent=2, default=str))
    print("\nDER paired bootstrap (exact):", boot_exact)
    print("DER paired bootstrap (embedding):", boot_emb)
    print("Gate:", json.dumps(result["gate"], indent=2))
    print(f"Wrote {out_dir/'analysis.json'} and {len(plots)} plots")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("smoke-check", "analyze"):
        p = sub.add_parser(name)
        p.add_argument("--baseline", required=True, type=Path)
        p.add_argument("--treatment", required=True, type=Path)
        if name == "analyze":
            p.add_argument("--out", required=True, type=Path)
            p.add_argument("--legacy", type=Path, default=None)
    args = ap.parse_args()
    if args.cmd == "smoke-check":
        return smoke_check(args.baseline, args.treatment)
    return analyze(args.baseline, args.treatment, args.out, legacy_dir=args.legacy)


if __name__ == "__main__":
    sys.exit(main())
