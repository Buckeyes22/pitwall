# Release 1 progress

[Contract](README.md) · [Frozen acceptance criteria](scope.md) · [Evidence](evidence.md) · [Decisions](decisions.md) · [Deferred items](deferred.md)

## Handoff

Scope frozen on 13 December 2026. Planning complete. Product implementation has not started. No package is active or blocked. The last evidence is [B00](evidence.md#b00--historical-baseline), which predates this release.

**Next action — R01.** Start from current public main on a focused branch. Record its SHA and reproduce B01–B08 in isolated temporary homes. Port sanitized fixtures using ShimSandbox. Leave production behavior unchanged. Close R01 when the controls and reproducible evidence are recorded. The product fixes belong to their own packages.

Update this handoff at each transition with the owning branch, candidate commit, last passing check, blockers and next action. Count progress from the rows below. Ready means eligible, not underway. Waiting means prerequisites remain. Active, Review and Correction share the three-slot limit. Blocked requires a recovery step. Done requires evidence. In the final column use a unique evidence ID such as `E01` for Done or Blocked. Give its matching evidence entry a heading beginning with that ID. A deferred finding cannot be used to close a package.

| ID | Target | Depends on | State | Owner role | Evidence or blocker |
|---|---|---|---|---|---|
| [R01](scope.md#r01) | Capture the failures and establish a baseline | none | Ready | QA | — |
| [R02](scope.md#r02) | Make the running build identifiable | R01 | Waiting | Release | — |
| [R03](scope.md#r03) | Stop false provider cooldowns | R01 | Waiting | Adapters | — |
| [R04](scope.md#r04) | Make replay safe across every retry path | R01 | Waiting | Runtime | — |
| [R05](scope.md#r05) | Introduce compatible result readers and one acceptance predicate | R01 | Waiting | Runtime | — |
| [R06](scope.md#r06) | Validate provider outputs and identify what ran | R03, R05 | Waiting | Adapters | — |
| [R07](scope.md#r07) | Enforce task expectations and dependency evidence | R05, R06 | Waiting | Scheduler | — |
| [R08](scope.md#r08) | Separate stop, pause, cleanup and completion | R05 | Waiting | Channel | — |
| [R09](scope.md#r09) | Make receipts and ledger persistence honest | R05 | Waiting | Runtime | — |
| [R10](scope.md#r10) | Give groups a single authoritative final answer | R03, R04, R06, R09 | Waiting | Runtime | — |
| [R11](scope.md#r11) | Carry the decision through every public surface | R07, R08, R09, R10 | Waiting | Integration | — |
| [R12](scope.md#r12) | Protect gate evidence and resumability | R07, R08, R09 | Waiting | Delivery | — |
| [R13](scope.md#r13) | Preflight and upgrade the installation as one unit | R02, R05 | Waiting | Release | — |
| [R14](scope.md#r14) | Correct product claims and operator guidance | R02, R11 | Waiting | Documentation | — |
| [R15](scope.md#r15) | Ship the correctness release and rehearse rollback | R11, R12, R13, R14 | Waiting | Release | — |

## Release 1 closure

Check each once and reference its evidence. A single record can establish multiple checks. Do not run a second review or deployment just to fill out the list.

- [ ] R01–R14 satisfy the frozen matrix. R15 candidate and rollback rehearsal are ready.
- [ ] Release-specific R24 adapter, host and regression coverage is recorded.
- [ ] Mandatory validation and CI passed for the candidate. Independent review is recorded.
- [ ] No unresolved release blockers remain. Every unrelated finding has a disposition.
- [ ] Reviewed changes landed on public main. Confirm the exact integrated revision and required checks.
- [ ] Runtime, shims and active plugins agree on the target machine. Confirm the actual executable and compatibility.
- [ ] Post-installation offline smoke tests passed, including failure and recovery controls.
- [ ] R15 is closed with deployment and rollback evidence. All 15 packages are Done.
- [ ] Deliver the completion report with commit, test results, installation evidence, limitations and deferred items. Stop here.

## Bounded review handoff

Give each implementer or reviewer one package ID or a defined release diff, acceptance link, permitted change surface, exact validation, exclusions and deadline for reporting a blocker. Require a concise verdict with reproducible evidence. Return unrelated findings to the integration owner. Do not start a second search for improvements after passing the assigned checks.
