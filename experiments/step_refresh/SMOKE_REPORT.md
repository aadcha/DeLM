# Step-refresh experiment SMOKE report (protocol step 1)

Date: 2026-08-09. Branch `step-refresh-exp`. 2 smoke tasks (matplotlib, excluded from analysis), both arms, 1 seed.

## Verdict: smoke PASSED (16/16 checks), awaiting approval for Modal shakedown

## Mechanism verification
| Check | Result |
|---|---|
| Deltas appear in treatment prompts | **97 prompts** contain `[BOARD UPDATE]`; 90 delta events delivered 412 peer entries |
| Deltas arrive mid-task | arrival steps min 2 / median 8 / max 15, well inside 50-step delegations |
| Baseline has zero deltas | 0 delta events, 0 BOARD UPDATE prompts |
| Prefix byte-identity | `prefix_sha` constant across steps in all 16 delegations (8/arm); unit tests pass |
| Refresh-mode wiring | all baseline calls tagged `dispatch_only`, all treatment `every_step` |
| Logs complete | events.jsonl (160/140), tool_calls.jsonl (119/102), lessons (2 tasks/arm), deltas.jsonl |

## Cost
| | baseline | treatment |
|---|---|---|
| $/task (smoke) | $0.307 | $0.299 |
| LLM calls/task | 80 | 70 |
| cache-hit rate | 0.0% | 0.0% |

Cache-hit is 0% in BOTH arms: OpenRouter is not reporting `cached_tokens` for
gemini-3-flash-preview on these calls (implicit caching either not firing or
not surfaced). Arms are at parity, and prefix discipline is verified byte-level
via prefix_sha, so the KV-cache-preservation property holds regardless.

Both smoke tasks solved in both arms (accuracy not interpreted, n=2).

## Projections vs caps
- **OpenRouter micro run: ~$10.9** (12 tasks x 2 arms x 1.5 medium/hard buffer
  at $0.30/task); cap $40 ✓
- **Modal micro run: ~$10-15**: 96 sandboxes (12x2x4 threads, 2 CPU/4 GB,
  ~8-10 min each) approx $6; instance-image pulls on Modal approx $1-2; official-harness
  grading (8 per-thread-slot runs, `--modal true`, flag verified in swebench
  4.1.0) approx $3-6; cap $30 ✓
- Modal shakedown (2 tasks, both arms + eval): approx $1-2.

## Environment deviations (documented, none blocking)
1. Repo code ≠ spec's assumed baseline: DeLM re-renders a windowed board every
   step by default. Baseline arm is a constructed `dispatch_only` freeze
   (matches the paper's §3.1 description); repo default preserved as
   `legacy_full`. See ARCHITECTURE.md.
2. No `google/gemini-3-flash` on OpenRouter → using the repo preset's
   `google/gemini-3-flash-preview`.
3. Modal profile `mercor-rl` (active) has a dead token → all Modal work runs
   with `MODAL_PROFILE=sentinel` (bills the `sentinel` workspace).
4. No Docker on this machine → installed colima + docker CLI (smoke only;
   x86 emulation ⇒ smoke configs use relaxed wall-clocks; Modal configs keep
   the paper's 480 s cap).
5. First treatment smoke launch was killed externally ~3 min in; orphans
   cleaned, partial logs archived (`smoke_local_treatment_partial_1`), relaunch
   completed normally.

## Next (on approval)
1. MODAL SHAKEDOWN: same 2 smoke tasks, `executor_backend: modal`, official
   harness eval with `--modal true`; verify behavior parity → STOP.
2. MICRO RUN: 12 subset tasks x both arms, paired, caps $40/$30, abort on
   projection breach.
