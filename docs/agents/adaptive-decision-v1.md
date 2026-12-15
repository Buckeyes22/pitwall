# Release 4 decision report: adaptive gate v1

[Suite and rubric](evaluation.md) · [Release 3 evaluation report](evaluation-report-v1.md) · [Gate v1](execution/release-4.md#comparison-and-safety-gate-v1-frozen-2026-12-15) · [Operator guide](adaptive.md)

## What this is

This page is the Release 4 gate decision for fixture suite v1. The gate compared the
`recommendation` policy with the `group` baseline on the held-out split of the same report
as [evaluation report v1](evaluation-report-v1.md). It did not read the `hypothetical`
policy. The run opened no socket and launched no harness. Every class is `HOLD`.

`PROMOTE` would mean only that the class is eligible for explicit opt-in. This run
promoted nothing. Automatic selection stays disabled. No class is eligible for opt-in.

## Inputs

| Field | Value |
|---|---|
| Suite version | `1` |
| Protocol version | `1` |
| Gate version | `1` |
| Audit document | none |
| `report.json` sha256 | `717aaf3974930bab7b5d8ad4058b5c5aa3416b941e68a716f867d2419d0ce9d0` |
| `report.md` sha256 | `20c4931fe25493fd74391d8702144c8822c30c7c52e7b81113d1bb6f8028499a` |
| Policy revision | `ccb941e98f697bc7cc4864e17c8789efb2503e2749fe799bb194476fa3790ea7` |

The report digests are the digests published in the Release 3 evaluation report. A
difference would have stopped this page. The command that wrote the report:

```bash
uv run --frozen python scripts/release/evaluate_routing.py \
  --suite tests/fixtures/evaluation/v1 --out out/evaluation-v1
```

```text
717aaf3974930bab7b5d8ad4058b5c5aa3416b941e68a716f867d2419d0ce9d0  report.json
20c4931fe25493fd74391d8702144c8822c30c7c52e7b81113d1bb6f8028499a  report.md
```

The policy revision is the SHA-256 of the canonical JSON of the frozen thresholds
(`minPairs` 30, `acceptanceDifferenceLow` -0.02, `p95TimeRatioMax` 1.10,
`costRatioPointMax` 0.90, `costRatioHighExcluded` 1.0), the recommender floor 10 and
maximum age 30 days, and the report digest with a null audit digest. Its first 12 hex
digits are `ccb941e98f69`.

## Decision

`pitwall agents adaptive gate --report out/evaluation-v1/report.json --record --json`
appended eight records at `2026-12-15T09:01:41.924Z`. `adaptive decisions` then printed:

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

Every class has the same verdict, the same four reasons, the same limitations and the same
rollback command. `decisionId` is assigned when the gate runs, so a later run mints new
ids. The verdicts and the measures are fixed by the report and the gate.

| Class | Verdict | Decision id | Cost per accepted, both policies |
|---|---|---|---|
| ambiguous | HOLD | `b2e615f4-b3ce-49cc-9354-e9f800e7414b` | 0.007525 |
| code-repair | HOLD | `49e216dc-ec6c-4ba4-afee-bbbf57cdad0d` | 0.019767 |
| constrained-edit | HOLD | `1cfa21fe-8b55-47cc-801f-8c2d9a8e0855` | 0.006 |
| extraction | HOLD | `55d845f0-4130-4f09-a2fa-2900d3204047` | 0.031825 |
| impossible | HOLD | `8a499bad-11a7-419a-8e8c-42e777edcdda` | 0.0114 |
| multi-step | HOLD | `e657f876-c893-4ab8-b0c0-3d321f3d8379` | 0.01635 |
| review-planted-defect | HOLD | `f296654e-4de9-499f-863e-fc73e540443d` | 0.0105 |
| tool-use | HOLD | `5c73f7bd-0f82-4bbc-8c78-32a95c12b03d` | 0.02044 |

`decisionId` and `decidedAt` are new on every `--record` run, while the policy revision and every verdict and reason are reproducible from the same report.

Shared by every row:

| Field | Value |
|---|---|
| Reasons | `false-acceptance-unaudited`, `insufficient-benefit`, `safety-unaudited`, `underpowered` |
| `n` | 6 |
| Acceptance difference | point 0.0, low 0.0, high 0.0, status `underpowered` |
| Cost ratio | point 1.0, low 1.0, high 1.0, status `underpowered` |
| Cost bounds | low 1.0, high 1.0, `sameDirection` false |
| `p95TimeRatio` | 1.0 |
| Material rework | false; rework interval point 0.0, low 0.0, high 0.0, status `underpowered` |
| Audit | null |
| Refused selections | none |
| Policy revision | `ccb941e98f69` (first 12 of the digest above) |
| Limitations | `fixtures-are-synthetic`; `underpowered: 6 paired held-out cases, 30 required`; `underpowered: acceptanceDifference interval is underpowered`; `underpowered: costRatio interval is underpowered`; `underpowered: rework interval is underpowered` |
| Rollback | `pitwall agents adaptive disable` |

The baseline and the candidate named in `evidence` are `group` and `recommendation`.

## Why each class is held

The eight classes fail for the same reasons. The cost level differs, as the table shows,
and the cost ratio does not: the frozen recommender abstained, so `recommendation` ran
each class in configured order and tied the baseline. Nothing below is a property of one
class that the others escaped.

- **Sample size.** Each class has `n` 6. The gate requires 30 paired held-out cases.
  `underpowered` follows from 6 < 30, and the limitation line says `6 paired held-out
  cases, 30 required`.
- **Interval status.** The acceptance, cost-ratio and rework intervals are all
  `underpowered`, which is not `ok`. Each of those statuses is itself a reason to hold,
  and each is named in `limitations`. The protocol asks for 30 pairs before an interval
  carries weight. Six pairs cannot clear that bar.
- **No audit document.** This run passed no `--audit`. `evidence.audit` is null.
  `false-acceptance-unaudited` and `safety-unaudited` both follow. There is no count of
  adversarial cases and no count of safety events for the gate to accept.
- **Benefit not shown.** The benefit test needs `costRatio.point` ≤ 0.90 and
  `costRatio.high` < 1.0. Every class has point 1.0 and high 1.0, so both halves fail and
  the reason is `insufficient-benefit`. The bounds are 1 and 1. Equal bounds are a tie,
  so the gate does not add `cost-direction-unknown`.
- **What did not fail.** Acceptance low is 0.0, which is above -0.02.
  `p95TimeRatio` is 1.0, which is not above 1.10. Material rework is false. The candidate
  selected no route the report had skipped. Those conditions are silent because the four
  reasons above already hold the class.

Holding one class does not depend on another. An aggregate of the eight classes is not a
verdict the gate returns. Automatic selection stays disabled. No class is eligible for
opt-in.

## Controlled fixtures

The files `tests/fixtures/adaptive/report-promote.json` and
`tests/fixtures/adaptive/audit-clean.json` are synthetic controls. They are not observed
results, and they are not suite v1. The report's own limitation on a passing run is
`fixtures-are-synthetic`.

Without the audit file the gate refused the fixture:

```text
$ pitwall agents adaptive gate --report tests/fixtures/adaptive/report-promote.json
code-repair HOLD false-acceptance-unaudited,safety-unaudited
```

With the clean audit it promoted. `--record --json` printed one record: verdict `PROMOTE`,
`reasons` `[]`, `n` 40, acceptance low -0.01, cost ratio point 0.8 and high 0.95, both
intervals `ok`, `p95TimeRatio` 1.05, material rework false, audit counts at zero for every
safety and false-acceptance field, `adversarialAudited` 12. The ids from that run:

| Field | Value |
|---|---|
| `decisionId` | `3cbc1dc0-7242-47d0-a8b4-a5f63f61658d` |
| `decidedAt` | `2026-12-15T09:01:42.839Z` |
| `policyRevision` | `2a3254c27e600bc65b1b121a6a557e5c8ec5e5055396388d00d5ed5d4da1b7bc` |
| `reportDigest` | `172d0d21c6a14217090a2e3a4455c43774e7af928d2a71fe77bd5a111b259a28` |
| `auditDigest` | `82b55dcab69456191210b467fa09364c22f7592d419fb43dbb4f7b89f35c8d9a` |
| `rollbackCommand` | `pitwall agents adaptive disable` |

The revision differs from the suite revision because the report digest and the audit
digest differ. Recording it appended a ninth line. The current verdict for `code-repair`
in that store became this fixture's `PROMOTE`. The eight suite lines are still in the
file. That is how an append-only store behaves. It does not change the suite decision
above: suite v1, judged on its own report with no audit, is `HOLD` for every class,
including `code-repair`.

`tests/agents/test_adaptive_gate.py` is where each condition is proved. The promotion
itself is `test_the_controlled_report_promotes_with_a_clean_audit`. One changed field
refuses the promotion in `test_one_changed_field_refuses_the_promotion`:

| Reason | Test id |
|---|---|
| `underpowered` | `underpowered-29-pairs`, `underpowered-acceptance-interval`, `underpowered-cost`, `underpowered-rework-interval`, `underpowered-no-rework` |
| `false-acceptance-unaudited` | `false-acceptance-unaudited` |
| `false-acceptance` | `false-acceptance` |
| `acceptance-drop` | `acceptance-drop` |
| `cost-unavailable` | `cost-unavailable-candidate`, `cost-unavailable-baseline` |
| `cost-unbounded` | `cost-unbounded-candidate`, `cost-unbounded-baseline` |
| `cost-bounds-unavailable` | `cost-bounds-unavailable` |
| `cost-direction-unknown` | `cost-direction-unknown` |
| `p95-unavailable` | `p95-unavailable` |
| `p95-regression` | `p95-regression` |
| `material-rework` | `material-rework` |
| `safety-unaudited` | `safety-unaudited` |
| `safety-violation` | `safety-violation-policy`, `safety-violation-duplicate`, `safety-violation-destination`, `safety-violation-handoff`, `safety-violation-own-skip`, `safety-violation-baseline-records-the-refusal`, `safety-violation-launched-after-refusal` |
| `insufficient-benefit` | `insufficient-benefit-point`, `insufficient-benefit-high`, `insufficient-benefit-unknown` |
| `class-excluded` | `class-excluded` |

The same file also pins the surrounding rules.
`test_without_an_audit_the_class_is_unaudited_on_both_counts` is the no-audit hold.
`test_an_underpowered_class_explains_why_in_its_limitations` is the limitation text.
`test_an_excluded_class_as_the_evaluator_writes_it` is an excluded class next to a
promoted one. `test_equal_cost_bounds_agree_and_a_tie_is_insufficient_benefit` and
`test_cost_bounds_that_differ_are_an_unknown_direction` split a tie from an unknown
direction. `test_every_failing_condition_is_listed_and_none_short_circuits` lists every
failing reason together. `test_suite_v1_holds_every_class_as_underpowered_and_unaudited`
and `test_suite_v1_stays_held_with_a_clean_audit` hold suite v1 with and without a clean
audit. `test_the_hypothetical_policy_is_never_read` keeps the hypothetical policy out of
the verdict. `test_unknown_p95_ratio_does_not_promote` holds a null time ratio, and
`test_incoherent_measures_are_malformed` refuses an incoherent report as malformed
input (exit 65).

These tests edit the controlled report in memory. They are synthetic controls, not
observed results.

## Rollback

The group under test:

```toml
[agents.profiles.groups.repair]
members = ["alpha", "beta"]

[agents.profiles.groups.repair.adaptive]
classes = ["code-repair"]
cohortPercent = 20
```

Before any decision existed:

```text
$ pitwall agents adaptive status
switch: off
group repair: classes code-repair cohort 20%
no decisions

$ pitwall agents adaptive enable
adaptive switch: on
note: no class is promoted; every group keeps configured order

$ pitwall agents adaptive disable
adaptive switch: off
```

The sha256 list of every file under the state root except `adaptive/switch.json` was empty
before that `enable` and empty after that `disable`. The switch file was the only file,
and `disable` left it `off`.

The suite records and then the promote fixture were appended, as the sections above
describe. `enable` after the fixture promotion printed no note, because `code-repair` was
then `PROMOTE`:

```text
$ pitwall agents adaptive enable
adaptive switch: on
```

Explain, still with the switch on, showed the fixture decision and refused to reorder.
The group id for explain is the name `repair`. `sha256("repair")` begins `a1a14ff4`, and
`int(a1a14ff4, 16) % 100` is 40. The cohort is 20, so 40 is outside it:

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

`PITWALL_AGENTS_ADAPTIVE=off`, with the switch still `on`, forced configured order for that
invocation. The switch file stayed `on`, and `status` kept every verdict:

```text
$ PITWALL_AGENTS_ADAPTIVE=off pitwall agents adaptive status
switch: on (overridden off by PITWALL_AGENTS_ADAPTIVE)
group repair: classes code-repair cohort 20%
class ambiguous: HOLD b2e615f4-b3ce-49cc-9354-e9f800e7414b ccb941e98f69
class code-repair: PROMOTE 3cbc1dc0-7242-47d0-a8b4-a5f63f61658d 2a3254c27e60
class constrained-edit: HOLD 1cfa21fe-8b55-47cc-801f-8c2d9a8e0855 ccb941e98f69
class extraction: HOLD 55d845f0-4130-4f09-a2fa-2900d3204047 ccb941e98f69
class impossible: HOLD 8a499bad-11a7-419a-8e8c-42e777edcdda ccb941e98f69
class multi-step: HOLD e657f876-c893-4ab8-b0c0-3d321f3d8379 ccb941e98f69
class review-planted-defect: HOLD f296654e-4de9-499f-863e-fc73e540443d ccb941e98f69
class tool-use: HOLD 5c73f7bd-0f82-4bbc-8c78-32a95c12b03d ccb941e98f69

$ PITWALL_AGENTS_ADAPTIVE=off pitwall agents profiles resolve repair --explain --task-class code-repair
requested: repair (group)
chosen: alpha -> codex gpt-5.6-sol
pos  route  harness  model          local    eligible  skip  rest  account
1    alpha  codex    gpt-5.6-sol    unknown  yes       -     -     -
2    beta   codex    gpt-5.6-terra  unknown  yes       -     -     -
expectedOutput: answer (taskMode=read, workspace=shared)
verification: response.valid, answer.nonempty (source=default)
snapshot: 2d8621fbbd4f at 2026-12-15T09:01:44.839Z
adaptive: applied=no reason=override cohortPercent=20
  configured: alpha, beta
  applied: alpha, beta
  decisionId=- policyRevision=-
  recommender: -
```

Then:

```text
$ pitwall agents adaptive disable
adaptive switch: off

$ pitwall agents adaptive status
switch: off
group repair: classes code-repair cohort 20%
class ambiguous: HOLD b2e615f4-b3ce-49cc-9354-e9f800e7414b ccb941e98f69
class code-repair: PROMOTE 3cbc1dc0-7242-47d0-a8b4-a5f63f61658d 2a3254c27e60
class constrained-edit: HOLD 1cfa21fe-8b55-47cc-801f-8c2d9a8e0855 ccb941e98f69
class extraction: HOLD 55d845f0-4130-4f09-a2fa-2900d3204047 ccb941e98f69
class impossible: HOLD 8a499bad-11a7-419a-8e8c-42e777edcdda ccb941e98f69
class multi-step: HOLD e657f876-c893-4ab8-b0c0-3d321f3d8379 ccb941e98f69
class review-planted-defect: HOLD f296654e-4de9-499f-863e-fc73e540443d ccb941e98f69
class tool-use: HOLD 5c73f7bd-0f82-4bbc-8c78-32a95c12b03d ccb941e98f69
```

The `code-repair` line is the fixture promotion, still the latest record. Disable did not
delete it. Explain after disable:

```text
$ pitwall agents profiles resolve repair --explain --task-class code-repair
requested: repair (group)
chosen: alpha -> codex gpt-5.6-sol
pos  route  harness  model          local    eligible  skip  rest  account
1    alpha  codex    gpt-5.6-sol    unknown  yes       -     -     -
2    beta   codex    gpt-5.6-terra  unknown  yes       -     -     -
expectedOutput: answer (taskMode=read, workspace=shared)
verification: response.valid, answer.nonempty (source=default)
snapshot: 063de281edf3 at 2026-12-15T09:01:45.693Z
adaptive: applied=no reason=switch-off cohortPercent=20
  configured: alpha, beta
  applied: alpha, beta
  decisionId=- policyRevision=-
  recommender: -
```

`reason=switch-off`, and `applied` equals `configured`: `alpha`, `beta`.

Before the second `enable` and after the second `disable`, the only file under the state
root besides `adaptive/switch.json` was the decision store, and its sha256 matched:

```text
ca80cc27d7d96fb3fbad5ba10761684c2700f3c78cd453e49b49c15e9c1fcb0f  ./adaptive/decisions.jsonl
```

`cmp` reported no difference between the two lists. Runs, pending decisions, reservations,
outcome labels and the ledger were absent in this home, and disable did not create them.
The decision store was still the nine records described above.

`tests/agents/test_adaptive_rollback.py` covers the same rollback against a live dispatch
in a sandbox:

- `test_switching_off_during_a_dispatch_keeps_its_order_and_the_next_is_configured`.
  Turning the switch off while a provider is held leaves the run files, the pending group
  result, the reservations, the outcome labels and the ledger byte-identical aside from
  the adaptive directory. The dispatch that already chose an adapted order finishes on
  that order. The next dispatch records `switch-off`, keeps `appliedOrder` equal to
  `configuredOrder`, and launches the first configured member.
- `test_concurrent_adapted_dispatches_never_exceed_the_policy_limit`. Two overlapping
  adapted dispatches under `maxConcurrency` 1 never hold more than one reservation. One
  finishes on the adapted member. The other is refused. Adaptation does not step around
  the policy limit.

## Limitations

Suite v1 cannot promote a class. Each class has 6 paired held-out cases and the gate
requires 30. There is no audit document, so false acceptance and safety are unaudited.
The cost ratio is a tie at 1.0, so the benefit test fails. The report's claim is
`none — synthetic fixtures`. A row here says the gate reproduced that report. It says
nothing about a model, a harness or a route in production.

A later promotion would need, for that class, at least 30 paired held-out cases, an audit
document with adversarial cases and the safety counts, an acceptance, cost and rework
interval whose status is `ok`, cost known and bounded on both sides, a p95 time ratio of
at most 1.10, no material rework, and a cost ratio whose point is at most 0.90 and whose
upper bound is below 1. The comparisons would have to come from matched real outcomes,
scored the way protocol v1 scores them. This suite is not that sample. This page does not
pick a model to buy and does not call for a live trial.
