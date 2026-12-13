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
