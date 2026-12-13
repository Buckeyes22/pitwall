# Pitwall routing execution contract

Approved approach, 13 December 2026. This is a work plan. It does not describe capabilities already shipped. The product baseline is public main at `fdbb3a4c63600f08da66a079a533c96707041879`.

## Start or resume here

1. Read the [progress ledger](progress.md) and the [last decisions](decisions.md). Resume the active package from its exact next action. If none is active, use the first ready package. Only the integration owner updates the shared ledger.
2. Read that package's row in the [frozen scope and acceptance matrix](scope.md). Confirm the worktree and commit against the [evidence log](evidence.md). Reconcile missing evidence for that package only. Keep closed decisions closed.
3. State the package ID, target behavior, exclusions, failure case, positive control, validation command and stop condition before editing. For a new package, record these in its evidence entry. Do not redo the product audit.
4. Finish the smallest change that meets those criteria. Attach evidence and the review disposition. Move on immediately when the package closes. At a handoff, update the ledger before returning control.
5. When the current release's exit checklist is satisfied, record the release commit, report the result and **stop**. The next release starts as a separate work cycle. Deferred work never keeps the current release open.

## Four finite releases

| Release | Package IDs | Finish line |
|---|---|---|
| 1 · Reliability | R01–R15 and the bounded R24 checks below | Tested, independently reviewed, merged, installed on the target machine and smoke-tested, with rollback proven. |
| 2 · Efficiency | R16–R19 | End-to-end timing, resource budgets, storage and routing explanations meet their acceptance tests on a versioned build. |
| 3 · Evaluation | R20–R22 | Repeatable comparisons, independent outcome labels and recommendations in observation mode. Deliver a report even when the evidence is inconclusive. |
| 4 · Adaptive routing | R23 | A documented promotion decision. Enable opt-in routing only when the comparison gate passes. An evidence-backed decision to keep it disabled also closes the experiment. |

**R24 is continuous work, not a fifth release.** For Release 1, require offline fixtures for all 15 adapters, an enforcement matrix for Claude, Codex and Copilot, and the regression tests directly attached to R01–R15. Exercise each supported behavior, record unsupported capabilities explicitly and keep credentials out of fixtures. Reuse those results. Weekly monitoring, historical source review and new provider coverage are outside this release. Later releases refresh only tests affected by their changes.

## Admission rules

| Finding | Disposition |
|---|---|
| A frozen criterion cannot pass | Record a reproducer, criterion ID and minimum correction. Fix inside the affected package. |
| The change introduced a regression | Compare against the baseline or parent, prove causality and repair it. |
| Immediate safety or data-loss risk | Contain it first. Record scope, evidence and residual risk. Admit only the work necessary to restore safety. |
| A mandatory repository, CI or release check fails | Preserve the gate. Determine baseline versus new failure. Fix the smallest proven cause, or mark the affected gate blocked with a specific recovery step. |
| Anything else, including interesting pre-existing defects or polish | Add one concise [deferred finding](deferred.md) and return to the active task. No speculative investigation or adjacent cleanup. |

Capture all admissions in the [decision log](decisions.md). A newly proposed feature changes the frozen scope only under explicit user direction. Neither a reviewer request nor an agent-generated checklist changes the approved scope. Record the reason and exact scope delta before acting on a change. No new generalized framework, service, ceremony or permanent dependency unless essential to a named criterion.

## Work and review limits

- One integrator owns shared contracts and status. At most two additional implementers work on independent packages. One independent reviewer may review the combined candidate. Use fewer people when memory or shared-file conflicts make concurrency costly. Cap all active implementation, correction and review packages together at three. Count only once per package.
- A delegation names the ID, assigned files, expected result, exclusions, evidence, approved access and return condition. No recursive delegation or unrelated fixes. Use existing authorized access and respect the repository's hermetic defaults. Do not send private histories, credentials or workstation configuration to other hosts.
- Review the diff against the frozen criteria. Report blocking findings with a criterion or gate, observable impact and reproduction. Label suggestions separately and defer them. An independent release review can cover multiple packages. No repeated whole-system reviews.
- Verify a correction against the failing case, positive control and directly affected interfaces. After **two unsuccessful fixes for the same cause**, stop repeating the approach. Record the failed attempts, isolate the cause and select one materially different recovery. If it depends on unavailable access, evidence or a consequential choice, mark only that unit blocked and continue ready work. Retain the blocker until it is resolved.
- Reopen a closed item only for new evidence of a failed criterion or regression. Reference the original proof, counterexample and affected scope. A new idea or stylistic preference does not reopen it.

## Definition of done

For each package, demonstrate the specified behavior and negative control, complete relevant tests and documentation, resolve concrete review findings and attach the commit and evidence. Use a reproducible fixture or before-and-after example for documentation and rollout tasks. A package can close with an identified verification record from the integration owner. Independent release review remains mandatory before merge.

Before production changes compare relevant tests on the current base. Use focused checks during implementation and the repository's normal mandatory gates for integration. Follow the [contribution guide](../../../CONTRIBUTING.md), [routing checks](../CONTRIBUTING.md) and [routing architecture](../../sdlc/23-agent-routing.md). Keep every required gate intact. Do not restart passing tests for unrelated changes. A new release candidate needs the applicable checks on its actual revision.

Authorization follows the current user request. This contract defines the finish line without granting publication, deployment, spending or access to private state. Reuse existing approvals. If an external step genuinely needs authorization, finish all independent work, record the precise remaining step and retain the gate.

## Status update format

Report release, closed count out of 15, active IDs, blocker IDs, deferred count, scope changes, last passing gate and next concrete action. Report evidence and decisions rather than activity. Use the [ledger](progress.md) as the only live package status. The original audit and estimate spreadsheet are historical inputs.
