"""Re-grade captured model patches in OFFICIAL prebuilt SWE-bench images on
Modal Sandboxes.

Why not `swebench.harness.run_evaluation --modal true`: that backend always
BUILDS instance images from setup scripts (ubuntu:22.04 + env script) and the
unpinned build currently resolves a pytest whose class-scoped-fixture errors
mass-fail matplotlib's suite even under gold patches (verified: 2430/2476
PASS_TO_PASS failures with a gold-identical patch, shakedown_treat_t0).
This script instead uses the official prebuilt `swebench/sweb.eval.x86_64.*`
registry images (correctly pinned envs) in Modal Sandboxes, applies the
captured patch to a clean checkout, and runs the OFFICIAL eval script with the
repo's official-log grader — the same grading path the in-loop reward uses,
but from the captured patch artifact, so patch capture itself is validated.

Usage:
  MODAL_PROFILE=sentinel python experiments/step_refresh/regrade_sandbox.py \
      --run-folder workspace/logs/step_refresh/micro_modal_baseline \
      --concurrency 6
Reads predictions_t{tid}.jsonl (from run_official_eval.py --dry-run) and
writes official_eval_sandbox/results.json in the run folder.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from benchmark.swebench.data_loader import SWEBenchDataLoader  # noqa: E402
from benchmark.swebench.modal_executor import ModalSWEBenchExecutor  # noqa: E402

PATCH_MARKER = "__REGRADE_PATCH_EOF__"


async def grade_one(instance, patch: str, logs_dir: Path, timeout: int) -> dict:
    ex = ModalSWEBenchExecutor(
        instance=instance,
        logs_dir=logs_dir,
        timeout=300,
        grading_timeout=timeout,
        name_suffix="_regrade",
        sandbox_timeout=timeout + 900,
    )
    try:
        await ex.start_container()
        if patch.strip():
            out, rc = await ex.execute_command(
                f"cd /testbed && git checkout -- . && git clean -fd -q && "
                f"cat > /tmp/model.patch <<'{PATCH_MARKER}'\n{patch}\n{PATCH_MARKER}\n"
                f"git apply --whitespace=nowarn /tmp/model.patch && echo APPLIED_OK"
            )
            applied = "APPLIED_OK" in (out or "")
            if not applied:
                return {"resolved": False, "applied": False,
                        "error": (out or "")[-500:]}
        else:
            applied = False
        reward, results = await ex.run_tests()
        return {"resolved": bool(reward > 0), "applied": applied or not patch.strip(),
                "summary": results.get("summary")}
    except Exception as e:
        return {"resolved": False, "applied": None, "error": str(e)[:500]}
    finally:
        try:
            await ex.cleanup()
        except Exception:
            pass


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-folder", required=True, type=Path)
    ap.add_argument("--dataset", default="princeton-nlp/SWE-bench_Verified")
    ap.add_argument("--split", default="test")
    ap.add_argument("--concurrency", type=int, default=6)
    ap.add_argument("--grading-timeout", type=int, default=900)
    args = ap.parse_args()

    from src.step_refresh import set_sink
    set_sink("sandbox_lifecycle", args.run_folder / "official_eval_sandbox" / "sandbox_lifecycle.jsonl")

    loader = SWEBenchDataLoader(dataset_name=args.dataset, split=args.split)
    by_id = {i.instance_id: i for i in loader.load_instances()}

    jobs = []
    for pred_file in sorted(args.run_folder.glob("predictions_t*.jsonl")):
        tid = pred_file.stem.split("_t")[-1]
        for line in pred_file.read_text().splitlines():
            if not line.strip():
                continue
            p = json.loads(line)
            jobs.append((tid, p["instance_id"], p.get("model_patch", "")))
    if not jobs:
        print("No predictions_t*.jsonl found — run run_official_eval.py --dry-run first",
              file=sys.stderr)
        return 1
    print(f"{len(jobs)} gradings queued (concurrency {args.concurrency})")

    sem = asyncio.Semaphore(args.concurrency)
    results = {}

    async def run_job(tid, iid, patch):
        async with sem:
            logs_dir = args.run_folder / "official_eval_sandbox" / f"t{tid}" / iid
            logs_dir.mkdir(parents=True, exist_ok=True)
            r = await grade_one(by_id[iid], patch, logs_dir, args.grading_timeout)
            results[f"t{tid}/{iid}"] = r
            print(f"  t{tid} {iid}: resolved={r['resolved']} applied={r.get('applied')}"
                  + (f" err={r['error'][:80]}" if r.get("error") else ""))

    await asyncio.gather(*(run_job(*j) for j in jobs))

    out = args.run_folder / "official_eval_sandbox" / "results.json"
    out.write_text(json.dumps(results, indent=2))
    n_res = sum(1 for r in results.values() if r["resolved"])
    print(f"\nResolved {n_res}/{len(results)} -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
