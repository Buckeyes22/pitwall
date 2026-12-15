# Release 1 evidence

## B00 · Historical baseline

The December audit covered public main at `fdbb3a4c63600f08da66a079a533c96707041879` and the October build labeled `2b29c467`. The [baseline CI run](https://github.com/Buckeyes22/pitwall/actions/runs/49082837320) passed. The audit's 202 focused tests and 132 subtests passed. Separate synthetic probes found the behaviors below. These observations predate remediation. They close no package and make no claim about real provider failure rates.

| Case | Baseline observation | Required control or contrast | Package |
|---|---|---|---|
| B01 | 14 of 15 fake harnesses returned success with no answer. | OpenCode refused. Check all 15 and preserve valid silent writes with proof. | R06 |
| B02 | Empty stdout unlocked the next workflow task. | A failing verifier stopped it. A no-op verifier must not manufacture an answer. | R07 |
| B03 | A read-labeled attempt wrote a marker, failed and exposed the marker to the replacement. | The shared write control stopped. Clean isolated replay must remain possible. | R04 |
| B04 | A quoted rate-limit diagnostic caused failover and a rest on the next invocation. | Neutral text caused no rest. A real provider limit still needs one. | R03 |
| B05 | A reported model mismatch was stored as the requested model. | Distinguish match, mismatch and no report. | R06 |
| B06 | Ledger append failure still produced a receipt with no warning. | Repair twice, retain one logical event and do not dispatch again. | R09 |
| B07 | Groups broke a plain route on the old CLI. Both builds printed the same version. | Removing the table restored the old parser. Check upgrade and rollback. | R02, R13 |
| B08 | The existing stop contract can classify a cooperative zero exit as succeeded. | Distinguish stop acknowledgment, process cleanup and completed work. | R08 |

## Evidence entry format

Use a heading such as `## E01 · R01` for each proof or blocker. For each ID record owner, date, base and candidate commits, worktree, target, exclusions, fixture and positive control, exact command, before and after verdicts, test counts, review disposition, unresolved gate, next action and proof link. Use public-safe references. Keep logs and machine paths local. Record pre-existing failures separately. For deployment include the target build identity, sanitized smoke results and rollback proof.

For R24 coverage, attach the 15-adapter matrix to R06, host enforcement matrix to R11 and release-specific regression summary to R15. Cite existing results once. For each release checklist item, provide a link or an evidence ID before marking it complete.

## E01 · R01

QA owner is the integrator. Public base fdbb3a4c, planning parent 1d88ff18.
Reproduce B01–B08 with temporary homes and fixture executables. Contrast nonzero
exit, a real quota event, verified success and shared-write refusal. Use the focused
pytest routing tests and the isolated fixture probes. Close when the observations
and controls are reproducible. No runtime edits, new benchmark service or live calls.

2026-12-13 · feat/routing-reliability · fixture port a8ba450c. Python 3.14.10,
both builds 0.3.0a1. Ran the four original probes (probes, workflows, failover,
compatibility) with the project interpreter. Reproduce the functional subset with
`uv run python -m tests.agents.routing_probes [comparison-executable]`.
The first workflow probe timed out on slow temporary storage. Rerun on local
temporary storage reproduced B01–B07. Both builds accepted 14/15 blanks and
malformed, explicit error and mismatched Qwen responses, preserved exit 3, ran
two tasks with missing or no-op checks versus one with a failing check, and
emitted a receipt despite ledger failure. Four profile checks gave exit 78
only on the older parser with groups. Three group checks included the visible
edit on read and one launch on shared write. Six quota checks gave cumulative
attempts 2/3 for quoted and genuine limits versus 1/2 for neutral text.
The sandbox supplies an allowlisted environment, fake keys, isolated PATH and
binary overrides. No operator credentials or real providers participate.

`uv run pytest -q tests/agents/test_{queue_route_groups,workflow_channel_e2e,project_issuer,channel_steer_integration,scheduler}.py -k 'resume or stop or route_group or issuer or tier1 or verification'`
passed 57 tests and 2 subtests (16 deselected), including verification,
issuer, queue and resume controls. The honored-stop test separately passed
under the incorrect B08 expectation. Ruff and a direct exit-3 control passed
on the port. Integration review accepts the baseline only. Candidate review
remains due at R15.

## E02 · R02

2026-12-13 · minimuse on fix/r1-release from a8ba450c owns doctor/build, tests and guidance.
Reproduce B07 against plain-profile control. Run focused pytest (doctor) and Ruff.
Stop at the linked [acceptance and exclusions](scope.md#r02). Report at focused green or blocker.

## E03 · R03

2026-12-13 · gemini on fix/r1-adapters from a8ba450c owns failure/rests, tests and guidance.
Reproduce B04 against genuine-limit control. Run focused pytest (failure,rests) and Ruff.
Stop at the linked [acceptance and exclusions](scope.md#r03). Report at focused green or blocker.

## E04 · R04

2026-12-13 · integrator on feat/routing-reliability from a8ba450c owns dispatch/queue/scheduler, tests and guidance.
Reproduce B03 against clean-isolated control. Run focused pytest (route_groups,queue_route_groups,scheduler) and Ruff.
Stop at the linked [acceptance and exclusions](scope.md#r04). Report at focused green or blocker.

Candidate 19592446. B03 now stops at the first changed shared read. The isolated
control uses an operator-declared side-effect-free task pinned to its exact
base and a fresh worktree with supervisor proof. Five snapshot cases reject
dirty and restaged content, ignored and untracked markers and moved commits.
The queue refuses a stale safe flag, the scheduler refuses missing launch
proof and resume retains the marker. Same-user execution requires operator
control of external effects. Run pytest separately on tests/agents/test_{route_groups,queue_route_groups,scheduler,dispatch_rests}.py.
40 group, 5 snapshot, 23 scheduler and 21 rest cases passed, plus Ruff.
Combined runs terminated under memory pressure. Recovered in smaller lanes
using PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 and -p pytest_asyncio.plugin with
empty addopts. Full CI and independent review remain due.

## E05 · R05

2026-12-13 · Integrator on feat/routing-reliability from 19592446. Own the
result companion reader and schema, workflow digest, tests and guidance.
Run pytest on result, workflow and scheduler tests plus schema validation.
Contrast v1 transport with v2 acceptance, invalid proof and unknown versions.
Close at [R05 acceptance](scope.md#r05). No writer activation in this step.

Reader candidate 2a9c71d6. The consumer inventory is in the run records guide.
Retaining the byte-compatible v1 view avoids injecting v2 fields into any
strict serializer. The outcome companion round trips separately. Missing
evidence yields recorded status, unknown policy refuses resume. No writer yet.
pytest tests/agents/test_{outcome,result,workflow,scheduler}.py passed
118 tests and 61 subtests. The additional old-policy case passed separately.
Ruff and tools/agents/validate_json_schemas.py passed. Cross-surface enforcement
and release review remain due at R11 and R15.

## E09 · R09

2026-12-13 · Integrator, feat/routing-reliability from 2a9c71d6. Own ledger,
receipt and result persistence, CLI repair, tests and guidance. B06 versus
a saved result and healthy ledger. Run ledger and dispatch tests. Close at
[R09 acceptance](scope.md#r09) without new services or model retries.

### E02 results

Minimuse 9e418d89 integrated as 962a3f0d. Inert comparison with 2b29c467
and fdbb3a4c gave FAIL and WARN on old grouped and plain configurations,
PASS and PASS on the newer pair. Old grouped exit 78 with zero launches.
Other cases exited zero with one launch. pytest tests/agents/test_*doctor*.py
passed 89 plus 12 subtests, pytest -m release tests/release/test_artifact_build_contract.py
passed 5 including offline sdist to wheel provenance. SIGTERM in combined
runs recovered with reduced plugin loading. Integrator repeated the five
doctor build tests. Custom wrappers can remain unknown. Review due R15.

## E13 · R13

2026-12-13 · Minimuse on fix/r1-install from 962a3f0d owns offline
installation, preview and rollback fixtures with focused install tests.
Use B07 versus restored plain profile. Stop at [R13](scope.md#r13).
No live deployment, provider update or changes to user files.

### E09 results

Candidate 3161118f. pytest tests/agents/test_ledger_repair.py passed 6 tests
covering short writes, denied, interrupted and full storage, corrupt tails,
concurrent and repeated repair and failed private result writes. B06 now
returns a visible deferred warning with one run after four repairs. A lost
authoritative result after child zero reports exit 74. Ruff passed. Wider
receipt checks and release review remain due.

## E08 · R08

2026-12-13 · Integrator from 3161118f on feat/routing-reliability. Own control
state at channel and dispatch, cleanup guards, tests and guide. B08 versus
scope steer success and pause controls. Run pytest channel steer, stop and
cleanup suites. Stop at [R08](scope.md#r08), preserving existing transports.

### E08 results

2833297c · pytest tests/agents/test_{channel_steer_integration,project_stop,steer_cli,steer_log_ordering,worktree_cleanup}.py
passed 98 cases on the implementation. They include cooperative stop with
child zero, ordinary scope steer, duplicate requests, changed identity,
detached child, pause and crash recovery. Cleanup also rechecks unconfirmed
stop state at deletion. Stop admission and completion use one lock. Ruff
passed. Dependency enforcement is checked again at R07 and R11.

### E09 broader checks

The receipt, dispatch contract and channel ledger tests passed 33 tests and
126 subtests during integration. The five release build tests for E02 also
passed on the integration branch with the explicit release marker.

### E03 results

Gemini a73a1649 integrated as e96904e4 plus dispatch wiring bb515894.
The eight worker suites (failure, rests, dispatch_rests, route_groups,
dispatch_model_studio, cooldown_evidence, rests_legacy_lockout and
usage_rests_overlay) passed 233 tests. Integration pytest on
tests/agents/test_{channel_steer_integration,channel_ledger,dispatch_rests,route_groups,cooldown_evidence,ledger_repair}.py
passed 104 including the extra E08 retention case and final E09 event
ordering. Quoted diagnostics and bare codes launch only A both times.
Confirmed limits launch A then B followed by B alone on authorized isolated
replay. Time-ordered writes preserve competing successes and account scopes.
Independent review remains due.

## E06 · R06

2026-12-13 · From bb515894. Gemini on fix/r1-output owns adapter inspection,
fixture matrix and capability guide. Integrator on feat/routing-reliability
owns dispatch and writer activation. Compare B01 and B05 against valid
answer, controlled quiet change and identity fixtures. Run adapter and
dispatch pytest and validate schemas. Stop at [R06](scope.md#r06)
and the bounded adapter part of R24.

### E13 checkpoint

Minimuse e746593d integrated at 0a6a93c4. 38 installation and build tests
passed. Disposable October and December installs with inert Qwen exercised
grouped plain route before and after upgrade and plain route on rollback.
Exit triples were 78/0/0 and 0/0/0. The integration rehearsal initially
lacked the in-progress R06 response module. Both cases passed with it.
A read-only preview revealed unrelated edits in registration files, preserved
timeout overrides and a parallel legacy cache. Correct preview handling and
retest without changing user configuration before accepting R13.

### E06 checkpoint

Preliminary combined test run had three obsolete usage expectations and 104
passes. Added a terminal answer to the positive stream and asserted diagnostic
retention with refusal for a traceback. The dispatch usage and response
suite passed 77 tests, and 49 outcome, empty, upgrade, reference and response
checks passed. The fixture runner reproduced exit 77 for all 15 blanks,
malformed and provider error, exit 3 unchanged, one launch for each blank
producer and a visible deferred ledger warning. Strict source typing passed
after binding the child exit in the output step. Adapter matrix still pending.

### E06 results and R24 adapter coverage

Gemini 36f9a4da integrated as 8bf78535 with writer 7949f2c2. See
[adapter matrix](../provider-responses.md). Worker passed 169 fixtures,
including 48 response checks. Integrated pytest on tests/agents/test_{response,response_dispatch,dispatch_usage,empty_output,harness_usage_parsers}.py
passed 251. No blank accepted, strict mismatch refused, unknown observations
retained. Text alone cannot prove identity or independent completion.
No live vendor certification. Remaining review is at R15.

### E13 results

Correction ab89ec0d integrated as 14e7a28c and 045c82c0. Install, doctor build
and registration suites passed 106 tests and 43 subtests. Additional
integration pytest on test_install_upgrade and test_no_line_references
passed 30. Read-only compatibility preview now preserves bounded timeout
overrides, legacy plugin files and unrelated host configuration. Only the
expected unstamped editable-build restrictions remain. Require a separately
staged stamped wheel at R15. No live change made during preflight.

## E07 · R07

2026-12-13 · Integrator at 045c82c0 on feat/routing-reliability. Own workflow
schema, scheduler, queue translation, tests and guidance. Reproduce B02
with absent and no-op verifier versus verified answer and quiet patch.
Run workflow, scheduler and queue pytest. Stop at [R07](scope.md#r07).

## E10 · R10

2026-12-13 · Gemini at 045c82c0 on fix/r1-groups. Own group resolver, group
summary, tests and guidance. Contrast mixed sentinel and all-skipped cases
with a single selected answer after confirmed limit. Run group pytest.
Integrator handles scheduler consumer coordination. Stop at [R10](scope.md#r10).

### E07 results

8b44f0a7 · pytest tests/agents/test_task_acceptance.py passed eight real
workflow cases using inert executables. Empty output stopped both with and
without a no-op check. Valid output launched the dependent, failed checks
blocked it and changed artifacts refused resume. A silent isolated patch
required its verifier. Fixed a test PATH assumption, a normalization name
collision and replay logic that incorrectly blocked resuming delivery after
an executor success. Workflow, scheduler, channel, queue groups and delivery
suites then passed 143 and 13 subtests. Combined rerun with the new tests
and queue runner passed 162 and 13 subtests. Its only failure was a nested
pytest missing plugins under reduced loading. Repeated all 12 queue runner
tests with plugin loading enabled, all passed. Strict source typing passed
after disambiguating a TOML loop variable (278ffb8c). R12 covers gate recovery.

## E12 · R12

2026-12-13 · Minimuse at 8b44f0a7 on fix/r1-gates owns gate and delivery
proof, landing recovery, scheduler delivery functions and focused tests.
Reproduce moved or dirty evidence versus clean recovery. Run gate,
scheduler delivery, crash and landing pytest. Stop at [R12](scope.md#r12).

### E10 results

Gemini dba87961 integrated as b4223d02, queue wiring e04fde16. Worker
pytest on group_result, route_groups, group_record and cooldown_evidence
passed 110. Integration pytest on group_result, queue_route_groups and
route_groups passed 61, including real queue selection and refusal after
replacement. Direct groups preserve ordered skips. Queue summaries bind
retained attempts and cannot reconstruct historical skips. Unsupported
managed and workflow direct group resolution still refuses. Ruff passed.

## E11 · R11

2026-12-13 · From e04fde16 on feat/routing-reliability. Integrator owns
run inspection, wrapper completion, managed replies, board and workflow
consumers. Gemini on fix/r1-hosts owns the Claude, Codex and Copilot
enforcement matrix, host checks and guide. Exercise missing sentinel,
stale verification, stops and healthy answers in surface, hook and managed
pytest suites. Stop at [R11](scope.md#r11) plus R24 host controls.

### E11 results

Integration 084917eb and 8724493b (Gemini 8f56755f). The first 142 surface
tests passed. New tests exposed the queue ID prefix lookup and an invalid
zero wait in the test. Corrected both and supplied explicit text answers
for nested and channel mock executors. The final pytest selection on
host_enforcement, mcp_event_channel, response_dispatch, task_acceptance,
channel_steer_integration and queue_route_groups passed 140. Tests cover
a flushed wrapper marker, missing or edited output, stop, rejected verifier,
queue and board, CLI, real fixture MCP exchange and initialization refusal.
Hooks see provisional attempt data before completion. Use runs show
with --decision for the reconciled verdict. R24 host evidence is in
[host enforcement](../host-enforcement.md). Live hosts remain unverified.

## E14 · R14

Gemini on fix/r1-guides from 8724493b owns claim corrections, examples,
registry parity and guide tests. Check generated content, links and help.

### E12 results

Minimuse 81a9ff1e integrated as 890948a8. Worker ran 185 focused tests
and three subtests across initial and corrected runs. Removing only the
new acceptance policy reproduced the old digest. Both digests are now
pinned. Integration pytest on scheduler_delivery, merge, landing,
workflow_gates, gates, task_acceptance and queue_route_groups passed 125.
Mypy passed on 524 sources. Gate changes, moved tips, dirty verification
and uncertain delivery block reuse. Ignored files remain outside Git's
dirty check. Same-user commands have no hostile-code isolation.

### Mandatory checks in progress

Ruff and Bandit passed. The Python policy required the fixed Git argument
rationale. Two synthetic strings in doctor_build and group_result were
audited as fixture values. The unchanged secret check passed 462 reviewed
findings after e167a6a8. Full agent tests began at 8724493b and require
failure reconciliation against the integrated delivery changes.

### E14 results

0b6ca2e2 integrated as b397e61c. Gemini passed 41 tests and 77 subtests,
including the four example outcomes. Help, registry counts, generated
content, links across 510 files and parity passed. The facts check reported
180 pending warnings and no errors. Existing review debt remains deferred.
Integration pytest on dispatch_decision_guide and test_no_line_references
passed four after correcting the new delivery references at 93a1be6f.
Plugin structure and native boundaries passed.

## E15 · R15

Start b397e61c. Integrator owns package version, build and mandatory
gates, regression corrections, PR and deployment. Minimuse owns private
October and December upgrade drills. Gemini on fix/r1-artifacts owns
Linux and macOS candidate installation smoke coverage. Compare the old
ambiguous version with an identified wheel and source installation.
Run offline fixtures, static, release, fast and CI checks, require an
independent review before merge and stop at the nine closure checks.
No external release, credentials, paid dispatch or production operation.

### E15 initial candidate and correction gate

0b824026 and 7758f8f9 identify 0.3.0a2. The first candidate validation
required dated notes and historical URL templates. The corrected validator
passed. Offline wheel c56fc0dc0b9758b85b598d1b7af508760c39ff37bd62748e0c126786c2f999ea
passed Minimuse's rehearsal from October and December. Grouped profile
before upgrade gave 78 and 0 respectively. Both switched, routed plain and
group, restored the old executable, 16 shims, profiles and three plugin
caches, and retained four usable decisions via the newer reader. No paid calls.
Gemini 16aa67c3 integrated at 11c7f0b9. Both Linux clean artifact installs
passed smoke_agent_install with the exact revision and doctor. CLI exploration
exposed a missing repair fixture and six additional parser surfaces. Both
inventory checks passed after b15e16c1. Regeneration after the smoke script
needed a workflow test binding. All 1,664 surfaces mapped at f1a23728.
Offline smoke at 94bd81ad passed plain and group, provider error 77,
blocked verifier, stop 130 and deferred reporting repaired twice with one launch.

Independent reviewer November on fdbb3a4c..64682ec4 requested corrections.
R15 holds release for three reproduced safety cases. R09 cleanup discarded
staged rows. Minimuse fix/r1-retain e0b98e26 integrated at 94bd81ad with
33 tests and 21 subtests. R04/R12 concurrent resume launched the same attempt
twice. Gemini on fix/r1-resume-lease from 11c7f0b9 owns scheduler leasing
and interleaving tests. R06 reused a failed turn's model and accepted duplicate
error fields. Minimuse on fix/r1-turn-identity from 11c7f0b9 owns response
parsing and tests. Require independent correction review.

### E15 independent review and CI handoff

The first broad agent run started at 8724493b during integration and
reported 3,513 passes, 19 skips, 1,382 passing subtests and 24 failures.
The delivery writer and readers crossed revisions. Both affected suites
passed 28 tests on the integrated base. Addressed parser documentation,
private ledger lock mode, abort evidence, namespace and terminal Codex
fixture issues. Require fresh CI from a single revision.

The fourth review finding reproduced rollback with unresolved queued work
and an unusable prior executable. Three tests failed before the correction.
At c63ad3cd the installer checks unresolved tasks, executable permissions and
the previous digest before changing files. Resume now checks its state digest
under lease (a7bcec08). Model observations reset across failed turns and
duplicate response fields fail parsing (38e08ea6). All four review blockers
were independently rechecked by November at c63ad3cd. PASS with the
reviewed denominator blob 45173b2b8080228feec1ede8370d2786d9738475.
The reviewer verified 104 regressions, four release and CI checks, three
binding checks, the ledger CLI refusal and the new 1,450-surface denominator.
The six new CLI surfaces and one artifact script account for the increase.
Local pytest on tests/release_acceptance passed 531. Explicit release
selection on workflows, release policy, artifact build, DCO and install
references passed 33. Secret check passed 463 reviewed findings including
the new policy fixture digest. [PR 40](https://github.com/Buckeyes22/pitwall/pull/40)
requires green CI before landing. No external release requested.

### E15 first full CI

At a98f184a the previously failing group passed locally with 167 tests
and 15 subtests. Both upgrade drills passed on that revision, including
retention through rollback, and the installed wheel passed six smoke cases.
[CI 49160475396](https://github.com/Buckeyes22/pitwall/actions/runs/49160475396)
passed 1,060 macOS tests and 986 subtests with four skips and 333 database
tests with two skips. Linux fast reported 11,990 passed, 493 skipped and
five failures. Do not merge that revision. Three tracked version references
were missing. Updated the support table, release install example and
generated SBOM using pinned uv at bc9d216a. Repeated generation is stable.
All 1,038 new CycloneDX distribution digests matched the exact package,
version and URL in the lockfile before baseline review at c23ef733.
Secret scan passed 1,501 reviewed findings and nine related tests passed.

Minimuse on fix/r1-gate-ci from a98f184a owns the two remaining CI failures,
test_base_red_retry_resumes_delivery_without_new_executor_dispatch and
test_runtime_commit_lands_with_queue_land. Preserve each actual gate run
and validate the distinct proof for a guard commit. Require regression
coverage, independent recheck and a new CI run.

### E15 corrected release candidate

042835fc resolved the five Linux failures. Integration ran 80 tests and
the reviewer verified 30. The reviewer then reproduced an unrelated staged
file being committed during guard retirement and an interrupted operation
claiming an unrelated commit with the same subject. R12 ownership required
the correction before landing. At 18660a1e, equivalent to worker 859bf2b8
on the affected paths, dirty state blocks the write. Recovery and landing
require the planned parent, registry-only delta and exact blob. Missing
legacy ownership proof refuses landing. Worker tests passed 72, integrated
pytest on guards_record, queue_parking, landing and recovery_hints passed 86.
Ruff, mypy (524 sources), secret scan and diff checks passed.
November independently rechecked the reproductions, positive recovery and
27 guard cases. PASS at 18660a1e. This supersedes the initial review.
Checks one and two use E01–E14, the upgrade rehearsals here and the R24
adapter and host results in E06 and E11. The final release remains open
until CI, merge, installation and smoke evidence are recorded.

### E15 final disposition · 2026-12-13

Release 1 passed. The final candidate 8ac9df5ff9e92da9a1e39a70b73857e1fbce84e2
contains the independently approved 18660a1e plus the review ledger.
[PR 40](https://github.com/Buckeyes22/pitwall/pull/40) passed
[candidate CI](https://github.com/Buckeyes22/pitwall/actions/runs/49163203891)
after a failed-job retry on the same revision. The package mirror returned
HTTP 403 and the offline schema process timed out on the initial attempt.
No gate or timeout changed. Both disposable home rehearsals and six installed
wheel scenarios passed. The older PR runs for superseded heads do not
establish final acceptance.

Closure checks 3–5. Review passed with all four original and both subsequent
guard counterexamples resolved. F01 and F02 are the only deferred rows.
Squash merge [16931f0fcc7358e3dc7416b4bf09b32f1c7a871c](https://github.com/Buckeyes22/pitwall/commit/16931f0fcc7358e3dc7416b4bf09b32f1c7a871c)
used the reviewed head without override. Git tree comparison returned no
differences. Local main fast-forwarded to public main.
[Integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49167600294)
passed all required jobs. Both runs reported 19 green jobs, zero failed and
three skipped by workflow conditions. The dependency compatibility, mutation
and combined coverage lanes did not run. Counts below are per integrated
lane. Suites overlap and should not be summed.

| Lane | Passed | Failed | Skipped | Detail |
|---|---:|---:|---:|---|
| Fast Linux | 12008 | 0 | 493 | 84.11% coverage, four warnings |
| Integration | 333 | 0 | 2 | Postgres and Redis, one warning |
| macOS | 1060 | 0 | 4 | 986 additional subtests |
| Benchmarks | 4 | 0 | 2 | Serial run |
| Property | 151 | 0 | 2 | One warning |

Closure checks 6–8. Both CI platforms installed the wheel and source
archive in clean environments. Doctor identified the exact merged revision.
A separate clean merged checkout built wheel SHA256
2945b4093a6558955b77c106ff3ecd2872f467ddc6f856c64ffe3647948dce4b.
October and December disposable upgrades restored the old targets, plain
profiles, shims and plugin copies. The retained reader could inspect all
four new results. The active installation switched once after green CI.
A fresh process identified version 0.3.0a2, Python 3.14.10 and the merged
revision. All 119 distributions were compatible. Verification checked every
snapshot entry against its prior and installed digests, the old executable
and its permissions, profile preservation, four retained overrides,
14 registrations and 16 installed shim sentinels. All three managed plugins
match. Claude and Codex managed caches match. Copilot has no cache here.
The backup and rollback pin are private to the installation.

Plain and grouped answers returned usable, a provider error returned 77,
a failed verifier blocked downstream launch and cooperative stop returned
130. Two repairs after ledger failure yielded exactly two events from one
launch. All six offline scenarios passed against the active PATH executable.
Installation doctor reported five passes, one warning, four skips and no
failures. A separately installed legacy Codex plugin remains untouched.
The mcode client was identified manually as 0.6.12 with zero configured
profiles. No live host restarts, live model calls, purchase, production
change, external release or adaptive promotion occurred.

Closure check 9. The completion report identifies the accepted scope,
integrated revision, installation, rollback, measured outcomes and limits.
The post-merge record stays local on docs/routing-release-1-closeout.
No second deployment or subsequent release is part of this cycle.

## E16 · R16

Start 16931f0f. Timing sidecars, a paired baseline/candidate latency
benchmark and a regression gate for five dispatch paths.

- **Contract.** At least 30 alternating baseline/candidate pairs per path
  (direct, group, managed, workflow, queue) in warm and cold conditions on
  an idle controlled runner. A controlled run fails on a median ratio above
  1.10, a p95 ratio above 1.15, more candidate timeouts or noncompletions
  than the baseline, or no completed candidate sample. Load above 25% of the
  CPUs makes a run diagnostic only.
- **Pre-D12 regression found.** The controlled run before D12 failed the
  cold gate: direct 1.100, group 1.104 and queue 1.102 median ratio. Cause:
  the CLI imported command-only modules on the shim path. D12 made them lazy
  and added an import-set guard; median cold cumulative CLI import fell from
  641 ms to 95 ms.
- **Final controlled run.** The benchmark host (20 logical CPUs, load 0.96 before),
  Python 3.14.10, uv 0.13.15; baseline wheel 0.3.0a2 at 16931f0f, candidate
  wheel 0.3.0a3 stamped be61d711. All ten gates pass, 0 timeouts and 0
  noncompletions on either side.

  | Condition | Path | Median ratio | p95 ratio |
  |---|---|---:|---:|
  | warm | direct | 1.003 | 1.008 |
  | warm | group | 0.976 | 0.982 |
  | warm | managed | 0.972 | 0.960 |
  | warm | workflow | 0.993 | 1.003 |
  | warm | queue | 1.006 | 0.977 |
  | cold | direct | 0.921 | 0.953 |
  | cold | group | 0.942 | 0.970 |
  | cold | managed | 0.962 | 0.961 |
  | cold | workflow | 1.020 | 0.993 |
  | cold | queue | 1.062 | 1.001 |

- **Exit-wait test root cause (U7).** A child-exit test failed once at load
  23 because its bound included the child's exec and scheduling time. The
  tests now stamp the exit inside the child with `perf_counter_ns` before
  `os._exit` and bound only the lag (<25 ms) across a phase sweep, for the
  pidfd and blocking paths, with a negative control showing the polling
  wait fails.

## E17 · R17

Start 16931f0f. Bounded reads, streaming hashes, a streaming ledger and
explicit retention classes. Measured on the integration worktree with
traced allocation; candidate code at 14251dc2.

- **Ten-row ledger query.** Incremental traced peak at 1k / 25k / 250k
  ledger rows fell from 1,188,594 / 30,015,508 / 300,909,058 B to
  136,768 / 136,786 / 136,796 B. Growth from 25k to 250k is 1.0001x
  (target below 2x); the peak is far under the 5 MiB target. Totals hash
  identical to the old algorithm (R17-A).
- **Output sizes.** 128 B, 8 MiB and 64 MiB outputs keep identical hashes,
  valid Unicode boundaries and visible truncation. Reads after child exit at
  64 MiB fell from 402,653,911 B to 134,349,357 B (R17-B); peak copies at
  64 MiB fell from 402,661,319 B to 134,482,074 B, 2.004x the output
  (R17-D); 8 MiB peak 17,041,562 B. Constrained disk (ENOSPC) is covered by
  tests.
- **Correctness.** The span scanner matched `json.loads` on 1,920 generated
  cases and, after the slice B corrections (D09), on a further 960: 0
  mismatches. The hang and placeholder reproducers from review slice B pass.
- **Retention.** Retention classes apply to raw diagnostics, accepted
  artifacts and recovery data; a dry run mutates nothing, active, paused,
  disputed and unconfirmed runs are untouched, and `retention.json` is
  written before any deletion (R17-C).

## E18 · R18

Start 16931f0f. Optional per-task policy (providers, routes, locality,
attempts, elapsed time, concurrency, tokens, spend) with atomic
reservations, enforced at direct, group, managed, workflow, queue,
self-heal and auto-answer launch paths.

- A local-only task and a local-only group never fall back to a hosted
  route; self-heal evaluates the full policy read-only before any broker
  call (R18-B2, D13).
- A first attempt that consumes the budget refuses the next with exit 78
  and a redacted reason. Eight processes racing for the last allowance
  produce one reservation (R18-A).
- Unknown price or usage stays unknown and blocks token and spend limits,
  including a resumed attempt that dies before pausing or settling (D14).
- Resume preserves consumed allowances: paused usage accumulates, a dead
  sibling is reconciled without counting the resumed attempt against
  itself, and a resume refused by policy settles its reservation (D11, D14).
- Queue route groups choose and fail over only among members the task
  policy allows; a task with no allowed member fails with the policy
  refusal (D13).
- Reasons, scope state and decision records redact credentials, private
  URLs and account identifiers, including group decision records and group
  skip lines (D11, D13, D14).

## E19 · R19

Start 16931f0f. Offline explanation in profile resolution and a decision
trace per dispatch in run inspection and the board.

- `profiles resolve <route> --explain` launches no provider and writes no
  state: on an empty state root it wrote no files and printed no URL or
  email (R19-A).
- A frozen-snapshot parity suite shows the explanation agrees with
  dispatch, including group members that need self-heal and a route both
  resting and refused (D13).
- Every dispatch writes a decision sidecar shown by `runs show --decision`
  and the board, adding about 4 ms per dispatch. A resumed refusal records
  remaining limits that include earlier consumption and marks the candidate
  ineligible with the refusal code (D14).
- Credential patterns and whole account tokens are redacted in every trace
  (D13).

### E19 Release 2 final disposition · 2026-12-14

Release 2 passed. R16–R19 landed through two public pull requests on
verified main.

[PR 43](https://github.com/Buckeyes22/pitwall/pull/43) carried R16–R19 and
the D11–D16 corrections. Its reviewed head a0233860 passed
[candidate CI](https://github.com/Buckeyes22/pitwall/actions/runs/49371065759)
and was squash-merged with the expected head as
[d0851290](https://github.com/Buckeyes22/pitwall/commit/d0851290f8dc99d98c8ff5ce9a8908d9995ee591).
[Post-merge CI](https://github.com/Buckeyes22/pitwall/actions/runs/49376708857)
passed. The merged tree equals the reviewed head plus the independent
DeepSeek facts change from PR 42, with no file overlap.

Installation preview on the integrator's workstation then blocked on D17,
and the follow-up's first CI run exposed D18.
[PR 44](https://github.com/Buckeyes22/pitwall/pull/44) fixed both. Its head
f7f7c6c0 passed
[candidate CI](https://github.com/Buckeyes22/pitwall/actions/runs/49390143770)
and was squash-merged with the expected head as
[5fdb7130](https://github.com/Buckeyes22/pitwall/commit/5fdb7130b8e9392b6ae3d6c939795d9df92bc2eb).
Git tree comparison against the reviewed head returned no differences.
[Integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49395624258)
passed with 19 green jobs, none failed and three skipped by workflow
conditions. Local main fast-forwarded to public main.

Counts are per integrated lane. Suites overlap, so do not sum them.

| Lane | Passed | Failed | Skipped | Detail |
|---|---:|---:|---:|---|
| Fast Linux | 12327 | 0 | 493 | 84.21% coverage, four warnings |
| Integration | 333 | 0 | 2 | Postgres and Redis, one warning |
| macOS | 1060 | 0 | 4 | 986 additional subtests |
| Property | 151 | 0 | 2 | One warning |
| Fuzz | 149 | 0 | 0 | One warning |

Before the PR, the full journey runner at f03d7b35 passed 42 of 42 journeys.
The matrix covered 1,463 surfaces and 1,686 bound cases, with none unbound
or failing. The controlled benchmark at be61d711 passed all ten gates (E16).

Installation. A separate clean checkout of 5fdb7130 built wheel SHA256
b181d081f0863a9aacd2377dfb6b430055170c41d30d907468dd911ab1536415, stamped
with that revision. It was staged in a new release directory next to the
0.3.0a2 environment, with all 119 distributions from the frozen lock.
Disposable-home rehearsals covered a plain profile and a route group. Each
upgraded 0.3.0a2 to 0.3.0a3 and rolled back to 0.3.0a2. Doctor reported no
failures, all 16 shims returned their usage sentinel, and profiles were
byte-identical at every step.

The real preview had no blockers, no pending workflows and an empty queue.
No shims were running. It listed 33 changes and preserved four Codex hook
overrides. The Claude config was not among the changes. The pin moved
between the reviewed and applied previews only because the live Claude
config is part of the pin and its host rewrites it. Both previews and the
saved backup list the same 33 files.

The active installation switched once, after green integrated CI. A fresh
process identified version 0.3.0a3, revision 5fdb7130 and Python 3.14.10.
Installation doctor reported five passes, one warning and four skips, with
no failures. The warning is the same three notes as Release 1. A separately
installed legacy Codex plugin remains untouched.

All 93 manifest files match their recorded digests. There are 14 channel
registrations and 16 shim sentinels. The profiles and the four hook
overrides match their preserved digests. The Claude and Codex managed caches
match the managed plugins, apart from generated bytecode and the preserved
overrides. The rollback snapshot is private to the installation.

Offline smoke against the active launcher ran in a disposable home with fake
providers, and all nine scenarios passed:

- A plain answer and a group answer returned usable; the group recorded its
  selected member.
- An empty provider reply returned 77 with its soft-denial reason.
- The R16 timing record held every measured phase.
- The R19 explanation left the state tree unchanged and launched no
  provider. The run showed its decision trace.
- An R18 policy refusal returned 78 before any provider launch.
- An R17 retention dry run listed six candidates, deleted nothing and left
  the tree unchanged.
- A failed verifier blocked its dependent task.
- A stop ended the run as cancelled with 143. That is the documented abort
  code for a run without the orchestrator channel.

No live provider calls, purchases, production changes, external tags,
published packages or adaptive promotion occurred.

## E20 · R20

Start 5fdb7130. Append-only outcome labels and their report.

- `pitwall agents outcomes label|correct|reverse|report` writes one private
  `outcomes/labels.jsonl` (schema 1) under the routing state root. Labels,
  corrections and reversals only append, and the current view replays them in
  order (R20-A, R20-B).
- A label counts as verified only when it is accepted, independent,
  identity-matched, answer-bearing and its artifact still matches. Transport
  success, unknown identity, stops, self-assessment and modified artifacts
  never count (R20-A).
- An ambiguous dispatch prefix is refused with every match listed (D21).
- No promotion, inferred historical label or model-card write exists.

## E21 · R21

Start 5fdb7130. Deterministic fixture suite, frozen scoring protocol and report.

- Evaluation protocol v1 was frozen in the register before any comparison ran.
  Suite v1 holds 96 synthetic cases across eight task classes, with a
  SHA-256-pinned manifest (`33d35001…`). Six held-out cases per class make
  every comparison underpowered and advisory by construction (R21-A–R21-C).
- `scripts/release/evaluate_routing.py` launches no provider. Two runs write
  byte-identical reports: report.json `717aaf39…`, report.md `20c4931f…`.
  The reproduction command, digests, coverage and every negative and
  inconclusive result are in
  [evaluation-report-v1.md](../evaluation-report-v1.md) (R21-D, R21-D2).
- An independent review against the frozen contract found four defects:
  excluded cases inside paired comparisons, one class-wide recommendation over
  the union of eligible routes, cost ties broken by manifest order, and an
  unknown charge replacing the whole case cost. Each was fixed with regression
  tests that failed first (D23). A confirmation review replayed all five prior
  scenarios as fixed and found zero disagreements across 800 random suites
  checked against an independent reference. Its remaining items were closed
  (D25).

## E22 · R22

Start 5fdb7130. Observation-mode recommender.

- The recommender applies hard eligibility first, keeps configured order
  below the evidence floor (10 independent labels per class, harness and
  model within 30 days), and reports sample size and intervals (R22-A).
- With `PITWALL_AGENTS_OBSERVE=1`, the group decision document and route
  decision record carry an `observation` record. A fingerprint test compares
  observation off and on: exit, stdout, stderr, provider calls, attempts,
  chosen route, run files, results, decisions, events, ledger, reservations
  and state files are identical (R22-B).
- `profiles resolve --explain --observe` keeps the trace and exit status when
  the observation cannot be built, and says why in one line (D24, D25, D26).
- A capped run log keeps its terminal provider error, so a quota failure is
  classified with its reset time (D22).

### E22 Release 3 final disposition · 2026-12-15

Release 3 passed. R20–R22 landed through one public pull request on verified
main.

[PR 45](https://github.com/Buckeyes22/pitwall/pull/45) carried R20–R22, the
0.3.0a4 version change and the D19–D28 corrections. Its reviewed head
095d8d37 passed
[candidate CI](https://github.com/Buckeyes22/pitwall/actions/runs/49482456386)
and was squash-merged with the expected head as
[183212cd](https://github.com/Buckeyes22/pitwall/commit/183212cd896f0a03b90c8048368575f4bfae2ccd).
Git tree comparison against the reviewed head returned no differences.
[Integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49486235140)
passed with 19 green jobs, none failed and three skipped by workflow
conditions. Local main fast-forwarded to public main.

Counts are per integrated lane. Suites overlap, so do not sum them.

| Lane | Passed | Failed | Skipped | Detail |
|---|---:|---:|---:|---|
| Fast Linux | 12716 | 0 | 493 | 84.50% coverage |
| Integration | 333 | 0 | 2 | Postgres and Redis |
| macOS | 1144 | 0 | 4 | 986 additional subtests |
| Property | 151 | 0 | 2 | |
| Fuzz | 149 | 0 | 0 | |

Before the PR, the full journey runner at 095d8d37 passed 42 of 42 journeys on
the benchmark host. The matrix covered 1,498 surfaces and 1,721 bound cases,
with none unbound or failing. The integrator's workstation could not host the
API journeys because another project's container holds one of their fixed
ports; D28 makes the runner refuse that case reliably instead of failing
intermittently. Security scans, the lint mirror, licences, secrets and five
container image scans passed on the candidate.

Installation. A separate clean checkout of 183212cd built wheel SHA256
c4df360cd3d1fc79c581916e1baf1395da013c9a602c201f51b13587d76b5a02, stamped
with that revision, staged in a new release directory next to the 0.3.0a3
environment. Disposable-home rehearsals covered a plain profile and a route
group. Each upgraded 0.3.0a3 to 0.3.0a4 and rolled back to 0.3.0a3 with
exit 0, unchanged doctor results, 16 shim sentinels and byte-identical
profiles.

The real preview had no blockers and no pending workflows, and listed 16
changes. The first apply refused because the pin had moved: the live Claude
config is part of the pin and its host rewrites it. A preview and apply run
back to back succeeded. This is defect D29, fixed in Release 4. A fresh
process identified version 0.3.0a4 and revision 183212cd. Installation
doctor reported five passes, one warning and four skips, with no failures;
the warning is the known unknown build version of one harness. All 16 shims
returned their usage sentinel, profiles were byte-identical to the saved
copy, and the managed plugin caches report 0.3.0a4.

Offline smoke against the active launcher ran in a disposable home with fake
providers. The nine Release 2 scenarios, unchanged, and four new ones passed
13 of 13 in two runs, once more under strace, and once more in a separate
controller run:

- The Release 2 scenarios passed as before. Their fake provider now answers
  the `run --help` probe, which Release 3 sends before every OpenCode dispatch.
  The unchanged Release 2 fake had counted the probe as an extra provider call
  and slept through it, which made a stop look 30 seconds slow.
- An R20 label appended its record, and the report counted it. The fake
  reports no model, so the label stayed unaudited, as documented.
- Unknown, ambiguous, malformed, path-shaped and empty label targets were
  refused. The store did not change, and no state root was created.
- An R22 group dispatch with observation on and off launched the same member
  once, with identical exit and output. Only the decision document's
  `observation` field differed.
- `profiles resolve --explain --observe` abstained on sparse evidence and left
  the state tree unchanged.

Under strace, the launcher made no write under the user's home and no network
call. The trace showed no access to the real routing state, configuration,
Claude or Codex directories. The only socket calls were local socket pairs
made by the script's own `timeout` wrapper.

No live provider calls, purchases, production changes, external tags,
published packages or adaptive promotion occurred. Evaluation suite v1 is
synthetic; the report makes no claim about real routing quality.

## E23 · R23

Start 183212cd. Opt-in adaptive group order behind comparison gate v1.

- Gate v1 was frozen in the register before any comparison ran.
  `pitwall agents adaptive gate` applies it to each held-out class of an
  evaluation report and records PROMOTE or HOLD with the evidence, exact
  reasons, policy revision, limitations and rollback command in a private,
  append-only store. A missing measure is a HOLD; an incoherent report is
  refused as malformed input (R23-A, FIX-A).
- A group opts in per task class with an `adaptive` table. Order adapts only
  when the switch is on, the class is opted in and promoted, the dispatch is in
  the cohort, the recommender does not abstain and identity matches. Only
  eligible members move, no attempt is added, and every refusal keeps
  configured order with one stable reason. Shim and queue group dispatches
  apply the same decision, and workflow and queue tasks carry `taskClass`
  (R23-B, R23-C, FIX-B, FIX-C).
- `adaptive disable` and `PITWALL_AGENTS_ADAPTIVE=off` return every group to
  configured order. Disable writes only the switch file and does not read the
  profiles or the store (R23-B, FIX-A).
- Decision: suite v1 (report `717aaf39…`, unchanged from Release 3) is HOLD
  for all eight classes: `underpowered`, `false-acceptance-unaudited`,
  `safety-unaudited`, `insufficient-benefit`. A controlled fixture with a
  clean audit promotes `code-repair`, and one changed field refuses it for
  each reason. Automatic selection stays disabled; nothing was enrolled
  ([adaptive-decision-v1.md](../adaptive-decision-v1.md), R23-D).
- Corrections in the release: D29 (an upgrade pin no longer covers host
  configs it does not write), D30 (a no-op outcome correction is refused),
  D31 (OpenCode 2.4 effort as `provider/model#variant`), the route-groups
  schema entry, and D32 (the upgrade preview warns before a rollback that
  the previous build rejects a group's `adaptive` table; doctor fails the
  build check with the remedy).
- An independent review against the frozen contract returned FAIL: one
  major finding (a null p95 ratio was promoted) and six minor ones. All seven
  were fixed with regression tests that failed on their base. Five of the
  seven unproven suspicions were closed; N3 and N5 are recorded with their
  reasons in [release-4.md](release-4.md).

### E23 Release 4 final disposition · 2026-12-15

Release 4 passed. R23 landed through one public pull request on verified
main; D32 and this record follow in the closure pull request.

[PR 46](https://github.com/Buckeyes22/pitwall/pull/46) carried R23, the
0.3.0a5 version change and the D29–D31 corrections. Its reviewed head
2fe458da passed
[candidate CI](https://github.com/Buckeyes22/pitwall/actions/runs/49533477424)
and was squash-merged with the expected head as
[34d8f4ff](https://github.com/Buckeyes22/pitwall/commit/34d8f4ff2ea3bf7665181eee501f447947f3202d).
Git tree comparison against the reviewed head returned no differences.
[Integrated CI](https://github.com/Buckeyes22/pitwall/actions/runs/49536671707)
passed with 19 green jobs, none failed and three skipped by workflow
conditions. Local main fast-forwarded to public main.

Counts are per integrated lane. Suites overlap, so do not sum them.

| Lane | Passed | Failed | Skipped | Detail |
|---|---:|---:|---:|---|
| Fast Linux | 13032 | 0 | 493 | 84.67% coverage |
| Integration | 333 | 0 | 2 | Postgres and Redis |
| macOS | 1146 | 0 | 4 | 995 additional subtests |
| Property | 151 | 0 | 2 | |
| Fuzz | 149 | 0 | 0 | |

Before the PR, the full journey runner at 2fe458da passed 42 of 42 journeys on
the benchmark host. The matrix covered 1,511 surfaces and 1,734 bound cases,
with none unbound or failing. Its first run, at an earlier head, failed J36
and the matrix: the new `adaptive` commands had no CLI journey fixtures, and
later the CLI journey's binding digests were stale. Both were fixed before the
PR. Security scans, the lint job, licences, secrets and five container image
scans passed on the candidate.

Installation. A separate clean checkout of 9bbca0ef (34d8f4ff plus D32)
built wheel SHA256
e57f697a50082ccf0166219d8e77f25588a8518f69bf1c4a90cbb68772fed39c, stamped
with that revision, staged in a new release directory next to the 0.3.0a4
environment. Disposable-home rehearsals covered a plain profile and an
opted-in route group. Each upgraded 0.3.0a4 to 0.3.0a5 and rolled back to
0.3.0a4 with exit 0, unchanged doctor results, 16 shim sentinels and
byte-identical profiles. The first group rehearsal, on the 34d8f4ff build,
showed that 0.3.0a4 rejects the `adaptive` table after a rollback while the
rollback reports success; that is D32. On the 9bbca0ef build the preview
warns before the rollback with the remedy, and 0.3.0a4 rejects the table
afterwards exactly as warned.

The real preview had no blockers and no pending workflows, and listed 16
changes; the live profiles have no `adaptive` table. The first apply
succeeded with the reviewed pin, which confirms D29 on the host where
Release 3 needed a second preview. A fresh process identified version
0.3.0a5 and revision 9bbca0ef. Installation doctor reported five passes,
one warning and four skips, with no failures. The warning names an
unmanaged legacy Codex plugin copy outside Pitwall's caches, which this
program leaves alone, and the separate `mcode` version check. All 16 shims
returned their usage sentinel, profiles were byte-identical to the saved
copy, and the managed plugin caches report 0.3.0a5.

Offline smoke against the active launcher ran in a disposable home with fake
providers. The thirteen Release 3 scenarios, unchanged, and four new ones
passed 17 of 17 in two runs:

- The gate promotes the controlled fixture with a clean audit, holds it
  without an audit, holds a null p95 ratio as `p95-unavailable`, refuses a
  negative ratio with exit 65, and writes nothing without `--record`. One
  recorded run appended a single record with mode 600 under a 700 directory.
- The switch is off by default. `enable` and `disable` changed only
  `switch.json`, and `PITWALL_AGENTS_ADAPTIVE=off` overrides it.
- An opted-in group with the switch off launched one provider in configured
  order and recorded `switch-off`; a group without the table recorded
  `not-opted-in` with configured order.
- Explain reports `abstained` in the cohort with no labels, `outside-cohort`,
  `not-opted-in` for a class outside the table, nothing for a group without
  the table, and `switch-off` after `disable`, and writes nothing.

The suite v1 decision was reproduced after the review corrections: the
report digest is unchanged and the gate gives the same eight HOLD verdicts
with the same reasons. The rollback demonstration in the decision report
left every state file except `adaptive/switch.json` byte-identical.

No live provider calls, purchases, production changes, external tags,
published packages, enrolment or adaptive promotion occurred. Evaluation
suite v1 is synthetic; the report makes no claim about real routing quality.
