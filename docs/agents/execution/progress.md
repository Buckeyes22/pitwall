# Release 1 progress

[Contract](README.md) · [Frozen acceptance criteria](scope.md) · [Evidence](evidence.md) · [Decisions](decisions.md) · [Deferred items](deferred.md)

## Handoff

Release 1 closed at public main 16931f0fcc7358e3dc7416b4bf09b32f1c7a871c via PR 40 (E15). Release 2 closed at public main 5fdb7130b8e9392b6ae3d6c939795d9df92bc2eb via PR 43 and PR 44; integrated CI 49395624258 and installed smoke passed (E19 final disposition, [release-2.md](release-2.md)). Release 3 closed at public main 183212cd896f0a03b90c8048368575f4bfae2ccd via PR 45; integrated CI 49486235140 and installed smoke passed (E22 final disposition, [release-3.md](release-3.md)). Release 4 closed at public main 34d8f4ff2ea3bf7665181eee501f447947f3202d via PR 46, with D32 and this record in the closure pull request; integrated CI 49536671707 and installed smoke passed (E23 final disposition, [release-4.md](release-4.md)). The program is complete.

Update this handoff at each transition with the owning branch, candidate commit, last passing check, blockers and next action. Count progress from the rows below. Ready means eligible, not underway. Waiting means prerequisites remain. Active, Review and Correction share the three-slot limit. Blocked requires a recovery step. Done requires evidence. In the final column use a unique evidence ID such as `E01` for Done or Blocked. Give its matching evidence entry a heading beginning with that ID. A deferred finding cannot be used to close a package.

| ID | Target | Depends on | State | Owner role | Evidence or blocker |
|---|---|---|---|---|---|
| [R01](scope.md#r01) | Capture the failures and establish a baseline | none | Done | QA | E01 |
| [R02](scope.md#r02) | Make the running build identifiable | R01 | Done | Release | E02 |
| [R03](scope.md#r03) | Stop false provider cooldowns | R01 | Done | Adapters | E03 |
| [R04](scope.md#r04) | Make replay safe across every retry path | R01 | Done | Runtime | E04 |
| [R05](scope.md#r05) | Introduce compatible result readers and one acceptance predicate | R01 | Done | Runtime | E05 |
| [R06](scope.md#r06) | Validate provider outputs and identify what ran | R03, R05 | Done | Adapters | E06 |
| [R07](scope.md#r07) | Enforce task expectations and dependency evidence | R05, R06 | Done | Scheduler | E07 |
| [R08](scope.md#r08) | Separate stop, pause, cleanup and completion | R05 | Done | Channel | E08 |
| [R09](scope.md#r09) | Make receipts and ledger persistence honest | R05 | Done | Runtime | E09 |
| [R10](scope.md#r10) | Give groups a single authoritative final answer | R03, R04, R06, R09 | Done | Runtime | E10 |
| [R11](scope.md#r11) | Carry the decision through every public surface | R07, R08, R09, R10 | Done | Integration | E11 |
| [R12](scope.md#r12) | Protect gate evidence and resumability | R07, R08, R09 | Done | Delivery | E12 |
| [R13](scope.md#r13) | Preflight and upgrade the installation as one unit | R02, R05 | Done | Release | E13 |
| [R14](scope.md#r14) | Correct product claims and operator guidance | R02, R11 | Done | Documentation | E14 |
| [R15](scope.md#r15) | Ship the correctness release and rehearse rollback | R11, R12, R13, R14 | Done | Release | E15 |

## Release 1 closure

Check each once and reference its evidence. A single record can establish multiple checks. Do not run a second review or deployment just to fill out the list.

- [x] R01–R14 satisfy the frozen matrix. R15 candidate and rollback rehearsal are ready.
- [x] Release-specific R24 adapter, host and regression coverage is recorded.
- [x] Mandatory validation and CI passed for the candidate. Independent review is recorded.
- [x] No unresolved release blockers remain. Every unrelated finding has a disposition.
- [x] Reviewed changes landed on public main. Confirm the exact integrated revision and required checks.
- [x] Runtime, shims and active plugins agree on the target machine. Confirm the actual executable and compatibility.
- [x] Post-installation offline smoke tests passed, including failure and recovery controls.
- [x] R15 is closed with deployment and rollback evidence. All 15 packages are Done.
- [x] Deliver the completion report with commit, test results, installation evidence, limitations and deferred items. Stop here.

## Bounded review handoff

Give each implementer or reviewer one package ID or a defined release diff, acceptance link, permitted change surface, exact validation, exclusions and deadline for reporting a blocker. Require a concise verdict with reproducible evidence. Return unrelated findings to the integration owner. Do not start a second search for improvements after passing the assigned checks.
