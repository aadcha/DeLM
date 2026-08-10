# DeLM SWE-bench harness — architecture notes for the step-refresh experiment

Commit studied: `2d0ea48` (Initial commit), branch `step-refresh-exp`.
Scope: the SWE-bench path only (`bench_swebench.py` entrypoint).

## Execution topology

```
bench_swebench.py --config <yaml> --tasks id1,id2
  └─ SWEBenchOrchestra.run()                       src/runners/swebench_orchestrator.py
       └─ per task: N solver threads (n_solvers), one SharedLessons board per task
            └─ SWEBenchRunner.run()                src/runners/solver_thread.py
                 └─ PlannerAgent loop (max_attempts) with tools:
                      DelegateTaskTool  ──►  SWEBenchImplementerRunner.run()
                      SubmitTool        ──►  executor.run_tests() (in-container grade)
                           └─ SWEBenchImplementerAgent.step() × max_steps (50)
                                └─ env.step(action) ──► SWEBenchExecutor (docker CLI)
```

- One task = N parallel "solver threads" (config `n_solvers`; paper X). Each thread
  has its own PlannerAgent, its own Docker container (`make_env(thread_id)`), and
  delegates to ImplementerAgents. All N threads share one `SharedLessons` board.
- "Attempt" in the paper ≈ solver thread here. Reward = max over threads (pass@N);
  avg@1 = passed_threads / total_threads.

## (a) Where per-step prompts are assembled

- **Implementer** (the agent that runs tool commands): `SWEBenchImplementerAgent.step()`
  (`src/agents/swebench_implementer_agent.py:306`) calls `build_implementer_prompt(...)`
  (`src/prompts/swebench_local.py:197`). The prompt is **fully rebuilt every step** —
  this is NOT an append-only chat: memory (compacted, last ~8 records), observation,
  state line, step counter, and the shared-lessons block are re-interpolated each step.
- Two templates exist:
  - default (`SWEBENCH_IMPLEMENTER_PROMPT_TEMPLATE`): step counter at the TOP,
    lessons mid-prompt → no stable prefix at all.
  - cache-static (`SWEBENCH_IMPLEMENTER_PROMPT_CACHE_STATIC_TEMPLATE`, selected by
    `prompt_cache_static_layout`): static prefix (task/context/command docs/format
    rules), then `==== Runtime State ====` with all per-step dynamics at the tail.
    `AsyncLLM._split_cacheable_prompt` splits on exactly that marker.
- **Planner**: `PlannerAgent.step()` (`src/agents/planner_agent.py:161`) rebuilds its
  prompt per attempt, including its own lessons render (window 2000 tokens).

## (b) Where C (board) snapshots are taken — KEY DEVIATION FROM THE EXPERIMENT SPEC

The spec assumed "each agent snapshots C once at dispatch and is blind until its task
ends." **The code does not do this.** In the default render mode (`full`):

- The implementer re-renders the board **at every step** inside
  `SWEBenchImplementerAgent.step()` (lines 322–377): `shared_lessons.render(...)`
  takes a fresh lock-protected snapshot of `_entries`, then applies **windowed,
  priority-based selection** (`read()`/`_select_entries`: dedupe, priority
  FACT/concrete-OBSERVED > FAIL > OBSERVED > TRIED, newest-first, ~1000-token window).
- The planner does the same per attempt (2000-token window).

So the repo's default is neither of the spec's arms: it is a *per-step windowed
re-render placed mid-prompt* (lossy, unordered w.r.t. admission, no delta notion).
Adaptation (documented in the spec's own "adapt and document" clause):

- `refresh=dispatch_only` (baseline arm, matches the paper §3.1 description and the
  spec's baseline): render the board ONCE at delegation start; freeze that block for
  the delegation's lifetime; place it in the static prompt prefix.
- `refresh=every_step` (treatment arm): same frozen dispatch block, PLUS an
  append-only `[BOARD UPDATE]` ledger at the prompt tail (after observation, before
  the action request) containing raw entries `k+1..k'` admitted since the dispatch
  high-water mark, excluding the viewer's own thread's entries (those are already in
  its memory/NOTE history). Each entry enters the ledger exactly once, tagged with
  its arrival step; the ledger grows monotonically within a delegation.
- The repo's legacy behavior remains available as `refresh=legacy_full` (default, so
  non-experiment users see no change).
- Both arms force the cache-static template so the static prefix is byte-stable
  within a delegation; the "prefix byte-identity" test asserts (1) prefix stability
  across steps and (2) treatment prompt == baseline prompt at equal state, modulo
  the `[BOARD UPDATE]` section and the treatment's one extra system paragraph.
- Note: since the prompt is rebuilt per step (memory/observation change mid-prompt in
  BOTH arms), true token-prefix append-onlyness is impossible in this codebase; the
  meaningful KV-cache property is the stable static prefix, which both arms preserve
  identically. Gemini implicit caching applies to that prefix; measured via
  `cached_tokens` in usage.

Board high-water mark: `SharedLessons._entries` list index. With this experiment's
feature flags (claims disabled, patch_summary latest-wins disabled — the preset's
values) the list is strictly append-only, so indices are stable. A new read-only
accessor `entries_since(k)` returns `(len, entries[k:])` under the lock.

## (c) Where entries are appended (admission)

`SWEBenchImplementerRunner.run()` (`src/runners/implementer_runner.py:256–307`):
after each LLM response is parsed, the required NOTE section is verified
(`verify_notes` deterministic mode by default, `src/verifier.py`) and each surviving
note is admitted via `SharedLessons.note()` (`src/shared_lessons.py:160`), which
applies type validation, length caps (100 chars; PATCH_SUMMARY 300), the routine-
TRIED suppression filter, per-delegation caps, then appends to `_entries` and the
per-task JSONL (`workspace/logs/<run>/lessons/<task>.jsonl`). **Admission timestamps
(`ts`) and thread/delegation ids are already logged per entry — this gives the
staleness histogram's "admission time" side for free.** We do not modify any of this.

## (d) Where tool execution happens (→ Modal Sandboxes)

`SWEBenchEnvironment.step()` (`benchmark/bench_swebench.py:355`) routes `aci_command`
actions through `ACIToolManager` to `SWEBenchExecutor`
(`benchmark/swebench/swebench_executor.py`), which shells out to the local **docker
CLI**: `docker pull swebench/sweb.eval.x86_64.<id>:latest`, `docker run -d`,
`docker exec -i` per command, and `run_tests()` executes the eval script in the same
container for the in-loop reward. The executor is hardcoded at
`benchmark/bench_swebench.py:158`.

Modal port: a `ModalSWEBenchExecutor` with the same interface (`start_container`,
`execute_command`, `run_tests`, `get_file_content`, `write_file`, `list_files`,
`cleanup`) backed by `modal.Sandbox` on the same registry image, selected by a new
`executor_backend: docker|modal` config key. Sandboxes only run tool commands — the
OpenRouter key never leaves the local process (all LLM calls go through local
`AsyncLLM`). Official-harness evaluation (`swebench` 4.1.0, Modal backend) runs
post-hoc on the final patches; in-loop `run_tests` rewards are unchanged.

## Instrumentation surfaces (existing → added)

Existing:
- `events.jsonl` (`base/engine/async_llm.py`): per LLM call — ts, task_id
  (`<task>#t<tid>`), role, model, prompt/completion tokens, authoritative OpenRouter
  cost (`usage.include=True`), latency; cache fields only if top-level.
- `lessons/<task>.jsonl`: every admitted entry with ts/thread/delegation/type/content.
- `trajectories/*.json`: per-thread step records (action incl. command, observation,
  raw prompt via `raw_input`).
- `lessons/<task>_lifecycle.jsonl`: render/selection stats.

Added for this experiment (logging only, no behavior change):
- events.jsonl: nested `prompt_tokens_details.cached_tokens` extraction (Gemini
  implicit-cache hits were invisible before); per-call meta via contextvar — phase,
  step, thread, delegation, board_len_seen, refresh_mode, prompt_chars, prefix_sha.
- `deltas.jsonl`: one row per delta injection — task, thread, delegation, step,
  entry indices/types/writer-threads.
- `tool_calls.jsonl`: one row per executed command — task, thread, delegation, step,
  ts, raw + normalized command, exit code, observation text (truncated) + hash.
- `sandbox_lifecycle.jsonl` (Modal arm): create/teardown/runtime per sandbox.

## Other notes / gotchas

- `SWEBenchRunner` (solver_thread) and the planner see the board via windowed
  renders; we leave planner behavior UNTOUCHED in both arms — arms differ only in
  implementer prompt assembly.
- Config preset `config/presets/swebench_gemini.yaml` = paper's Gemini setup:
  `google/gemini-3-flash-preview` via OpenRouter (slug verified live), n_solvers=2,
  max_attempts=6, max_steps=50, 480s wall-clock cap/task, deterministic note
  verifier, patch_summary on, claims off. The experiment uses n_solvers=4 (spec:
  X=4) and raises the wall-clock cap for the LOCAL smoke only (x86 emulation on
  Apple Silicon via colima is slow; Modal is x86-native so caps revert there).
- `no_progress` early stop (8 identical commands) and step/exec timeouts exist —
  relevant when interpreting DER denominators.
- Entries have no ids; index order in the per-task JSONL matches `_entries` order
  under this experiment's flags (append-only; the PATCH_SUMMARY latest-wins
  replacement path that violates this is disabled).
