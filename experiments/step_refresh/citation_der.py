"""Citation-aware DER re-analysis. Post-hoc and exploratory, not pre-registered.

Splits every DER hit from the micro run into:

  informed:  the matching peer board entry was visible in the agent's prompt
              (raw_input) at the step the duplicated call was issued: the agent
              re-ran something it could see a peer had already done.
  blind:     no matching peer entry was visible: the agent re-derived the
              probe with no way of knowing a peer had done it.

Visibility is ground truth, not modeled: trajectories store the full raw_input
per step, and board entries render verbatim as `[t{n}/{TYPE} +X.Xm] {content}`
in all three arms (verified for dispatch snapshots, treatment BOARD UPDATE
blocks, and legacy windowed re-renders).

A stricter "cited" tier flags informed hits whose raw_response (the agent's
DISCUSSION text that issued the call) explicitly references the board/peers.
Pattern-based, so treat as a lower bound on deliberate verification.

The question this answers: does blind DER drop in treatment vs baseline
(paired bootstrap, same 12 tasks, seed 42)? If yes, the pre-registered null
was a metric artifact, since verification was counted as waste. If blind DER
is flat, the null stands on its own terms.
"""
from __future__ import annotations

import argparse
import json
import random
import re
from collections import defaultdict
from pathlib import Path

from analyze import load_run, normalize_command, _producing_calls

CITE_RE = re.compile(
    r"(?i)(peer|board|shared lesson|other thread|another thread|\bt[0-3]\b['’s]*\s*"
    r"(note|entry|finding|patch|attempt|report)|already\s+(tried|ran|tested|confirmed|"
    r"reported|verified|observed)|as\s+(noted|reported)\s+by)"
)


def _ws(s: str) -> str:
    return " ".join((s or "").split())


# ------------------------------------------------------- trajectory prompt map

def load_prompts(folder: Path) -> dict:
    """{(task, thread, delegation, call_idx): (raw_input, raw_response)}.

    call_idx is the 0-based rank of the tool call within its
    (task, thread, delegation) episode when sorted by ts, verified to align
    with the implementer trace index (the trace's trailing finish/submit step
    has no tool call and is never referenced).
    """
    out = {}
    for f in (folder / "trajectories").glob("*_t[0-9]_*.json"):
        m = re.match(r"(.+)_t(\d)_\d{8}_\d{6}$", f.stem)
        if not m:
            continue
        task, thread = m.group(1), int(m.group(2))
        d = json.loads(f.read_text(encoding="utf-8"))
        for a in d.get("attempts", []):
            imp = a.get("implementer_agent")
            if not imp:
                continue
            for j, st in enumerate(imp.get("trace") or []):
                out[(task, thread, a["attempt"], j)] = (
                    st.get("raw_input") or "", st.get("raw_response") or "")
    return out


# ----------------------------------------------------------- attributed DER

def citation_der_for_run(run: dict, prompts: dict, embedder=None) -> dict:
    """Same match rules as analyze.der_for_run, but each hit keeps its matching
    peer entries and is classified informed/blind against the actual prompt."""
    prod = _producing_calls(run)
    calls_by_task = defaultdict(list)
    for tc in run["tool_calls"]:
        calls_by_task[tc["task_id"]].append(tc)
    idx_within = {}
    by_td = defaultdict(list)
    for tc in run["tool_calls"]:
        by_td[(tc["task_id"], tc["thread_id"], tc["delegation_id"])].append(tc)
    for lst in by_td.values():
        lst.sort(key=lambda x: x["ts"])
        for j, tc in enumerate(lst):
            idx_within[id(tc)] = j

    emb_cache = {}

    def embed(texts):
        new = [t for t in texts if t not in emb_cache]
        if new and embedder is not None:
            vecs = embedder.encode(new, normalize_embeddings=True,
                                   show_progress_bar=False)
            for t, v in zip(new, vecs):
                emb_cache[t] = v

    per_task = {}
    examples = []
    for task_id, calls in calls_by_task.items():
        pairs = prod.get(task_id, [])
        if embedder is not None:
            embed([(tc.get("observation") or "")[:1500] for tc in calls]
                  + [((pc.get("observation") or "")[:1500]) for _e, pc in pairs if pc])
        stats = {"n_calls": 0,
                 "exact_informed": 0, "exact_blind": 0, "exact_cited": 0,
                 "emb_informed": 0, "emb_blind": 0, "emb_cited": 0}
        for tc in sorted(calls, key=lambda x: x["ts"]):
            stats["n_calls"] += 1
            nc = tc.get("normalized_command") or normalize_command(tc.get("command", ""))
            exact_entries, emb_entries = [], []
            for e, pc in pairs:
                if pc is None or e.get("thread_id") == tc.get("thread_id"):
                    continue
                if float(e.get("ts", 0)) >= float(tc["ts"]):
                    continue
                pnc = pc.get("normalized_command") or normalize_command(pc.get("command", ""))
                if pnc and pnc == nc:
                    exact_entries.append(e)
                if embedder is not None:
                    a = emb_cache.get((tc.get("observation") or "")[:1500])
                    b = emb_cache.get((pc.get("observation") or "")[:1500])
                    if a is not None and b is not None and float(a @ b) >= 0.9:
                        emb_entries.append(e)
            if not exact_entries and not emb_entries:
                continue
            key = (tc["task_id"], tc["thread_id"], tc["delegation_id"],
                   idx_within[id(tc)])
            raw_input, raw_response = prompts.get(key, ("", ""))
            prompt_ws = _ws(raw_input)
            cited = bool(CITE_RE.search(raw_response))

            def classify(entries, kind):
                if not entries:
                    return
                visible = any(_ws(e.get("content", ""))[:50] in prompt_ws
                              for e in entries if e.get("content"))
                stats[f"{kind}_informed" if visible else f"{kind}_blind"] += 1
                if visible and cited:
                    stats[f"{kind}_cited"] += 1
                if visible and cited and len(examples) < 12:
                    examples.append({
                        "task": task_id, "thread": tc["thread_id"],
                        "step": tc.get("step"), "kind": kind,
                        "command": (tc.get("command") or "")[:120],
                        "cite_snippet": raw_response[:300],
                    })
            classify(exact_entries, "exact")
            classify(emb_entries, "emb")
        per_task[task_id] = stats
    return {"per_task": per_task, "examples": examples}


# ------------------------------------------------------------------ bootstrap

def paired_bootstrap_rate(base_pt, treat_pt, num_keys, iters=10000, seed=42):
    """CI on treatment-baseline difference of sum(nums)/sum(n_calls),
    resampling tasks with replacement (paired)."""
    tasks = sorted(set(base_pt) & set(treat_pt))

    def rate(sample, pt):
        num = sum(sum(pt[t][k] for k in num_keys) for t in sample)
        den = sum(pt[t]["n_calls"] for t in sample)
        return num / max(1, den)

    point = rate(tasks, treat_pt) - rate(tasks, base_pt)
    rng = random.Random(seed)
    diffs = []
    for _ in range(iters):
        sample = [tasks[rng.randrange(len(tasks))] for _ in tasks]
        diffs.append(rate(sample, treat_pt) - rate(sample, base_pt))
    diffs.sort()
    return {"diff": point, "ci_lo": diffs[int(0.025 * iters)],
            "ci_hi": diffs[int(0.975 * iters) - 1]}


# ------------------------------------------------------------------------ main

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--baseline", required=True, type=Path)
    ap.add_argument("--treatment", required=True, type=Path)
    ap.add_argument("--legacy", type=Path, default=None)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    from sentence_transformers import SentenceTransformer
    embedder = SentenceTransformer("all-MiniLM-L6-v2")

    result = {"arms": {}}
    arm_dirs = {"baseline": args.baseline, "treatment": args.treatment}
    if args.legacy:
        arm_dirs["legacy"] = args.legacy
    for arm, folder in arm_dirs.items():
        run = load_run(folder)
        prompts = load_prompts(folder)
        r = citation_der_for_run(run, prompts, embedder=embedder)
        pt = r["per_task"]
        agg = {k: sum(v[k] for v in pt.values())
               for k in next(iter(pt.values()))}
        n = max(1, agg["n_calls"])
        summary = {
            "n_calls": agg["n_calls"],
            **{k: agg[k] for k in agg if k != "n_calls"},
            "exact_informed_rate": agg["exact_informed"] / n,
            "exact_blind_rate": agg["exact_blind"] / n,
            "emb_informed_rate": agg["emb_informed"] / n,
            "emb_blind_rate": agg["emb_blind"] / n,
        }
        result["arms"][arm] = {"summary": summary, "per_task": pt,
                               "examples": r["examples"]}
        print(f"{arm}: {summary}")

    b = result["arms"]["baseline"]["per_task"]
    t = result["arms"]["treatment"]["per_task"]
    result["bootstrap"] = {
        "blind_exact": paired_bootstrap_rate(b, t, ["exact_blind"]),
        "blind_emb": paired_bootstrap_rate(b, t, ["emb_blind"]),
        "informed_exact": paired_bootstrap_rate(b, t, ["exact_informed"]),
        "informed_emb": paired_bootstrap_rate(b, t, ["emb_informed"]),
    }
    for k, v in result["bootstrap"].items():
        print(f"bootstrap {k}: diff={v['diff']:+.4f} "
              f"CI95 [{v['ci_lo']:+.4f}, {v['ci_hi']:+.4f}]")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, indent=2, default=str))
    print("wrote", args.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
