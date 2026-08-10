# Per-step shared-context refresh for DELM — micro-run results

Run dates: 2026-08-09 → 2026-08-10 · Branch `step-refresh-exp` (repo commit base `2d0ea48`)
12 SWE-bench Verified instances (frozen in `subset.json`, seed 42), X=4 solver
threads sharing one board per task, 1 seed, paired across arms.
Arms: **baseline** `dispatch_only` (board frozen at delegation dispatch),
**treatment** `every_step` (frozen snapshot + append-only tail `[BOARD UPDATE]`
deltas), **legacy** `legacy_full` (repo-default windowed per-step re-render;
supplementary, added on request — not part of the pre-registered gate).

---

## GATE VERDICT (pre-registered rule, decided before data): **NULL — do not proceed to the 50-task pilot**

The gate required treatment DER < baseline DER on BOTH matchers with the
paired 95% CI excluding zero, cost within +5%, and deltas arriving mid-task.
Deltas arrived (all 12 tasks, 84.2 delta events/task, median arrival step 13 —
the experiment was **powered**), and cost passed (+2.8%), but DER moved in the
**opposite direction** on both matchers: exact 0.214 vs 0.176
(diff +0.039, CI [−0.043, +0.111]), embedding 0.433 vs 0.367
(diff +0.066, CI [−0.035, +0.138]). Neither CI excludes zero. Under the
pre-registered rule this is a null: the hypothesis that per-step board deltas
reduce duplicated exploration is not supported at micro scale, and the point
estimates run against it. Writing up the null and stopping.

---

## DER (duplicated-exploration rate)

| arm | tool calls | DER exact | DER embedding≥0.9 |
|---|---|---|---|
| baseline (dispatch_only) | 1390 | 0.176 | 0.367 |
| treatment (every_step) | 1106 | 0.214 | 0.433 |
| legacy (repo default) | 1254 | 0.209 | 0.414 |

Paired-by-task bootstrap (10k resamples), treatment − baseline:
exact **+0.039** CI95 [−0.043, +0.111] · embedding **+0.066** CI95 [−0.035, +0.138].
Supplementary, treatment − legacy: exact +0.005 CI95 [−0.041, +0.053] — the
delta mechanism is statistically indistinguishable from the shipped windowed
re-render on DER.

![DER](results/der.png)

**Metric-validity caveat (honest read of the null).** The treatment arm made
**20% fewer tool calls** (1106 vs 1390; 119 vs 147 LLM calls/task) — shorter
trajectories — while a *larger fraction* of its calls matched a peer's earlier
probe. Both prompt guidance blocks (present in all arms) instruct agents to
*verify* peer findings before adopting them; with fresh peer state actually
visible mid-task, deliberate verification re-runs are counted by DER exactly
like wasteful rediscovery. DER as pre-registered cannot separate the two, so
this null is evidence against "deltas reduce duplicate *probing*," not
necessarily against "deltas reduce wasted work." A follow-up metric would need
to classify matched calls by whether the agent cited the peer entry (adoption/
verification) or showed no awareness of it (true re-derivation).

## Staleness (admission → first availability to another thread)

| arm | p50 | p90 | pairs | censored (never available) |
|---|---|---|---|---|
| baseline | 153 s | 259 s | 1616 | 5521 |
| treatment | **3 s** | **7 s** | 5402 | 781 |
| legacy | 3 s | 6 s | 4818 | 846 |

The mechanism itself worked exactly as designed: deltas cut peer-visibility
latency ~50× and reduced never-seen entries ~7×. (Baseline "availability" is
counted at the next delegation's dispatch snapshot; windowed-selection means
availability ≠ guaranteed rendering — see analyze.py docstring.)

![staleness](results/staleness.png)

## Delta arrival (treatment)

84.2 delta events/task, 5.3 entries/delta, arrival steps median 13 (min 2).
![arrival](results/delta_arrival.png)

## Cost / tokens / cache

| arm | $/task | LLM calls/task | cache-hit |
|---|---|---|---|
| baseline | $0.635 | 147 | 0.1% |
| treatment | $0.653 (+2.8%) | 119 | 0.1% |
| legacy | $0.620 | 135 | 0.0% |

Cache-hit ≈ 0 everywhere: OpenRouter did not surface implicit-cache tokens for
`google/gemini-3-flash-preview`; prefix stability was verified byte-level
(`prefix_sha` constant in all delegations, all arms) so this is a reporting
gap, not a prompt-assembly failure.

## Pass/fail record (NOT interpreted at n=12 — no avg@1 claims)

Threads passed per task (of 4), in-loop official-eval-script grades:

| instance | base | treat | legacy |
|---|---|---|---|
| django-11179 | 4 | 4 | 4 |
| django-11815 | 4 | 4 | 1 |
| django-13449 | 2 | 2 | 3 |
| django-13568 | 4 | 3 | 4 |
| django-16502 | 0 | 0 | 0 |
| sphinx-7757 | 4 | 4 | 3 |
| sphinx-9602 | 0 | 0 | 0 |
| sympy-14248 | 0 | 0 | 0 |
| sympy-17655 | 0 | 2 | 4 |
| sympy-21379 | 3 | 2 | 4 |
| sympy-23262 | 2 | 4 | 0 |
| sympy-24066 | 0 | 2 | 1 |
| **thread total /48** | **23** | **27** | **24** |

Independent re-grade of captured patches (clean checkout, official prebuilt
images in Modal sandboxes): baseline 22/48, treatment 26/47 (one thread
produced no patch artifact), legacy —/48 (recorded in
`micro_modal_legacy/official_eval_sandbox/results.json`). Agreement with
in-loop grades was ±1 slot per arm.

**Grading deviation (documented):** `swebench.harness.run_evaluation --modal
true` was tried first and mass-failed even a gold-identical patch
(2430/2476 PASS_TO_PASS errors — its Modal backend builds images from unpinned
setup scripts and resolved a pytest incompatible with 2023-era matplotlib
fixtures). Evaluation therefore uses the official *prebuilt* per-instance
images + the official eval script + official log-parser grading, executed in
Modal Sandboxes (`regrade_sandbox.py`). Validated on the shakedown: 7/8,
matching in-loop grades slot-for-slot.

## Run manifest

- Model: `google/gemini-3-flash-preview` via OpenRouter (all roles: planner,
  implementer, summarizer), default sampling (temperature 1, top_p 1).
- Dataset: princeton-nlp/SWE-bench_Verified test split; subset seed 42
  (`subset.json`, frozen before first run; smoke tasks excluded from analysis).
- Configs: `config/presets/step_refresh/micro_modal_{baseline,treatment,legacy}.yaml`
  (n_solvers 4, max_steps 50, max_attempts 6, 480 s task wall-clock,
  deterministic note verifier, patch_summary on, claims off,
  executor_backend modal).
- Infra: orchestrator + all LLM calls local; tool execution in Modal Sandboxes
  (profile `sentinel`, app `delm-step-refresh`); no secrets in sandboxes.
- Spend: OpenRouter **$25.15** total (caps: $40) — smoke $1.59 + killed
  partial $0.38 + shakedown $0.66 + micro arms $7.62/$7.83/$7.44 + regrades
  $0 (no LLM). Modal ≈ **$4–8** (268+ sandboxes, 8.9 h aggregate runtime
  ≈ $3.3 sandbox compute + image builds; caps: $30).
- Analysis: `analyze.py` (DER operationalization + bootstrap in docstring),
  embeddings all-MiniLM-L6-v2 local; full outputs `results/analysis.json`.
- Instrumentation: per-call events.jsonl (tokens, cost, cache, call meta incl.
  board length + prefix_sha), deltas.jsonl, tool_calls.jsonl,
  sandbox_lifecycle.jsonl, per-task lessons JSONL.
