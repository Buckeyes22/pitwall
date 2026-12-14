# Release 2 register · Efficiency and policy

[Contract](README.md) · [Frozen scope R16–R19](scope.md#release-2--efficiency) · [Release 1 ledger](progress.md) · [Decisions](decisions.md) · [Deferred](deferred.md) · [Evidence](evidence.md)

This is the only live status for Release 2. Release 1 rows and closure boxes in [progress.md](progress.md) stay immutable. Evidence entries for this release use IDs `E16`–`E19` and `E2x` in [evidence.md](evidence.md).

## Handoff

| Field | Value |
|---|---|
| Release | 2 · R16–R19 |
| Branch | `feat/routing-release-2` |
| Integration worktree | the integrator's Release 2 worktree (local path kept private) |
| Base | public main `16931f0fcc7358e3dc7416b4bf09b32f1c7a871c` plus the carried Release 1 closeout records |
| Candidate | `5fdb7130` on public main (PR 43 → d0851290, PR 44 → 5fdb7130) |
| Public target | `Buckeyes22/pitwall` `main` |
| PR / CI | [PR 43](https://github.com/Buckeyes22/pitwall/pull/43) and [PR 44](https://github.com/Buckeyes22/pitwall/pull/44) merged with expected heads; [integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49395624258) passed |
| Owner | integrator |
| Next action | Release 2 closed (E19 final disposition). Installed 0.3.0a3 at 5fdb7130. Start Release 3 from verified public main and carry this record into its PR. |

## Packages

| ID | Depends on | State | Owner | Allowed changes | Acceptance evidence | Blocker / recovery |
|---|---|---|---|---|---|---|
| [R16](scope.md#r16) | R09, R11 (Done, E09, E11) | Done | integrator | `src/pitwall/agents/timing.py` (new), dispatch, scheduler, queue runner and group timing hooks, `runs timing` CLI, benchmark script and tests | E16 | Closed with Release 2 (E19 final disposition) |
| [R17](scope.md#r17) | R09, R16 | Done | integrator | output tail and hashing paths, `session_usage` streaming, retention classes in existing cleanup helpers | E17 | Closed with Release 2 (E19 final disposition) |
| [R18](scope.md#r18) | R04, R10, R16 | Done | integrator | optional task policy, reservations, enforcement at every launch path | E18 | Closed with Release 2 (E19 final disposition) |
| [R19](scope.md#r19) | R02, R10, R18 | Done | integrator | offline preview in profile resolution, decision trace in run inspection and board | E19 | Closed with Release 2 (E19 final disposition) |

## R16 measurement contract (frozen 2026-12-13)

**Record.** Every terminal dispatch writes one sidecar `timing.json` in its run directory with `schemaVersion: 1`. No field is added to `result.json` or `run.json`, so strict v1 result readers are unchanged (D05). Existing `wallMs` (supervised process) and ledger `wall_s` (whole seconds) keep their meanings.

| Field | Meaning |
|---|---|
| `dispatchId`, `workflowId`, `taskId`, `group`, `attempt`, `queueTaskId`, `parentDispatchId` | Correlation identifiers. Unknown is `null`. |
| `wallStartedAt`, `wallFinishedAt` | UTC ISO-8601 with milliseconds. Used only to correlate across processes. |
| `phasesMs.queueWait` | Queue enqueue (or ready) to dispatch entry. Cross-process, wall clock. |
| `phasesMs.cliStartup` | Interpreter process start to dispatch entry. Linux reads process start from `/proc`; elsewhere `null`. |
| `phasesMs.resolution` | Request parsing, rest, binary and route checks, prompt loading. |
| `phasesMs.workspace` | Workspace preparation. |
| `phasesMs.harnessRuntime` | Supervised child process, equal to the existing `wallMs`. |
| `phasesMs.channelWait` | Time paused on asks, summed across pauses. |
| `phasesMs.postprocess` | Output rendering, soft denial and response checks. |
| `phasesMs.verification` | Verifier or gate time attributable to this dispatch, else `null`. |
| `phasesMs.persistence` | Terminal result, receipt and ledger writes. |
| `endToEndMs` | Dispatch entry (or earlier cross-process request time when supplied) to terminal persistence. |
| `resources` | `cpuUserMs`, `cpuSystemMs`, `childCpuUserMs`, `childCpuSystemMs`, `peakRssKiB`, `childPeakRssKiB`, `runDirBytes`, `artifactBytes` (per retained file). |
| `unmeasured` | Phase names that were not measured. |

Durations inside one process use `time.monotonic_ns()`. A phase not measured is `null`, never `0`. Phases may not sum to `endToEndMs`; the remainder is reported as `otherMs`.

**Aggregation.** `pitwall agents runs timing` reports one dispatch, a workflow, a route group or a queue task. Aggregates report `elapsedMs` as the union of attempt wall intervals, `workerMs` as the sum of attempt `endToEndMs`, and counts of succeeded, failed, retried and unfinished attempts. An unfinished or timing-less attempt is listed and never counted as zero.

**Benchmark protocol.** Paths: direct shim, route group, managed channel, workflow task, queue task, each with a synthetic local fixture harness. Conditions: warm (second and later invocation) and cold (fresh bytecode cache). Builds: baseline wheel from `16931f0f` and candidate wheel from the exact candidate SHA, installed in separate isolated environments with isolated homes. At least 30 alternating baseline/candidate pairs per path and condition. Report sample count, median, p95, timeouts, noncompletion and outliers; nothing is silently dropped. Record host, kernel, CPU, memory, load average before and after, Python and uv versions and both revisions. External caller latency is measured around each process and compared with `endToEndMs` and `cliStartup`. A run with one-minute load average above 25% of logical CPUs is diagnostic only. Regression gate: block an unexplained repeatable increase above 10% in median or 15% in p95.

## R18 policy contract (frozen 2026-12-13)

**Declaration.** A policy is optional. Without one, behaviour is unchanged. A policy document has `schemaVersion: 1` and any of these keys: `providers` (allowed harness IDs), `routes` (allowed route or account labels), `locality` (`local-only` or `any`), `maxAttempts`, `maxElapsedMs`, `maxConcurrency`, `tokens` and `spendUsd`. `tokens` and `spendUsd` take `{"limit": n, "mode": "hard" | "advisory"}`. It attaches to a whole task: a workflow task spec, a queue task spec, or a direct dispatch through `--routing-policy <file>`. Unknown keys and malformed values are refused before any launch.

**Scope and state.** The first launch under a policy creates one policy scope keyed by the owning task (workflow and task ID, queue task ID or dispatch ID). Its state file lives under the agents state root, is updated only under an exclusive file lock, and records the policy digest, every reservation (attempt, route, start, state `reserved`, `settled`, `released` or `uncertain`) and consumed allowances. Children inherit the scope through `PITWALL_AGENTS_POLICY_SCOPE`. Resume and repeated resume reuse the same scope; a policy digest change for an existing scope is refused.

**Single enforcement point.** Every child launch passes through the dispatch gate after route resolution and before workspace preparation and launch: direct shims, route group members and failover, workflow retries, queue fix rounds and reviews, auto-answer continuations and resumes. The gate refuses with exit 78 and a redacted reason when a rule fails. It reserves atomically before launch and settles at terminal persistence.

| Rule | Enforcement |
|---|---|
| Provider, route, locality | Checked on the resolved route. An explicit selection gets no exception. Locality comes from the route's declared local endpoint; unknown locality is not local. A `local-only` task never reaches a hosted route, including fallback. |
| Attempts, concurrency | Counted from reservations in the scope, including `uncertain` ones. The last allowance can be reserved once. |
| Elapsed | Measured from the scope's first reservation. The child timeout is capped at the remaining time. |
| Tokens, spend `hard` | Refused before launch unless the route guarantees a per-attempt ceiling. No current harness does, so a hard token or spend cap is refused with `policy.unsupported_hard_cap`. |
| Tokens, spend `advisory` | Known consumption is summed after each attempt and the next launch is refused once it reaches the limit. Unknown consumption stays `unknown`, never zero, and blocks further launches under that limit. Estimates are labelled advisory. |
| Interruption | A reservation whose process died without settlement becomes `uncertain` and stays counted until an operator settles it. |

**Launch paths outside the dispatch gate.** Three paths reach a model or spend without passing through dispatch, so each gets its own check against the same scope: workflow and queue auto-answers (`channel_policy.request_choice`) are refused under a `local-only` policy unless the answer endpoint is local, and count against tokens and spend as unknown; route self-heal (broker `POST /v1/serve`) is refused under any policy with a `spendUsd` limit, because its spend is per hour rather than per task; a resumed run takes its route identity from the scope's reservation record, since `resume.json` does not keep the route name. Managed dispatch accepts no policy declaration in this release and is documented as such; a managed child still enforces a scope it inherits.

**Declaration surfaces.** `--routing-policy <file>` on shim and route dispatch (including route groups, where the group is the task), and a `policy` object in workflow and queue task specs. Scope keys: workflow `workflow/<workflowId>/<taskId>`, queue `queue/<queueId>/<taskId>`, route group `group/<groupId>`, otherwise `dispatch/<dispatchId>`.

**Privacy and boundaries.** Reasons and state never include prompts, credentials, private URLs or account identifiers. Agent Routing keeps no private account accounting and calls the broker only over existing HTTP contracts. No payment provider, inferred spending authority or purchase.

## Assignments

| Unit | Worker | Base | Checkpoint | Failing case / positive control | Tests | Exclusions | Result |
|---|---|---|---|---|---|---|---|
| R16-U1 timing record | GLM-5.4 via OpenCode | 036c920d | report + diff | none before; fake-clock phases, null not zero, interval union | 24 unit tests, import weight | dispatch wiring | Integrated 00198637. Integrator verified 24 passed, mypy clean, no suppressions. |
| R16-U4 paired benchmark | Gemini via Antigravity | 036c920d | report + diff | alternating pairs, timeouts kept, gate verdict | stats unit tests + 2-pair smoke | src/ | Integrated. 16 tests; direct, group and workflow paths ran offline. |
| R16-U2 dispatch wiring | GLM-5.4 via OpenCode, continued on Grok 4.7 | 66384e56 | report + diff | every terminal path writes a record; timing failure changes nothing | dispatch timing tests, agents suite | scheduler, queue | Integrated. GLM timed out (exit 124) with an oversized diff; Grok cut it to +308/−16 and fixed two wrong tests, then was stopped by host memory pressure and later timed out; integrator ran validation (74 focused tests, ruff, mypy) and merged. |
| R17-A streaming ledger | Gemini via Antigravity | 66384e56 | report + diff | audit baseline 1.19 MB → 30.02 MB peak; equivalence with old algorithm | memory bound and equivalence tests | dispatch, retention | Integrated. Integrator rerun: incremental peak 1,188,594 / 30,015,508 / 300,909,058 B before and 136,768 / 136,786 / 136,796 B after at 1k / 25k / 250k rows; ratio 1.0001; identical totals hash. 463 related tests passed. |
| R16-U5 queue and managed paths | Gemini via Antigravity | 8cc07a55 | report + diff | both builds offline or explicit not-applicable | 26 bench tests + smoke | src/ | Integrated. All five paths run offline. |
| R18-A policy library | Gemini via Antigravity | d2b9635e | report + diff | 8-process race on the last allowance; unknown cost never zero | 51 tests | wiring | Integrated after integrator review of reserve/settle/locality. |
| R16-U3 correlation and CLI | GLM-5.4 via OpenCode | 9706639b | report + diff | acceptance time across failed and retried attempts | correlation and CLI tests, release acceptance | dispatch | Integrated after one memory-pressure restart. 46 focused tests; 803 related agents tests. |
| R2-RA benchmark surface binding | Gemini via Antigravity | b2152f7f | report + diff | release_acceptance green | release_acceptance suite | src/ | Integrated. Fixed the unbound `bench_routing_latency.py` surface left by R16-U4; 531 passed. |
| R17-C retention classes | Gemini via Antigravity | f1633ac1 | report + diff | dry run mutates nothing; recovery runs untouched; retention.json before deletion | 7 retention tests, cleanup suites | dispatch | Integrated. 538 release-acceptance and retention tests passed after merge. |
| R17-B bounded output reads | GLM-5.4 via OpenCode | 17f4799a | report + diff | 128 B / 8 MiB / 64 MiB bounded; Unicode; ENOSPC | output tests | retention | Integrated. GLM stalled with no output; rerouted to Gemini with a 2400 s timeout. Reads after child exit fell from 402,653,911 B to 134,349,357 B at 64 MiB with identical hashes. Integrator resolved the dispatch.py conflict with R18-B1. |
| R18-B1 policy dispatch gate | Gemini via Antigravity | 17f4799a | report + diff | refusal before launch; one launch under simultaneous claims; resume never resets | policy dispatch tests | groups, self-heal | Integrated after one correction: review found a resumed run counted against its own attempt and kept a dead holder pid; fixed with `PolicyScope.resume`. |
| R18-B2 groups and self-heal | Gemini via Antigravity | b87dfc4b | report + diff | local-only group never falls back to hosted; self-heal refused under spend limits | 9 group tests, 494 related | dispatch, policy | Integrated. Also fixed the pre-existing pty hermeticity defect in test_routes_setup. |
| R18-C spec policy and auto-answers | Gemini via Antigravity | f70f38e6 | report + diff | workflow and queue policy keys; auto-answer refused before any model call | 12 spec tests, 830 related | dispatch, policy | Integrated after one correction narrowing the retry exclusion to policy refusals. |
| R17-D bounded copies (D08) | Gemini via Antigravity | r2/r17-b | report + diff | 64 MiB peak at most 3x output | memory tests, 970 harness/adapter tests | policy, timing | Integrated. Peak 402,661,319 B to 134,482,074 B (2.004x) at 64 MiB; integrator differential fuzz of the span scanner against json.loads: 1,920 cases, 0 mismatches. |
| R2-DOCS CLI reference | Gemini via Antigravity | integration | report + diff | docs/parser gate green | docs gate, link check | src/ | Integrated. |
| R19-A routing explanation | Gemini via Antigravity | f70f38e6 | report + diff | zero side effects; frozen-snapshot parity; redaction | 12 explain tests, 408 related | dispatch | Integrated. Integrator smoke: `profiles resolve glm --explain --json` on an empty state root wrote no files and contained no URL or email. |
| R19-B decision trace | Gemini via Antigravity | b9f0add4 | report + diff | sidecar per dispatch; parity; redaction; board and runs show | 7 trace tests, 765 related | route_explain, policy | Integrated. Integrator check: trace adds about 4 ms per dispatch; group IDs are validated as UUIDs before any path use. |
| VERSION 0.3.0a3 | Gemini via Antigravity | d387559b | report + diff | lock and SBOM via uv 0.13.15; history untouched | release tests | src/ | Integrated. |
| Review slice B (R17) | Grok Build | integration | findings file | independent | reproduced findings | all | Done: 4 findings, all confirmed; admitted as D09. |
| R17-E review fixes (D09) | Gemini via Antigravity | integration | report + diff | 4 reproducers fixed; E17 rerun | 40 focused, 643 related | scripts/release | Integrated after a host memory kill and one continuation. Integrator rechecked the hang and placeholder reproducers and a 960-case differential fuzz: 0 mismatches. |
| U6 benchmark resolution (D10) | Grok Build | integration | report + diff | 1 ms external resolution | 32 bench tests | src/ | Integrated after a host memory kill and a restart. Child exit is observed through a pidfd. |
| Review slice A (R16, R18, R19) | GLM-5.4 via OpenCode | integration | findings file | independent | reproduced findings | all | Done after a host memory kill and a restart: 10 confirmed findings, admitted as D11. |
| A1 policy corrections (D11) | Gemini via Antigravity | 012d2af2 | report + diff | findings 1, 2, 4, 8, 9, 10 | 104 focused, 628 related; 8 new tests fail on base | timing, cli | Integrated |
| Review slice C (R16, R18, R19 groups, queue, explain, bench) | GLM-5.4 via OpenCode | e02eaa56 | findings file | independent | reproduced findings | all | Done: 9 confirmed findings, admitted as D13. |
| C1 self-heal, queue group and scope corrections (D13) | Gemini via Antigravity | 0d01a72f | report + diff | findings 1, 2, 5, 9 | 109 focused, 574 related; 15 new cases fail on base | explain, scheduler, bench | Integrated. One-line merge conflict with A2's clock plumbing resolved; 185 combined tests passed. |
| C2 explanation, acceptance and gate corrections (D13) | Grok Build | 9d5bd27d | report + diff | findings 3, 4, 6, 7, 8 | 73 focused, 426 related; 12 new tests fail on base | resolver, queue | Integrated |
| U7 load-independent exit-wait tests | GLM-5.4 via OpenCode | 2c57499d | report + diff | exit-wait resolution tests exclude child start latency | 5 serial runs and one run under 16 busy loops | src/ | Integrated at 730f69bc after the shim hit its 1800 s limit with a complete diff; integrator reran 40 passed three times and 4 passed twice under 16 extra busy loops at load 33. Root cause: the 140 ms and 90 ms bounds included exec and scheduling of the child. |
| D12 cold-start imports (D12) | Gemini via Antigravity | 15d1c4a8 | report + diff | no command-only or policy modules on the shim path; benchmark gate passes | import-set guard test | explain, scheduler, bench | Integrated at 1fbe2951. Gemini hit its quota partway; Grok finished from the partial diff. Median cold cumulative import of the CLI for a shim 641 ms to 95 ms. Guard narrowed to command-only modules: policy stays (every dispatch writes the R19 trace) and httpx arrives through the unchanged baseline rests import. |
| A2 timing and trace corrections (D11) | Grok Build | 012d2af2 | report + diff | findings 3, 5, 6, 7 | 75 focused, 765 and 538 related; 7 new tests fail on base | policy | Integrated after a timeout at the 2400 s limit and one continuation that removed a type-ignore and wrote the report. Merge kept both lanes' decision-trace tests: 137 passed. |
| S1 secrets baseline | Grok Build | 1fbe2951 | report + diff | 46 new fixture findings | check_secrets passes | src/, tests/ | Integrated at a5052254; integrator audited all 46 lines as placeholders. |
| Correction review | GLM-5.4 via OpenCode | 1fbe2951 | findings-corr | review of 012d2af2..1fbe2951 | 1,139 tests in the reviewer's run | read-only | Done: four confirmed findings (one major) admitted as D14; no further review round. |
| E1 policy resume corrections (D14) | Gemini via Antigravity | 97937a6c | report + diff | findings 1, 2, 3 | 135 focused; 3 new tests fail on base, one existing test made deterministic | group redaction | Integrated at 97937a6c..782fc2f4; integrator reran 3 failed on base, 3 passed after. |
| E2 group redaction (D14) | Grok Build | 97937a6c | report + diff | finding 4 | 43 related; 1 new test fails on base | policy | Integrated at 782fc2f4; integrator reran 1 failed on base, 1 passed after; append conflict kept both tests; 152 related passed, mypy clean. |
| J1 journey surface coverage (D15) | Grok Build | ea574914 | report + diff | J36: runs timing fixture, 613 surfaces | 2 registration tests, 40 release, 24 docs | src/ | Integrated at 14251dc2; integrator reran 2 passed. |
| B1 binding refresh (D16) | GLM-5.4 via OpenCode | be61d711 | report + diff | 653 stale journey-rule hashes | 137 acceptance tests; 0 hash mismatches of 1,686 | release_acceptance/ | Integrated at c7c5664b. |
| B2 hermetic benchmark binding (D16) | Grok Build | a5a182c2 | report + diff | bound node passes in its lane | 40 moved tests, 531 acceptance tests | tests/, release_acceptance/ | First attempt stopped correctly (lane rule); second moved the tests. Integrated at f03d7b35; journeys 42 passed. |
| D17 repeat upgrade (D17) | GLM-5.4 via OpenCode | d0851290 | report + diff | repeat upgrade with a user server on the same launcher | 29 new cases (15 fail on base), 76 install tests | installation_upgrade `_retarget`, tests, changelog | Integrated; integrator reran 15 failed on base and 76 passed after. |
| D18 isolated memory measurement (D18) | GLM-5.4 via OpenCode | 3c6a9617 | diff | peak independent of coverage and other threads | 3 cases pass plain, with a churning thread and under `--cov`; 160 passed at `-n 8` with coverage | tests/agents/test_response_memory.py | Integrated. The lane timed out at 1500 s after a complete diff; the integrator ran the validation. |

## Release 2 closure

1. [x] All current package IDs satisfy the frozen criteria, dependencies and negative controls. R16–R19 are Done (E16–E19).
2. [x] Release-specific R24 regression coverage, compatibility and honest capability limits are recorded (E16–E19, D11–D18).
3. [x] Measurements are reproducible: the paired benchmark script, contract and controlled run are in E16.
4. [x] Independent review passed the implementation and directly affected corrections (review slices A and C, correction review; D11, D13, D14). No mandatory blocker remains, and no Release 2 item is deferred.
5. [x] The exact candidates passed mandatory validation and CI, and the reviewed changes landed on verified public main (PR 43, PR 44; E19).
6. [x] Integrated revision 5fdb7130 and its post-merge CI are confirmed. Local main equals public main and the reviewed source (E19).
7. [x] Installation, offline smoke, preservation and rollback evidence are verified (E19).
8. [x] Closure record saved on the local Release 2 closeout branch and cycle report delivered.

