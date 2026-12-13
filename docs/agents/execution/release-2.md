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
| Candidate | none yet |
| Public target | `Buckeyes22/pitwall` `main` |
| PR / CI | none yet |
| Owner | integrator |
| Next action | R16 units U1 (timing record) and U4 (paired benchmark harness) in parallel; U2 and U3 wire the record once U1 lands. |

## Packages

| ID | Depends on | State | Owner | Allowed changes | Acceptance evidence | Blocker / recovery |
|---|---|---|---|---|---|---|
| [R16](scope.md#r16) | R09, R11 (Done, E09, E11) | Active | integrator + workers | `src/pitwall/agents/timing.py` (new), dispatch, scheduler, queue runner and group timing hooks, `runs timing` CLI, benchmark script and tests | E16 | — |
| [R17](scope.md#r17) | R09, R16 | Waiting | — | output tail and hashing paths, `session_usage` streaming, retention classes in existing cleanup helpers | E17 | Needs R16 contract |
| [R18](scope.md#r18) | R04, R10, R16 | Waiting | — | optional task policy, reservations, enforcement at every launch path | E18 | Needs R16 contract |
| [R19](scope.md#r19) | R02, R10, R18 | Waiting | — | offline preview in profile resolution, decision trace in run inspection and board | E19 | Needs R18 |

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

## Assignments

| Unit | Worker | Base | Checkpoint | Failing case / positive control | Tests | Exclusions | Result |
|---|---|---|---|---|---|---|---|
| — | — | — | — | — | — | — | — |

## Release 2 closure

1. [ ] All current package IDs satisfy the frozen criteria, dependencies and negative controls.
2. [ ] Release-specific R24 regression coverage, compatibility and honest capability limits are recorded.
3. [ ] Measurements are reproducible.
4. [ ] Independent review passed the implementation and directly affected corrections. No mandatory blocker remains. All other findings have a disposition.
5. [ ] The exact candidate passed mandatory validation and CI. The reviewed changes landed on verified public main.
6. [ ] Integrated revision and post-merge CI are confirmed. Local main and the reviewed source are reconciled.
7. [ ] Installation, offline smoke, preservation and rollback evidence are verified, or unchanged components are recorded with the reason.
8. [ ] Closure record saved and cycle report delivered.
