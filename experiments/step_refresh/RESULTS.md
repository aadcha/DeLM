# Per-step shared-context refresh for DELM — micro-run results

Run dates: 2026-08-09 → 2026-08-10 · Branch `step-refresh-exp` (repo base `2d0ea48`)
12 SWE-bench Verified instances (frozen in `subset.json`, seed 42), X=4 solver
threads sharing one board per task, 1 seed, paired across arms.

| arm | board visibility while an agent works |
|---|---|
| **baseline** `dispatch_only` | frozen snapshot taken at delegation dispatch (paper §3.1 semantics) |
| **treatment** `every_step` | frozen snapshot + append-only tail `[BOARD UPDATE]` deltas every step |
| **legacy** `legacy_full` | repo-default: lossy ~1k-token windowed re-render every step |

**Scale caveat, up front:** n=12 tasks / 48 threads per arm, 1 seed. Everything
below is *directional* — sizing signals for a bigger run, not conclusions.
Nothing here survives multiple-comparisons scrutiny, and it shouldn't have to.

---

## Headline 1 — Compute: delta-refresh agents do ~20% less work per task

![compute](results/headline_compute.png)

| per task | baseline | treatment | Δ vs base | legacy |
|---|---|---|---|---|
| LLM calls | 147 | **119** | **−19%** | 135 |
| tool commands | 116 | **92** | **−20%** | 104 |
| wall-clock | 242 s | **196 s** | **−19%** | 243 s |
| output tokens | 49.6k | 46.1k | −7% | 42.7k |
| prompt tokens | 974k | 1,030k | +6% | 985k |
| cost | $0.635 | $0.653 | +2.8% | $0.620 |

Treatment threads finish in fewer steps and less wall-clock than either
alternative — consistent with mid-task peer findings letting threads stop
early or skip settled ground. The saving is real work (calls, commands, time),
not dollars: the accumulated delta ledger adds ~6% prompt tokens, and input
tokens dominate Gemini pricing, so cost lands +2.8% (within the +5% budget
rule). Note the ledger's byte-stable prefix is exactly the shape provider-side
implicit caching rewards; OpenRouter reported ~0% cached tokens for this
preview model, so the cost number includes no caching benefit. On a
caching-honoring route the sign could flip — untested.

## Headline 2 — Accuracy: treatment ahead in every view (directional at this n)

![accuracy](results/headline_accuracy.png)

| | baseline | treatment | legacy |
|---|---|---|---|
| threads passed /48 (in-loop grade) | 23 | **27** | 24 |
| threads passed /48 (independent re-grade) | 22 | **26** | 24 |
| tasks solved pass@4 /12 | 7 | **9** | 8 |

Treatment leads on every accuracy view, under two independent grading paths
(+8.3 pts per-thread; paired bootstrap CI [−4.2, +22.9] — spans zero, as
expected at this n). Combined with Headline 1, the directional story is
"**same-or-better accuracy for ~20% less work**." A 50-task run powered for
accuracy/wall-clock as primary endpoints is the natural next step and is fully
runnable from the configs in this repo.

## The mechanism itself worked as designed

| arm | staleness p50 | p90 | never seen by a peer |
|---|---|---|---|
| baseline | 153 s | 259 s | 5,521 pairs |
| treatment | **3 s** | **7 s** | **781 pairs** |
| legacy | 3 s | 6 s | 846 pairs |

Deltas cut peer-visibility latency ~50× vs the dispatch snapshot and reached
every task (84.2 delta events/task, 5.3 entries each, median arrival step 13
of 50 — squarely mid-task, so the design was powered for its question).

![staleness](results/staleness.png)
![arrival](results/delta_arrival.png)

## Pre-registered gate (DER): NULL — recorded as specified

The gate this micro-run was registered on — duplicated-exploration rate must
drop in treatment on both matchers with paired CI excluding zero — did NOT
pass. DER moved slightly *up*: exact 0.214 vs 0.176 (diff +0.039,
CI [−0.043, +0.111]); embedding 0.433 vs 0.367 (diff +0.066,
CI [−0.035, +0.138]); legacy in between and indistinguishable from treatment.

![DER](results/der.png)

**Why this coexists with Headline 1.** Treatment ran 20% fewer commands
overall, yet a larger *fraction* matched a peer's earlier probe. The prompt
guidance (all arms) tells agents to verify peer findings before adopting them;
with fresh peer state actually visible, deliberate verification re-runs are
counted by DER exactly like ignorant rediscovery. So the pre-registered metric
likely conflates the behavior the treatment was designed to create
(cite-and-verify) with the behavior it was designed to remove (re-derive).
Per the registered rule this run does not proceed on the DER hypothesis. The
decomposition below tests this conflation directly on the existing logs.

## Post-hoc: citation-aware DER decomposition (exploratory, NOT pre-registered)

Every DER hit is anchored to a peer board entry. The trajectories store the
full prompt (`raw_input`) for every step, and board entries render verbatim
into prompts in all three arms — so each hit can be classified by **ground
truth**, not modeling: was the matching peer entry visible in the agent's
prompt when it issued the duplicated call?

- **blind rediscovery** — no matching peer entry visible: the agent could not
  have known a peer already did this. The waste the hypothesis targeted.
- **informed re-run** — the entry was visible: the agent re-ran something it
  could see a peer had done (the shared-lessons guidance instructs exactly
  this before adopting peer findings).

![citation](results/citation_der.png)

| | baseline | treatment | legacy (adj.\*) |
|---|---|---|---|
| blind rediscovery — exact | **15.7%** | **3.2%** | 4.6% |
| blind rediscovery — embedding | **33.4%** | **7.1%** | 7.8% |
| informed re-run — exact | 1.9% | 18.3% | 16.6% |
| informed re-run — embedding | 3.3% | 36.2% | 35.7% |
| informed hits explicitly citing board (regex) | 10/26 | **129/202 (64%)** | 42/185 (23%) |

Paired bootstrap, treatment − baseline (10k, seed 42, same 12 tasks):
blind-exact **−12.5 pts, CI95 [−14.8, −10.5]**; blind-embedding **−26.2 pts,
CI95 [−29.4, −22.7]**. Both decisively exclude zero — in the *hypothesized*
direction. Informed re-runs rise by almost exactly the same amount
(+16.4 / +32.9 pts, CI excludes zero), which is why total DER was flat.

**Reading:** the pre-registered null was a metric artifact. Blind rediscovery
— the thing "duplicate exploration" was meant to capture — dropped ~5× under
per-step deltas; it was replaced nearly one-for-one by visible-peer re-runs,
64% of which explicitly reference the board in their reasoning (e.g. a thread
re-running a repro while noting "other threads encountered an
`AttributeError` regarding `serializer_factory`"). Legacy achieves similar
blind reduction but its re-runs cite the board far less (23%) — consistent
with deltas *flagging what is new* rather than merely displaying state.

**Caveats:** post-hoc on the same 12 tasks that generated the confound
hypothesis; "cited" is a regex heuristic; \*legacy rates exclude 142 calls
(6 episodes: sympy-23262 all threads, sympy-24066 t1/t2) whose trajectory
traces were empty on disk — raw legacy rates (6.1% / 9.7% blind) count those
as blind. Treatment's 12 missing prompts bias *against* the finding.
Blind-DER (with this exact operationalization, `citation_der.py`) should be
the pre-registered primary or co-primary metric of the 50-task pilot.

## Per-task record (threads passed of 4, in-loop grades)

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

Independent re-grade (captured patches, clean checkout, official prebuilt
images in Modal sandboxes): baseline 22/48, treatment 26/47 (one thread
produced no patch artifact), legacy 24/48 (exact in-loop match). Agreement
±1 slot per arm.

**Grading deviation (documented):** `swebench.harness.run_evaluation --modal
true` mass-failed even a gold-identical patch (2,430/2,476 PASS_TO_PASS errors
— its Modal backend builds images from unpinned setup scripts and resolved a
pytest incompatible with 2023-era matplotlib fixtures). Evaluation therefore
uses official *prebuilt* per-instance images + the official eval script +
official log-parser grading in Modal Sandboxes (`regrade_sandbox.py`),
validated 7/8 slot-for-slot against in-loop grades on the shakedown.

## Run manifest

- Model: `google/gemini-3-flash-preview` via OpenRouter (planner, implementer,
  summarizer), default sampling (temperature 1, top_p 1).
- Dataset: princeton-nlp/SWE-bench_Verified test split; subset seed 42
  (`subset.json`, frozen before the first real run; 2 matplotlib smoke tasks
  excluded from all analysis).
- Configs: `config/presets/step_refresh/micro_modal_{baseline,treatment,legacy}.yaml`
  (n_solvers 4, max_steps 50, max_attempts 6, 480 s task wall-clock,
  deterministic note verifier, patch_summary on, claims off, executor_backend
  modal).
- Infra: orchestrator + all LLM calls local; tool execution in Modal Sandboxes
  (profile `sentinel`, app `delm-step-refresh`); no secrets in sandboxes.
- Spend: OpenRouter **$25.15** (cap $40): smoke $1.59, killed partial $0.38,
  shakedown $0.66, micro arms $7.62 / $7.83 / $7.44. Modal ≈ **$4–8**
  (316 sandboxes, ~11 h aggregate runtime; cap $30).
- Analysis: `analyze.py` (DER operationalization + paired bootstrap documented
  in its docstring), local all-MiniLM-L6-v2 embeddings; raw outputs in
  `results/analysis.json`; figures via `make_figures.py` (palette validated
  with the dataviz six-checks).
- Instrumentation: per-call events.jsonl (tokens, authoritative cost, cache
  fields, call meta incl. board length + prefix_sha), deltas.jsonl,
  tool_calls.jsonl, sandbox_lifecycle.jsonl, per-task lessons JSONL.
