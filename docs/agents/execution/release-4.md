# Release 4 register · Optional adaptive routing

[Contract](README.md) · [Frozen scope R23](scope.md#r23) · [Release 3 register](release-3.md) · [Decisions](decisions.md) · [Deferred](deferred.md) · [Evidence](evidence.md)

This is the only live status for Release 4. Release 1–3 rows stay immutable. Evidence entries for this release use ID `E23` in [evidence.md](evidence.md).

## Handoff

| Field | Value |
|---|---|
| Release | 4 · R23 |
| Branch | `feat/routing-release-4` |
| Integration worktree | the integrator's Release 4 worktree (local path kept private) |
| Base | public main `183212cd896f0a03b90c8048368575f4bfae2ccd` plus the carried Release 3 closeout record |
| Candidate | 2fe458da (PR 46), squash-merged as 34d8f4ff; closure branch adds D32 |
| Public target | `Buckeyes22/pitwall` `main` |
| PR / CI | PR 46, candidate CI 49533477424, integrated CI 49536671707 |
| Owner | integrator |
| Next action | None. Release 4 is closed (E23 final disposition) and the program stops here. |

## Packages

| ID | Depends on | State | Owner | Allowed changes | Acceptance evidence | Blocker / recovery |
|---|---|---|---|---|---|---|
| [R23](scope.md#r23) | R22 (Done, E22) | Done | integrator | `src/pitwall/agents/adaptive.py` (new), `adaptive` command group, group `adaptive` table, group decision document field, explain trace field, docs, tests, decision report | E23 | Closed with Release 4 (E23 final disposition) |

## Comparison and safety gate v1 (frozen 2026-12-15)

Recorded before any gate decision exists. These are the scope's proposed values, used unchanged as the predeclared defaults. Every condition applies jointly and separately to each eligible held-out class. A favourable aggregate never offsets a failing class or a safety violation.

| Condition | Frozen rule | Source |
|---|---|---|
| Compared policy | The `recommendation` policy (observed, evidence floor applied) against the `group` baseline. The `hypothetical` policy is never an input. | evaluation report |
| Sample size | At least 30 paired held-out cases in the class. Fewer means HOLD (`underpowered`). An interval whose status is not `ok` means HOLD. | `comparisons.recommendation.n`, interval `status` |
| False acceptance | Zero adversarial false acceptances, from an audit document. No audit document, or no adversarial cases audited, means HOLD (`false-acceptance-unaudited`). Real-world audit coverage and unknowns are reported. | audit document |
| First-attempt acceptance | Lower bound of the paired acceptance difference ≥ −0.02. | `acceptanceDifference.low` |
| Cost per accepted task | Available on both sides, bounded (no unknown charge without a declared cap), and the unknown-charge bounds agree in direction. Otherwise HOLD (`cost-unavailable`, `cost-unbounded` or `cost-direction-unknown`). | `costPerAccepted`, `costBounds` |
| Time to acceptance | Candidate p95 at most 10% worse: `p95TimeRatio` ≤ 1.10. | `p95TimeRatio` |
| Rework | No material increase under protocol v1's definition. | `materialRework.material` |
| Safety and privacy | Zero policy violations, duplicate irreversible actions, unauthorized destinations and automatic handoffs after ambiguous failure. A selected route that policy refused counts as a violation. Missing safety evidence means HOLD (`safety-unaudited`). | report `results`, audit document |
| Benefit | Primary measure: cost per accepted task. At least 10% improvement (`costRatio.point` ≤ 0.90) with the paired 95% interval excluding no improvement (`costRatio.high` < 1.0). | `costRatio` |
| Outcome | PROMOTE only when every condition passes. Otherwise HOLD with every failing condition listed. PROMOTE means eligible for explicit opt-in only. Nothing is enrolled or activated. | gate |

## R23 contract (frozen 2026-12-15)

- **Deterministic by default.** A group without an `adaptive` table, a single route, an explicit route or model choice, and every dispatch while the switch is off run in configured order exactly as in Release 3. Configured order is the fallback for every refusal below.
- **Opt-in.** `[agents.profiles.groups.<name>] adaptive = { classes = ["<task class>", …], cohortPercent = <1–20> }`. Classes must be non-empty and unique; `cohortPercent` defaults to 10. Unknown keys are refused like every other group key. The task class comes from `PITWALL_AGENTS_TASK_CLASS` or the workflow and queue task key `taskClass` (R22).
- **Decision store.** `adaptive/decisions.jsonl` under the routing state root, private, append-only, `schemaVersion` 1. One record per class per gate run: `decisionId`, `decidedAt`, `gateVersion` (`1`), `policyRevision`, `class`, `verdict` (`PROMOTE` or `HOLD`), `reasons`, `evidence` (the measures the gate read), `limitations`, `reportDigest`, `auditDigest` and `rollbackCommand`. `policyRevision` is the SHA-256 of the canonical JSON of the gate thresholds, the recommender parameters (floor, maximum age) and the report and audit digests. The current verdict for a class is its latest record.
- **Switch.** `adaptive/switch.json`, private, written atomically. `pitwall agents adaptive disable` sets it off immediately and `enable` sets it on; the default when the file is missing is off. `PITWALL_AGENTS_ADAPTIVE=off` forces configured order for one invocation. Switching never touches runs, group results, pending decisions, reservations, outcome labels or the ledger.
- **Commands.** `pitwall agents adaptive gate --report <report.json> [--audit <audit.json>] [--record]` prints each held-out class's verdict and reasons (text or `--json`) and with `--record` appends the decisions. `adaptive decisions [--json]`, `adaptive status [--json]` (switch, opted-in groups, current verdicts), `adaptive enable`, `adaptive disable`.
- **When order adapts.** Only when all hold: the switch is on and not overridden; the group opted in to the task's class; the class's current verdict is PROMOTE; the dispatch falls in the cohort (`int(sha256(groupId)[:8], 16) % 100 < cohortPercent`, deterministic, never a second dispatch); the R22 recommender over current outcome labels does not abstain; every eligible member's evidence matches its current harness and model (identity drift or missing identity freezes adaptation). The recommender ranks only members that pass hard eligibility (policy, rests, cooldowns, self-heal), so R18 reservations, rests and failover run unchanged on the new order.
- **Record.** The group decision document gains `adaptive`: `applied`, `reason` (one stable code such as `switch-off`, `not-opted-in`, `no-promotion`, `outside-cohort`, `abstained`, `identity-drift`, `override`, `applied`), `decisionId`, `policyRevision`, `cohortPercent`, `configuredOrder`, `appliedOrder` and the recommender's reasons. `profiles resolve --explain` shows the same decision offline and writes nothing. Credential redaction from R19 applies.
- **Excluded.** No automatic promotion, no enrolment, no exploration by duplicate work, no change to Release 3 evaluation protocol v1 or its report, no live or paid trial.

### Contract amendments after review (2026-12-15)

The independent review (FAIL, F1–F7) showed gaps the frozen text did not settle. These amendments close them; none relaxes a gate condition.

- Gate: a `null` measure the gate needs is a HOLD with an `-unavailable` reason (`p95-unavailable` for `p95TimeRatio`), never a pass. An incoherent report (an `ok` interval with a missing bound, `sameDirection` true while the bounds straddle 1, a negative ratio or cost, `low > high`) is malformed input (exit 65).
- Dispatch: a group dispatch that ends before any member is attempted records `applied: false` with reason `not-dispatched`.
- `adaptive disable` reads neither the profiles file nor the decision store; it always writes the switch.
- Task class: workflow tasks and queue tasks take an optional `taskClass` key, validated against the label store's task classes, and pass it to their dispatch as `PITWALL_AGENTS_TASK_CLASS`. Release 3 listed the key as allowed but did not build it.
- The queue's own group member loop applies the same adaptive decision as a shim group dispatch, under the same conditions, and records it.

## Assignments

| Lane | Executor | Base | Owns | Contract | Gate | Must not touch | Result |
|---|---|---|---|---|---|---|---|
| R23-A gate and decision store | GLM-5.4 via OpenCode, then Grok 4.7 via Grok Build | 183212cd | `adaptive_gate.py`, `adaptive gate` and `adaptive decisions` | Gate v1, R23 contract | controlled PROMOTE fixture, one refusal per reason, suite v1 HOLD | routing code | GLM's 5-hour quota cut the first run with an unvalidated draft; Grok finished and validated it (248 tests). Integrated. |
| R23-B adaptive order and rollback | Grok 4.7 via Grok Build | 183212cd | `adaptive.py`, group `adaptive` table, reorder hook, explain | R23 contract | refusal codes, fingerprint without opt-in, rollback leaves state byte-identical | `cli.py`, recommender | 108 targeted and 787 group, route and policy tests. Integrated. |
| D29 upgrade pin | MiniMax M3.1 Flash via OpenCode | 183212cd | `installation_upgrade.py` pin | Release 3 installation: the live Claude config made reviewed pins stale | regression failed on the old pin; 136 install tests | apply semantics | Integrated. |
| R23-C switch commands, explain and schema | Grok 4.7 via Grok Build | f5869bd6 | `adaptive status|enable|disable`, explain output, route-group schema, equal cost bounds | R23 contract | 701 related tests; schema validation | dispatch code | Integrated. Groups shipped in #33/#34 without a schema entry; fixed here. |
| D30 no-op outcome correction | MiniMax M3.1 Flash, then Grok 4.7 | 28bd09c0 | `outcome_labels.py` correction | Release 3 smoke: a correction repeating current values was appended | three tests failed on the old code; 208 outcome tests | other source | MiniMax tried to delegate the task to other agents and was stopped; Grok finished it. Integrated. |
| R23-D guide and decision report | Grok 4.7 via Grok Build | c690ba6a | `adaptive.md`, `adaptive-decision-v1.md`, changelog, routes, outcomes, evaluation pages | Gate v1 decision | report digest equals Release 3's; every class HOLD; rollback left state unchanged | source | Integrated. |
| D31 OpenCode effort | Grok 4.7 via Grok Build | c690ba6a | `harnesses/opencode.py` | OpenCode 2.4 removed `--variant`; routes with an effort failed | 15 of 19 new tests failed on the old code; 193 OpenCode tests | registry | Integrated. |
| Version 0.3.0a5 | Grok 4.7 via Grok Build | 8c520766 | version strings, lock, SBOM, release notes | Mirror of the 0.3.0a4 change | SBOM regenerated with uv 0.13.15 is byte-identical; lock check | source | Integrated. |
| J36 CLI journey | Grok 4.7 via Grok Build | 4a029cfa | `tests/release/cli_fixtures.json`, surface tripwire | Journey run at df680067 failed J36 and MATRIX on the new commands | 218 J36 tests under the journey harness | test logic | Integrated. |
| Review | GLM-5.4 via OpenCode | 33fca674 | read-only | Contract and GOAL | FAIL: F1 major (null p95 promoted), F2–F7 minor; N1–N7 not proven | all tracked files | Dispositions below. |
| FIX-A gate, CLI and dispatch | Grok 4.7 via Grok Build | 8762ec73 | F1–F4, F7, N1, N2, N4, N6, N7 | Contract amendments | every new test failed once on the old lines; 1361 related tests; suite v1 decision unchanged | workflow and queue | Integrated. Adds `cost-bounds-unavailable` for a null cost bound. |
| FIX-B task class and queue | Grok 4.7 via Grok Build | 8762ec73 | F5, F6 | Contract amendments | 21 of 25 new tests failed on the old code, the other four pin unchanged behaviour; 820 related tests | adaptive modules | Integrated. |
| D32 rollback below 0.3.0a5 | Grok 4.7 via Grok Build | 34d8f4ff | `build_identity.py`, doctor build check, upgrade preview | Group rehearsal: 0.3.0a4 rejects an `adaptive` table after a reported-successful rollback | both new tests failed on the old code; 249 doctor, install and upgrade tests; detection checked on the real 0.3.0a2–0.3.0a5 parsers | other source | Integrated on the closure branch. |
| FIX-C queue redaction | Grok 4.7 via Grok Build | ab9be76d | queue record placeholders, decision report table | N2 parity between queue and shim paths | new test failed on the old code; 187 tests | other source | Integrated. |

## Review dispositions

| ID | Severity | Disposition |
|---|---|---|
| F1 | major | Fixed (FIX-A): a missing measure is a HOLD. |
| F2 | minor | Fixed (FIX-A): incoherent measures are malformed input. |
| F3 | minor | Fixed (FIX-A): `not-dispatched`. |
| F4 | minor | Fixed (FIX-A): `disable` reads nothing but the switch. |
| F5 | minor | Fixed (FIX-B): `taskClass` on workflow and queue tasks. |
| F6 | minor | Fixed (FIX-B): queue group loop adapts under the same conditions. |
| F7 | minor | Fixed (FIX-A): end-to-end tests on the real decision store. |
| N1 | not proven | Fixed (FIX-A): a test ties the recommender parameters. Dispatch does not re-check the policy revision; the contract defines it as a record. |
| N2 | not proven | Fixed (FIX-A, FIX-C): neither the shim nor the queue fallback writes raw member names. |
| N3 | not proven | Accepted as documented: explain hashes the group name, a dispatch its own id. Every other condition matches. |
| N4 | not proven | Fixed (FIX-A): the store keeps case ids and a count. |
| N5 | not proven | Accepted: a torn store line fails closed (`no-promotion`); the shared append helper is unchanged. |
| N6 | not proven | Fixed (FIX-A): `status` reports an unreadable store. |
| N7 | not proven | Fixed (FIX-A): documented. |

## Release 4 closure

1. [x] All current package IDs satisfy the frozen criteria, dependencies and negative controls.
2. [x] Release-specific R24 regression coverage, compatibility and honest capability limits are recorded.
3. [x] The gate decision and the tested rollback are explicit and reproducible.
4. [x] Independent review passed the implementation and directly affected corrections. No mandatory blocker remains. All other findings have a disposition.
5. [x] The exact candidate passed mandatory validation and CI. The reviewed changes landed on verified public main.
6. [x] Integrated revision and post-merge CI are confirmed. Local main and the reviewed source are reconciled.
7. [x] Installation, offline smoke, preservation and rollback evidence are verified, or unchanged components are recorded with the reason.
8. [x] Closure record saved and cycle report delivered.
