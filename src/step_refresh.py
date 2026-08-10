"""Step-refresh experiment support: refresh modes, delta ledger, instrumentation.

Prompt-assembly + logging only. No admission, verification, or queue logic here.

Refresh modes (config `refresh`):
  legacy_full   — repo default: windowed board re-render every step (unchanged).
  dispatch_only — board rendered ONCE at delegation start; frozen for the
                  delegation's lifetime (baseline arm).
  every_step    — frozen dispatch block + append-only [BOARD UPDATE] ledger of
                  entries admitted after the dispatch high-water mark, excluding
                  the viewer thread's own entries (treatment arm).
"""
from __future__ import annotations

import contextvars
import hashlib
import json
import re
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

REFRESH_MODES = ("legacy_full", "dispatch_only", "every_step")

# --------------------------------------------------------------------------
# Per-LLM-call metadata, merged into events.jsonl by AsyncLLM.
# --------------------------------------------------------------------------
current_call_meta: contextvars.ContextVar[Optional[Dict[str, Any]]] = (
    contextvars.ContextVar("current_call_meta", default=None)
)


def set_call_meta(**kwargs: Any) -> None:
    current_call_meta.set({k: v for k, v in kwargs.items() if v is not None})


def clear_call_meta() -> None:
    current_call_meta.set(None)


# --------------------------------------------------------------------------
# Run-scoped JSONL sinks (deltas.jsonl / tool_calls.jsonl), same pattern as
# events.jsonl in async_llm: module-level path + threading lock, sync append.
# --------------------------------------------------------------------------
_sinks: Dict[str, Path] = {}
_sink_lock = threading.Lock()


def set_sink(name: str, path: Optional[Path]) -> None:
    with _sink_lock:
        if path is None:
            _sinks.pop(name, None)
        else:
            _sinks[name] = Path(path)


def emit(name: str, record: Dict[str, Any]) -> None:
    with _sink_lock:
        path = _sinks.get(name)
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception:
            pass


# --------------------------------------------------------------------------
# Delta ledger: per-delegation accumulator of board entries admitted after the
# dispatch snapshot. Entries enter exactly once, tagged with arrival step.
# --------------------------------------------------------------------------
class DeltaLedger:
    def __init__(self, task_id: str, thread_id: int, delegation_id: int,
                 dispatch_hwm: int, board_start_time: float):
        self.task_id = task_id
        self.thread_id = int(thread_id)
        self.delegation_id = int(delegation_id)
        self.hwm = int(dispatch_hwm)
        self._board_start = float(board_start_time)
        self.lines: List[str] = []
        self.n_entries = 0

    def absorb(self, board_len: int, new_entries: List[Dict[str, Any]],
               arrival_step: int) -> int:
        """Add peer entries [hwm..board_len) to the ledger. Returns count added."""
        added = 0
        added_meta: List[Dict[str, Any]] = []
        for offset, e in enumerate(new_entries):
            idx = self.hwm + offset
            if int(e.get("thread_id", -1)) == self.thread_id:
                continue  # own entries are already in this agent's memory/NOTE history
            rel_min = (float(e.get("ts", 0.0)) - self._board_start) / 60.0
            self.lines.append(
                f"[arrived step {arrival_step}] "
                f"[t{e.get('thread_id')}/{e.get('type')} +{rel_min:.1f}m] "
                f"{e.get('content', '')}"
            )
            added += 1
            added_meta.append({
                "index": idx,
                "type": e.get("type"),
                "writer_thread": e.get("thread_id"),
                "writer_delegation": e.get("delegation_id"),
                "admitted_ts": e.get("ts"),
            })
        self.hwm = int(board_len)
        if added:
            self.n_entries += added
            emit("deltas", {
                "ts": time.time(),
                "task_id": self.task_id,
                "thread_id": self.thread_id,
                "delegation_id": self.delegation_id,
                "arrival_step": arrival_step,
                "n_new": added,
                "entries": added_meta,
            })
        return added

    def render_section(self) -> str:
        if not self.lines:
            return ""
        return (
            "\n==== BOARD UPDATE (peer entries admitted since your dispatch snapshot) ====\n"
            + "\n".join(self.lines)
            + "\n"
        )


TREATMENT_SYSTEM_PARAGRAPH = (
    "BOARD UPDATES: While you work, new entries admitted to the shared board by "
    "peer threads are appended at the end of your prompt in a [BOARD UPDATE] "
    "section. Treat these deltas as authoritative shared state: drop any "
    "hypothesis of yours that a delta FAIL entry contradicts, and if a delta "
    "already completes your claimed task (e.g. a verified peer fix covering the "
    "same defect), finish early citing that entry instead of re-deriving it."
)


# --------------------------------------------------------------------------
# Tool-call normalization for DER (exact-match variant).
# --------------------------------------------------------------------------
_WS_RE = re.compile(r"\s+")


def normalize_command(command: str) -> str:
    """Whitespace-collapse + strip; lowercases the program word only."""
    s = _WS_RE.sub(" ", str(command or "").strip())
    if not s:
        return s
    parts = s.split(" ", 1)
    head = parts[0].lower()
    return head if len(parts) == 1 else f"{head} {parts[1]}"


def obs_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8", "replace")).hexdigest()[:16]


def prefix_sha(prompt: str) -> Optional[str]:
    """SHA of the static prefix (everything before the Runtime State marker)."""
    marker = "\n==== Runtime State ====\n"
    idx = prompt.find(marker)
    if idx <= 0:
        return None
    return hashlib.sha256(prompt[:idx].encode("utf-8", "replace")).hexdigest()[:16]


def log_tool_call(task_id: str, thread_id: int, delegation_id: int, step: int,
                  command: str, exit_code: Any, observation: str,
                  refresh_mode: str) -> None:
    emit("tool_calls", {
        "ts": time.time(),
        "task_id": task_id,
        "thread_id": int(thread_id),
        "delegation_id": int(delegation_id),
        "step": int(step),
        "refresh_mode": refresh_mode,
        "command": str(command or "")[:4000],
        "normalized_command": normalize_command(command)[:4000],
        "exit_code": exit_code,
        "obs_hash": obs_hash(observation),
        "observation": str(observation or "")[:2000],
    })
