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
| Candidate | none yet |
| Public target | `Buckeyes22/pitwall` `main` |
| PR / CI | none yet |
| Owner | integrator |
| Next action | Implement R23-A (gate and decision store), R23-B (opt-in adaptive order and rollback) and D29 in parallel lanes. |

## Packages

| ID | Depends on | State | Owner | Allowed changes | Acceptance evidence | Blocker / recovery |
|---|---|---|---|---|---|---|
| [R23](scope.md#r23) | R22 (Done, E22) | In progress | integrator | `src/pitwall/agents/adaptive.py` (new), `adaptive` command group, group `adaptive` table, group decision document field, explain trace field, docs, tests, decision report | E23 | none |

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

## Assignments

| Lane | Executor | Base | Owns | Contract | Gate | Must not touch | Result |
|---|---|---|---|---|---|---|---|
| R23-A gate and decision store | GLM-5.4 via OpenCode | 183212cd | `adaptive_gate.py`, `adaptive gate` and `adaptive decisions` | Gate v1, R23 contract | controlled PROMOTE fixture, one refusal per reason, suite v1 HOLD | routing code | Running |
| R23-B adaptive order and rollback | Grok 4.7 via Grok Build | 183212cd | `adaptive.py`, group `adaptive` table, reorder hook, explain | R23 contract | refusal codes, fingerprint without opt-in, rollback leaves state byte-identical | `cli.py`, recommender | Running |
| D29 upgrade pin | MiniMax M3.1 Flash via OpenCode | 183212cd | `installation_upgrade.py` pin | Release 3 installation: the live Claude config made reviewed pins stale | regression failed on the old pin; 136 install tests | apply semantics | Integrated. |

## Release 4 closure

1. [ ] All current package IDs satisfy the frozen criteria, dependencies and negative controls.
2. [ ] Release-specific R24 regression coverage, compatibility and honest capability limits are recorded.
3. [ ] The gate decision and the tested rollback are explicit and reproducible.
4. [ ] Independent review passed the implementation and directly affected corrections. No mandatory blocker remains. All other findings have a disposition.
5. [ ] The exact candidate passed mandatory validation and CI. The reviewed changes landed on verified public main.
6. [ ] Integrated revision and post-merge CI are confirmed. Local main and the reviewed source are reconciled.
7. [ ] Installation, offline smoke, preservation and rollback evidence are verified, or unchanged components are recorded with the reason.
8. [ ] Closure record saved and cycle report delivered.
