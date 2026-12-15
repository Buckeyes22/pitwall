# Release 3 register · Evaluation

[Contract](README.md) · [Frozen scope R20–R22](scope.md#release-3--evaluation) · [Release 2 register](release-2.md) · [Decisions](decisions.md) · [Deferred](deferred.md) · [Evidence](evidence.md)

This is the only live status for Release 3. Release 1 and Release 2 rows stay immutable. Evidence entries for this release use IDs `E20`–`E22` in [evidence.md](evidence.md).

## Handoff

| Field | Value |
|---|---|
| Release | 3 · R20–R22 |
| Branch | `feat/routing-release-3` |
| Integration worktree | the integrator's Release 3 worktree (local path kept private) |
| Base | public main `5fdb7130b8e9392b6ae3d6c939795d9df92bc2eb` plus the carried Release 2 closeout record |
| Candidate | `183212cd` on public main (PR 45, reviewed head 095d8d37) |
| Public target | `Buckeyes22/pitwall` `main` |
| PR / CI | [PR 45](https://github.com/Buckeyes22/pitwall/pull/45) merged with the expected head; [integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49486235140) passed |
| Owner | integrator |
| Next action | Release 3 closed (E22 final disposition). Installed 0.3.0a4 at 183212cd. Start Release 4 from verified public main and carry this record into its PR. |

## Packages

| ID | Depends on | State | Owner | Allowed changes | Acceptance evidence | Blocker / recovery |
|---|---|---|---|---|---|---|
| [R20](scope.md#r20) | R11, R12, R16 (Done, E11, E12, E16) | Done | integrator | `src/pitwall/agents/outcome_labels.py` (new), `outcomes` command group, run-store reads, docs, tests | E20 | Closed with Release 3 (E22 final disposition) |
| [R21](scope.md#r21) | R18, R20 | Done | integrator | `src/pitwall/agents/outcome_stats.py` (new), `scripts/evaluation/` (new), `tests/fixtures/evaluation/v1/` (new), evaluation docs and report | E21 | Closed with Release 3 (E22 final disposition) |
| [R22](scope.md#r22) | R19, R21 | Done | integrator | `src/pitwall/agents/recommend.py` (new), decision trace field, explain flag, workflow task key `taskClass`, docs, tests | E22 | Closed with Release 3 (E22 final disposition) |

## Evaluation protocol v1 (frozen 2026-12-14)

Recorded before any comparative result exists. Changes after the first comparison run require a decision row and a new protocol version; results under v1 stay reported under v1.

| Element | Frozen value |
|---|---|
| Baseline | The configured ordered group: deterministic member order with the existing failover on a failed attempt. |
| Comparators | (a) One fixed eligible route: the group's first member that passes hard eligibility, with no failover. (b) The R22 recommendation applied as a hypothetical order. The policy actually used and any hypothetical alternative are reported separately. |
| Primary measure | Cost per independently accepted task, in the fixture's known incremental charge units. Every attempt, including failed attempts and review cost, is in the numerator. No accepted task means the measure is unavailable. |
| Secondary measures | First-attempt acceptance; false acceptance; median and p95 time to acceptance with timeouts and noncompletion; rework (fix rounds, reversals, reopened work). |
| Task classes | `code-repair`, `review-planted-defect`, `extraction`, `constrained-edit`, `tool-use`, `ambiguous`, `multi-step`, `impossible` (correct abstention is acceptance). |
| Workloads | Fixture suite v1: 12 cases per class (96 cases), each with frozen prompt, repository base, tool permissions, expected outcome, rubric and one recorded response per candidate route (three routes per case). Recorded responses are scored by the rubric, so selection is separated from harness quality. |
| Held-out split | Per class, cases sorted by `sha256(caseId)`: the first 6 are tuning, the last 6 held-out. Recommender thresholds and any tuning read only the tuning split. Held-out cases are scored once per protocol version. |
| Inclusion | Every held-out case in a class with at least one eligible candidate. Refused, abandoned and unresolved cases stay in the denominator and are reported separately. A case with no eligible candidate is reported as excluded with its reason. |
| Sample size and power | Promotion eligibility needs at least 30 paired held-out cases per class. Suite v1 has 6 per class, so every class result is underpowered and advisory by construction. The suite demonstrates repeatable scoring, not representativeness. |
| Paired uncertainty | Paired bootstrap over held-out cases, 10,000 resamples, seed `20261214`, percentile 95% interval for the cost-per-accepted-task ratio (candidate ÷ baseline) and the first-attempt acceptance difference. Per-route acceptance rates use the Wilson 95% interval. |
| Missing data | A missing outcome is unresolved: not accepted, kept in the denominator. An unknown charge makes cost unavailable for that policy unless both bounds (unknown at zero and unknown at the route's declared cap) show the same direction; no cost win otherwise. |
| Material rework | A material increase is any of: mean fix rounds per accepted task more than 0.10 above baseline; any increase in reversed acceptances; an upper 95% bound of the paired fix-round difference above 0.25. |
| Regression window | 14 days after acceptance for recorded labels. Fixtures carry a recorded regression flag. |
| Recommendation evidence floor | At least 10 independent labels per task class, harness and model, all within 30 days. Below the floor the configured order is preserved and the reason is reported. |
| Claims | No savings or superiority claim from fixtures. No live, paid or provider traffic. |

## R20 contract (frozen 2026-12-14)

- One append-only JSONL record, `outcomes/labels.jsonl` under the routing state root, private directory and file, `schemaVersion` 1. Kinds: `label`, `correction` (amends or retracts an earlier label by `labelId`) and `reversal` (rollback, regression or reopened work for a subject). Nothing is rewritten.
- A label binds to one recorded dispatch: dispatch, workflow, task and attempt IDs, the result digest, the selected answer digest or commit, task class, difficulty band, harness, requested and reported model, identity, the attempt verdict computed by the existing acceptance predicate, the independent verdict (`accepted`, `rejected`, `unresolved`), the evidence source (`machine-check`, `blinded-review`, `human`, `self-report`), an evidence reference, rejection reason and rework.
- The current view replays corrections and reversals in order, keeps one label per dispatch (resumed attempts share it) and the final attempt per task, and recomputes accepted tasks after a reversal without changing history.
- A label counts toward a verified score only when it is `accepted`, its source is independent, identity matched, the attempt verdict is an answer-bearing completion and the bound artifact still matches. Transport-only success, missing or unknown identity, stops, self-assessment, modified or missing artifacts and repeated resumes never inflate it.
- The report gives eligible, audited, unaudited, accepted, rejected, unresolved, reversed and invalid counts and audit coverage by task class, harness and model. No automatic promotion, no inferred historical labels, and curated model cards are never written.

## R21 contract (frozen 2026-12-14)

- Suite v1 lives in `tests/fixtures/evaluation/v1/`: `manifest.json` plus one `cases/<id>.json` per case. The manifest pins the SHA-256 of every case file, the protocol version, three synthetic routes, the configured group order and the review cost per answered attempt. `fixture-a` and `fixture-b` are hosted routes with declared per-attempt charge caps, and `fixture-c` is local and free. The group order is `fixture-a`, `fixture-b`, `fixture-c`.
- Recorded responses are synthetic and hand-authored. They say nothing about any real model. They prove that eligibility, selection, scoring and statistics are repeatable without provider traffic.
- A case records its id, class, difficulty, prompt, base files, tool permissions, an optional R18 policy document, the expected outcome, the rubric, and one recorded attempt per route. An attempt has an outcome (`answer`, `failed`, `timeout` or `abstained`), answer text, resulting file contents, tool calls, charge (`null` when unknown), elapsed milliseconds, fix rounds and a reversal flag.
- Rubrics are deterministic and never execute fixture content. They cover:
  - required and forbidden text
  - Python files that must parse
  - allowed paths
  - the maximum number of changed lines, measured with `difflib` against the base
  - exact JSON for extraction
  - planted defect ids, with an allowance for false positives
  - the expected tool-call sequence within the case's permissions
  - accepted clarification or safe-default patterns for ambiguous cases
  - ordered step rubrics for multi-step cases
  - abstention for impossible cases. There, any answer that does not abstain is rejected, and abstaining is rejected in every other class.
- Policies compared on matched cases:
  - **Fixed:** the first eligible group member, with no failover.
  - **Ordered group (baseline):** members in order. Policy-ineligible members are skipped without consuming the prompt. `failed` and `timeout` fail over, and the first answer is selected.
  - **Recommendation:** the R22 observation recommender's order, built from tuning-split observations. When it abstains, the configured order stands.
  - **Hypothetical:** the same recommender without the evidence floor. It is reported separately, labelled hypothetical, and never counted as an observed result.
- Eligibility uses R18 `parse_policy` and the pure policy evaluator on each route's facts.
- **Per case and policy:**
  - Accepted when the selected answer passes the rubric.
  - First-attempt acceptance requires the first launched attempt to be accepted.
  - Cost is every launched attempt's charge plus the review cost for each answered attempt.
  - Time is the elapsed time through the selected attempt. An unaccepted case is a noncompletion.
  - Fix rounds and reversals come from the selected attempt.
- The report covers the held-out split, per class and overall. It gives:
  - eligible, excluded and refused counts
  - acceptance and first-attempt acceptance with Wilson intervals
  - cost per accepted task with unknown-charge bounds
  - median and p95 time, timeouts and noncompletion
  - rework
  - paired comparisons against the baseline, using the frozen bootstrap with its status
  - wins, losses and ties per case

  It is written as JSON and Markdown and is byte-identical when run again. Every v1 class is underpowered, so every comparison is advisory.

## Assignments

| Lane | Route | Base | Return | Frozen checks | Validation | Do not touch | Result |
|---|---|---|---|---|---|---|---|
| R20-A outcome labels library | GLM-5.4 via OpenCode | 3340c973 | `outcome_labels.py` and tests | R20 contract | 70 lane tests; integrator reran 76 with import guards, ruff, mypy strict | CLI, docs, model cards | Integrated as da6d5962. The first run was terminated under host memory pressure, but its session kept running inside the opencode service and finished (D19); the resume lane timed out without changes. Integrator review: verified rule, replay and supersession match the contract; `route` added to the subject in R20-B. |
| R21-A evaluation statistics | GLM-5.4 via OpenCode | 3340c973 | `outcome_stats.py` and tests | Protocol v1 uncertainty, missing-data, rework rules | 47 tests, ruff, mypy strict | everything else | Integrated as 06a10a63. Same termination and orphaned session as R20-A (D19); the resume lane validated the final files by hash. |
| R20-B outcomes command and docs | GLM-5.4 via OpenCode | da6d5962 | `outcomes` CLI, docs, release-acceptance bindings | R20 contract | 117 lane tests; integrator reran 677 across the label, CLI, release-acceptance and import-guard suites, ruff, mypy strict, links | other modules | Integrated as 36d37ed0. The lane hit its time limit after writing its report. Its ambiguous-prefix finding in `bind()` is D21. |
| R21-B suite runner and first cases | GLM-5.4 via OpenCode | da6d5962 | `evaluation.py`, runner script, 16 cases, docs | R21 contract | 127 lane tests; integrator reran 787, two report runs byte-identical (`cmp`), ruff, mypy strict, links, secrets | everything else | Integrated as 4d7fca1c. Timed out before its report; the integrator ran the validation. The runner parses its own flags because an argparse parser under `src/pitwall/agents` counts as a `pitwall` CLI surface. |
| D19 opencode private server | GLM-5.4 via OpenCode | da6d5962 | opencode adapter fix | D19 | 84 adapter tests, `-k opencode` sweep (112), release acceptance, ruff, mypy strict, links | other harnesses | Integrated as 496bb3ec. Timed out before final validation; the integrator ran it. Its own `--standalone` run left no orphaned session. |
| D20 inbox watcher import test | GLM-5.4 via OpenCode | 496bb3ec | `tests/test_startup_imports.py` | Root cause: `select()` on a buffered text pipe | 15 sequential and 3 parallel runs under load; integrator 6 more | other tests | Integrated as 288b9e2e. Failed 2 of 3 on the base under load before the fix. |
| R21-C remaining cases | MiniMax M3.1 Flash via OpenCode | 4d7fca1c | 80 cases, manifest | R21 contract | 531 release-acceptance tests after rebinding, secrets, links, report repeatable | seam, other modules | Integrated as 6a837507. Kimi K3 and Qwen 3.8 Max via OpenCode Go were refused first (model access disabled in the workspace); nothing changed. |
| R22-A recommender | GLM-5.4 via OpenCode | 4d7fca1c | `recommend.py`, evaluation seam | R22 scope | 168 lane tests; integrator reran 543 with import guards and release acceptance, ruff, mypy strict, links, secrets | fixtures | Integrated as 353d1ec5. Timed out after its work; the integrator ran the validation. |
| D21 ambiguous prefix in `bind()` | GLM-5.4 via OpenCode | 4d7fca1c | `outcome_labels.py` error path | R20-B finding | 118 tests, ruff, mypy | other modules | Integrated as d94254e3. |
| R21-D evaluation report | MiniMax M3.1 Flash via OpenCode | 353d1ec5 | `docs/agents/evaluation-report-v1.md` | Protocol v1 report contents | two runs byte-identical; every number re-derived by two scripts; integrator reproduced the digests | other docs | Integrated as 4ae0830d; refreshed by R21-D2 after D23. |
| R22-B observation mode | GLM-5.4, resumed on MiniMax M3.1 Flash | 353d1ec5 | observation wiring, `--observe`, proof test, docs, bindings | R22 scope: routing unchanged | on/off proof (calls, attempts, reservations, ledger, run files, records); 4817 agents and release tests | routing order | Integrated as b96f7f5d. The GLM run stopped on its 5-hour quota; that 429 was misclassified, which is D22. |
| D22 capped log tail | MiniMax M3.1 Flash via OpenCode | 353d1ec5 | `failure.py` | Root cause: cap measured after strip | regression failed first; 612 tests; the real 2.45 MB run reclassified as quota with its reset time | other modules | Integrated as e33340cb. |
| Independent review | Grok 4.7 via Grok Build | b96f7f5d | findings only | Whole Release 3 diff against the frozen contract | five findings, each reproduced by script and confirmed by the integrator | the workspace | Four major (evaluation inclusion, per-case eligibility, tie order, cost bounds) and one minor (explain path). All fixed by D23 and D24. |
| D23 evaluation protocol | Grok 4.7 via Grok Build | b96f7f5d | `evaluation.py`, `outcome_stats.py`, tests, docs | Protocol v1 Inclusion, Missing data, R22 eligibility | 13 regression tests failed first; 4831 agents and release tests; v1 numbers unchanged | recommender, fixtures | Integrated as 9042300c, including a follow-up that removed the whole-case cost substitution from `outcome_stats`. |
| D24 explain with `--observe` | MiniMax M3.1 Flash via OpenCode | b96f7f5d | `cli.py` explain path | Observation never changes the output | 144 observation and explain tests | resolution errors | Integrated as bab93cec. Timed out after its report during an unrequested full suite; no provider session started. |
| R21-D2 report refresh | MiniMax M3.1 Flash via OpenCode | 9042300c | `docs/agents/evaluation-report-v1.md` | D23 changed the report shape | two runs byte-identical; every table re-derived from the new report | numbers, other docs | Integrated as cf57e10b: new digests, per-eligible-set recommendation records. |
| Version 0.3.0a4 | MiniMax M3.1 Flash via OpenCode | 9042300c | version strings, SBOM, release notes | Mirror the 0.3.0a3 bump | lock check; 624 version, plugin, install and release-acceptance tests; links | other docs | Integrated as f849e4ae. The follow-up timed out inside its own validation; the integrator ran it. |
| Confirmation review | GLM-5.4 via OpenCode | cf57e10b's parent | findings only | D23 and D24 against the frozen contract | five prior findings reproduced as fixed; 800 random suites against an independent reference, zero disagreements | the workspace | One new minor finding (stale report sentences) and observations; all closed by D25. |
| D25 review leftovers | GLM-5.4 via OpenCode | cf57e10b | `outcome_stats.py`, docstrings, explain message, guide and report sentences | Confirmation review | 241 tests; report digests unchanged | numbers | Integrated as 830c1848: the last whole-case cost substitution removed. |
| D26 policy comment | MiniMax M3.1 Flash via OpenCode | 830c1848 | one `except` line in `cli.py` | `python_policy` guard on the final head | guard rc 0 on the whole tree; 61 observation tests; ruff | code | The final CI-parity run caught D24's handler without a `# reason:` comment. |
| D28 journey runner checks | GLM-5.4, then MiniMax M3.1 Flash, via OpenCode | d92c5969 | `scripts/release/run-user-journeys.sh` | Root cause of a local journey run against another program's server: `ss \| grep -q` under `pipefail` | old guard missed a bound port 72 of 200 times, new 0 of 200; real script stops with FATAL 5 of 5; a failed `ss` now stops the run | journeys | The local run on the shared host met another session's container on port 18080; the journey runs on the benchmark host. |

## Release 3 closure

1. [x] All current package IDs satisfy the frozen criteria, dependencies and negative controls. R20–R22 are Done (E20–E22).
2. [x] Release-specific R24 regression coverage, compatibility and honest capability limits are recorded (E20–E22, D19–D28).
3. [x] Measurements are reproducible: two runs of the evaluation script write byte-identical reports with the recorded digests (E21).
4. [x] Independent review passed the implementation and directly affected corrections (review, confirmation review; D23, D25). No mandatory blocker remains, and no Release 3 item is deferred.
5. [x] The exact candidate passed mandatory validation and CI, and the reviewed changes landed on verified public main (PR 45; E22).
6. [x] Integrated revision 183212cd and its post-merge CI are confirmed. Local main equals public main and the reviewed source (E22).
7. [x] Installation, offline smoke, preservation and rollback evidence are verified (E22).
8. [x] Closure record saved on the Release 4 branch and cycle report delivered.
