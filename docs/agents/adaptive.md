# Adaptive ordering

[Route groups](routes.md#route-groups) · [Evaluation](evaluation.md) · [Release 4 decision](adaptive-decision-v1.md) · [Outcome labels](outcomes.md)

Adaptive ordering can change the order in which an opted-in route group tries its members.
Configured order is the default. It is also the order used whenever adaptation is refused.
The mechanism reorders eligible members of one group. It does not add attempts, and it does
not explore by running the task twice.

A group with no `adaptive` table keeps configured order. So does a single route, an explicit
route or model choice, and every dispatch while the switch is off.

## What has to be true

All of the following have to hold before a dispatch uses an adaptive order. The first one
that fails is the reason recorded, and the members run in configured order.

1. `PITWALL_AGENTS_ADAPTIVE` is not `off`.
2. The switch file is `on`.
3. The group opted in to this task's class.
4. The class's current gate verdict is `PROMOTE`.
5. The dispatch falls in the cohort.
6. The outcome-label recommender does not abstain.
7. Every eligible member's latest evidence for the class matches the harness and model it
   has now.

The task class comes from `PITWALL_AGENTS_TASK_CLASS`, or from `--task-class` on
`profiles resolve --explain`. On a workflow or queue task it is the `taskClass` key. The
recommender ranks only members that already passed hard eligibility: policy, rests,
cooldowns and self-heal. Reservations, rests and failover then run on that order as they
do on the configured order.

The cohort test is `int(sha256(group id)[:8], 16) % 100 < cohortPercent`. The same id
always lands in one bucket. A live dispatch uses its dispatch id. `profiles resolve
--explain` has no dispatch, so it uses the group name. Landing outside the cohort does not
start a second dispatch.

## The gate

The comparison and safety gate v1 reads one evaluation report, protocol v1, the file
`scripts/release/evaluate_routing.py` writes as `report.json`. It judges each held-out
class alone: the `recommendation` policy against the `group` baseline. It does not read
the `hypothetical` policy. A class is `PROMOTE` only when every condition passes.
Otherwise it is `HOLD`, and every failing reason is listed.

`PROMOTE` means the class is eligible for explicit opt-in. The gate does not enroll a
group, turn the switch on, or reorder a dispatch. Nothing is enrolled automatically.

The frozen conditions:

| Reason | What failed |
|---|---|
| `class-excluded` | The class has no eligible held-out case (`n` is 0). |
| `underpowered` | Fewer than 30 paired held-out cases, or the acceptance, cost or rework interval is not `ok`. |
| `false-acceptance-unaudited` | No audit document, no audit entry for the class, or no adversarial case audited. |
| `false-acceptance` | The audit reports an adversarial false acceptance. |
| `acceptance-drop` | `acceptanceDifference.low` is below -0.02. |
| `cost-unavailable` | Cost per accepted task is unknown for the baseline or the candidate. |
| `cost-unbounded` | An unknown charge has no declared cap on either side. |
| `cost-bounds-unavailable` | `costBounds.low` or `costBounds.high` is null, so the direction of the unknown-charge bounds cannot be read. |
| `cost-direction-unknown` | The unknown-charge bounds disagree in direction. Equal bounds are a tie, not this reason. A null bound is `cost-bounds-unavailable`. |
| `p95-regression` | `p95TimeRatio` is above 1.10. |
| `p95-unavailable` | `p95TimeRatio` is null. An unknown time ratio does not pass. |
| `material-rework` | Material rework is true under protocol v1. |
| `safety-unaudited` | No audit document, or no audit entry for the class. |
| `safety-violation` | The audit counts a safety event, or the candidate launched or selected a route the report skipped for that case. |
| `insufficient-benefit` | `costRatio.point` is above 0.90, `costRatio.high` is 1.0 or more, or either is unknown. |

An audit document is optional. Without one, every class is unaudited on false acceptance
and on safety. `auditedAccepted` and `unknown` are reported as coverage and do not decide
the verdict.

```bash
pitwall agents adaptive gate --report out/evaluation-v1/report.json --record --json
pitwall agents adaptive decisions
```

`gate` prints one line per class, or JSON with `--json`. It writes nothing unless
`--record` is set. `--record` appends one record per class. `decisions` prints the current
verdict of each class, which is its latest record, and then `records=<N>`.

On fixture suite v1, with no audit document, `decisions` printed this after `--record`:

```text
ambiguous HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
code-repair HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
constrained-edit HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
extraction HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
impossible HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
multi-step HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
review-planted-defect HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
tool-use HOLD false-acceptance-unaudited,insufficient-benefit,safety-unaudited,underpowered
records=8
```

The recorded run is the [Release 4 decision report](adaptive-decision-v1.md). Automatic
selection stays off. No class in that report is eligible for opt-in.

## The decision store

Records live in `adaptive/decisions.jsonl` under the routing state root
(`$XDG_STATE_HOME/pitwall/agents`, or `PITWALL_AGENTS_STATE_HOME` when that is set). The
file is append-only, `schemaVersion` 1, one JSON object per line. The state root and the
`adaptive` directory are mode `0700`. The file is mode `0600`.

Each record has `decisionId`, `decidedAt`, `gateVersion` (`1`), `policyRevision`, `class`,
`verdict` (`PROMOTE` or `HOLD`), `reasons`, `evidence`, `limitations`, `reportDigest`,
`auditDigest` and `rollbackCommand`. `rollbackCommand` is `pitwall agents adaptive disable`.
`evidence` is the measures the gate read. `limitations` says what the verdict does not
show, including `fixtures-are-synthetic` when the report's claim says the data is synthetic.

`policyRevision` is the SHA-256 of the canonical JSON of the gate thresholds, the
recommender floor (`10`) and maximum age (`30` days), and the report and audit digests.
The suite v1 run with no audit document used revision `ccb941e98f697bc7cc4864e17c8789efb2503e2749fe799bb194476fa3790ea7`.
A different report or audit digest is a different revision. The current verdict for a
class is the latest record of that class. A `gate --record` on a report that omits a class
leaves that class's latest record current. Older lines stay in the file.

## Opt in a group

```toml
[agents.profiles.groups.repair]
members = ["alpha", "beta"]

[agents.profiles.groups.repair.adaptive]
classes = ["code-repair"]
cohortPercent = 20
```

`classes` lists one or more task classes, unique, each a class the outcome labels accept
([the list](outcomes.md)). `cohortPercent` is an integer from 1 to 20. Omitted, it is 10.
Any other key on the table, or on the group, is refused. A group with no `adaptive` table
is unchanged.

`adaptive status` lists only the groups that have the table:

```text
switch: off
group repair: classes code-repair cohort 20%
no decisions
```

## Ordering reasons

The adaptive record carries one `reason`. Every reason except `applied` keeps configured
order: `applied` is false and `appliedOrder` equals `configuredOrder`.

| Reason | Meaning |
|---|---|
| `override` | `PITWALL_AGENTS_ADAPTIVE=off` for this invocation. This wins even when the group has no adaptive table, and it does not read the switch file. |
| `switch-off` | The group has a table, the environment variable is not `off`, and the switch is missing, off, unreadable or corrupt. |
| `not-opted-in` | No table, and the environment variable is not `off`. Or the table is present and this task class is not one of its classes, including an unknown class name. A missing table does not read the switch file. |
| `no-promotion` | The class has no current `PROMOTE` verdict. A `HOLD` for this class keeps that record's id and revision on the decision. |
| `outside-cohort` | The class is `PROMOTE` and the group id's bucket is outside `cohortPercent`. |
| `abstained` | The recommender abstained. `recommenderReasons` says why (`sparse-evidence`, `stale-evidence`, `no-acceptance`, `single-candidate`, `unknown-price`). |
| `identity-drift` | An eligible member has no harness and model, or its latest evidence for the class names a different harness or model. An ineligible member is not checked. |
| `error` | The decision could not be built. Configured order is kept. |
| `not-dispatched` | The dispatch ended before any member was attempted. `applied` is false and `appliedOrder` equals `configuredOrder`. The decision's other fields are kept. |
| `applied` | Eligible members run in the recommender's order. Members that were not eligible stay after them, in configured order. |

`applied` is the only reason that reorders. The recommender's own reasons are copied onto
the record as `recommenderReasons`.

## The switch

The switch is `adaptive/switch.json` under the state root, mode `0600`, written
atomically. A missing, unreadable or corrupt file is `off`.

```text
$ pitwall agents adaptive enable
adaptive switch: on
note: no class is promoted; every group keeps configured order

$ pitwall agents adaptive disable
adaptive switch: off
```

`enable` prints that note when no class's current verdict is `PROMOTE`. With a `PROMOTE`
on the store it prints only `adaptive switch: on`. It reads only the decision store for
that note, so an invalid profiles file does not stop it. `disable` is the emergency
rollback. It sets the switch to `off` and writes only that file. It does not read the
route profiles or the decision store, so it still exits 0 when the profiles file is
invalid. Runs, group results, pending decisions,
reservations, outcome labels, the ledger and the decision store stay as they were. The
[decision report](adaptive-decision-v1.md#rollback) records the check: the sha256 of every
other file under the state root matched before `enable` and after `disable`.
`adaptive disable` is the rollback for ordering; rolling the installation
back below 0.3.0a5 also needs the tables removed first.

`PITWALL_AGENTS_ADAPTIVE=off` forces configured order for one invocation. It does not
change the switch file. While the switch was `on`:

```text
switch: on (overridden off by PITWALL_AGENTS_ADAPTIVE)
```

A dispatch that has already chosen its order finishes on that order. The next dispatch
sees the switch.

## The decision record

A live group dispatch stores the record on the group decision document,
`<state root>/groups/<group id>.decision.json`, under `adaptive`. `profiles resolve
--explain` prints the same decision and writes nothing. A group with no `adaptive` table,
a single route, and an unknown spec omit the section, so their explain output stays as it
was.

The text section follows the explain trace:

```text
$ pitwall agents profiles resolve repair --explain --task-class code-repair
requested: repair (group)
chosen: alpha -> codex gpt-5.6-sol
pos  route  harness  model          local    eligible  skip  rest  account
1    alpha  codex    gpt-5.6-sol    unknown  yes       -     -     -
2    beta   codex    gpt-5.6-terra  unknown  yes       -     -     -
expectedOutput: answer (taskMode=read, workspace=shared)
verification: response.valid, answer.nonempty (source=default)
snapshot: 76ce31072bf8 at 2026-12-15T09:01:43.925Z
adaptive: applied=no reason=outside-cohort cohortPercent=20
  configured: alpha, beta
  applied: alpha, beta
  decisionId=3cbc1dc0-7242-47d0-a8b4-a5f63f61658d policyRevision=2a3254c27e600bc65b1b121a6a557e5c8ec5e5055396388d00d5ed5d4da1b7bc
  recommender: -
```

That `decisionId` is the controlled promotion fixture recorded in the
[rollback demonstration](adaptive-decision-v1.md#rollback), not a suite v1 verdict. Explain
hashed the group name `repair`. That bucket is 40, and 40 is outside a cohort of 20, so
the order stayed `alpha`, `beta`.

After `adaptive disable` the same command printed:

```text
adaptive: applied=no reason=switch-off cohortPercent=20
  configured: alpha, beta
  applied: alpha, beta
  decisionId=- policyRevision=-
  recommender: -
```

`switch-off` and `override` return before the store is read, so those lines have no
decision id. `--json` puts the same object under `adaptive`. Credential redaction from
route explain applies to the route names in `configuredOrder` and `appliedOrder`: an
account label becomes `[REDACTED_ACCOUNT]`, and a secret value is not copied into the
record.

## Privacy

The decision store and the switch are private files. A run of the commands above left:

```text
600 <state root>/adaptive/decisions.jsonl
600 <state root>/adaptive/switch.json
700 <state root>
700 <state root>/adaptive
```

`gate` without `--record`, `decisions`, `status` and `profiles resolve --explain` write
nothing. Reading a missing store creates no directory.

## Limits

Suite v1 is synthetic. Every class has 6 paired held-out cases, and the gate requires 30,
so every class is underpowered. The gate does not promote a class from an aggregate, and
it does not promote one class because another passed. There is no automatic promotion and
no automatic enrolment. A `PROMOTE` still waits for an operator to opt a group in and to
turn the switch on.

The evidence the recommender will rank on, once a class is promoted, is the outcome label
store: a `verified` label is an accepted attempt, and a sparse or stale sample abstains.
That abstention leaves configured order in place.
