"""Collect per-thread model patches from a run folder and grade them with the
official swebench harness on Modal (images build/pull on Modal, not locally).

Usage:
  python experiments/step_refresh/run_official_eval.py \
      --run-folder workspace/logs/step_refresh/micro_modal_baseline \
      --run-id micro_baseline

Writes predictions_t{tid}.jsonl per thread slot and invokes
`python -m swebench.harness.run_evaluation --modal true` once per slot
(run_id "<run-id>_t{tid}"), so per-thread official results are recorded and
pass@4 is derivable. Requires MODAL_PROFILE to point at a valid profile.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

MODEL_NAME = "delm-step-refresh"
# result folders look like: <instance_id>_t<tid>_<timestamp>/logs/model_patch.diff
FOLDER_RE = re.compile(r"^(?P<iid>.+?)_t(?P<tid>\d+)_(?P<ts>\d{8}_\d{6})$")


def collect(run_folder: Path) -> dict:
    """{tid: {instance_id: (timestamp, patch_text)}} keeping the NEWEST folder."""
    by_thread: dict = defaultdict(dict)
    for d in sorted(run_folder.iterdir()):
        if not d.is_dir():
            continue
        m = FOLDER_RE.match(d.name)
        if not m:
            continue
        patch_file = d / "logs" / "model_patch.diff"
        if not patch_file.exists():
            continue
        iid, tid, ts = m.group("iid"), int(m.group("tid")), m.group("ts")
        prev = by_thread[tid].get(iid)
        if prev is None or ts > prev[0]:
            by_thread[tid][iid] = (ts, patch_file.read_text(encoding="utf-8"))
    return by_thread


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-folder", required=True, type=Path)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--dataset", default="princeton-nlp/SWE-bench_Verified")
    ap.add_argument("--max-workers", type=int, default=6)
    ap.add_argument("--dry-run", action="store_true", help="write predictions, skip harness")
    args = ap.parse_args()

    by_thread = collect(args.run_folder)
    if not by_thread:
        print(f"No model_patch.diff files under {args.run_folder}", file=sys.stderr)
        return 1

    rc_total = 0
    for tid, preds in sorted(by_thread.items()):
        pred_path = args.run_folder / f"predictions_t{tid}.jsonl"
        with pred_path.open("w", encoding="utf-8") as f:
            for iid, (_ts, patch) in sorted(preds.items()):
                f.write(json.dumps({
                    "instance_id": iid,
                    "model_name_or_path": MODEL_NAME,
                    "model_patch": patch,
                }) + "\n")
        print(f"[t{tid}] {len(preds)} predictions -> {pred_path}")
        if args.dry_run:
            continue
        cmd = [
            sys.executable, "-m", "swebench.harness.run_evaluation",
            "--dataset_name", args.dataset,
            "--predictions_path", str(pred_path),
            "--run_id", f"{args.run_id}_t{tid}",
            "--max_workers", str(args.max_workers),
            "--modal", "true",
        ]
        print("  running:", " ".join(cmd))
        rc = subprocess.call(cmd)
        rc_total |= rc
    return rc_total


if __name__ == "__main__":
    sys.exit(main())
