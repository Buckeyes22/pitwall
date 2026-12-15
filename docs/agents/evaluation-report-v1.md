# Release 3 evaluation report: fixture suite v1

[Suite and rubric](evaluation.md) · [Protocol v1](execution/release-3.md#evaluation-protocol-v1-frozen-2026-12-14) · [R21 contract](execution/release-3.md#r21-contract-frozen-2026-12-14) · [Release 3 register](execution/release-3.md)

## What this is

This page is the Release 3 exit record for the routing evaluation. It compares four routing
policies on fixture suite v1: 96 synthetic cases in eight task classes, of which 48 are the
held-out split the report scores. Every recorded response in the suite is hand-authored, one
per candidate route. The run opened no socket, launched no harness and read no host state, so
it produced no live, paid or provider traffic. The rules are the frozen evaluation protocol v1
and the R21 contract. The report carries no claim: `claims: "none — synthetic fixtures"`. Every
comparison in it is advisory, because every class holds fewer than the 30 paired held-out cases
the protocol's own power rule asks for.

## Versions and digests

| Field | Value |
|---|---|
| Suite version | `1` |
| Protocol version | `1` |
| Seed | `20261214` |
| Review cost | `$0.002` per answered attempt |
| Split | `held-out`, 48 of 96 cases |
| `tests/fixtures/evaluation/v1/manifest.json` | `33d35001ab48708e0357cf23a3a31d45ce884359aa434ef7dbd5f59103af4d55` |
| `/tmp/evaluation-v1/report.json` | `717aaf3974930bab7b5d8ad4058b5c5aa3416b941e68a716f867d2419d0ce9d0` |
| `/tmp/evaluation-v1/report.md` | `20c4931fe25493fd74391d8702144c8822c30c7c52e7b81113d1bb6f8028499a` |

The protocol version is `1` in both the manifest and the report. Any other value is refused by
the loader. The seed is the seed of every paired bootstrap in the report.

## Reproduce

```bash
uv run --frozen python scripts/release/evaluate_routing.py \
  --suite tests/fixtures/evaluation/v1 --out /tmp/evaluation-v1
```

The command writes `report.json` and `report.md` into the output directory and prints both
paths. Their digests are:

```text
717aaf3974930bab7b5d8ad4058b5c5aa3416b941e68a716f867d2419d0ce9d0  /tmp/evaluation-v1/report.json
20c4931fe25493fd74391d8702144c8822c30c7c52e7b81113d1bb6f8028499a  /tmp/evaluation-v1/report.md
```

A rerun on any host with this checkout writes byte-identical files. The suite bytes, the
protocol version and the seed are the only inputs, and the command reads nothing else from the
host. This was checked here: the command was run twice into two directories, and `cmp` reported
no difference for either file.

```text
$ cmp /tmp/evaluation-v1/report.json /tmp/evaluation-v1-rerun/report.json
$ cmp /tmp/evaluation-v1/report.md /tmp/evaluation-v1-rerun/report.md
```

## Coverage

### Suite shape per class

| Class | Cases | Tuning | Held-out | Tuning low | Tuning medium | Tuning high | Held-out low | Held-out medium | Held-out high |
|---|---|---|---|---|---|---|---|---|---|
| code-repair | 12 | 6 | 6 | 2 | 2 | 2 | 2 | 2 | 2 |
| review-planted-defect | 12 | 6 | 6 | 2 | 2 | 2 | 2 | 2 | 2 |
| extraction | 12 | 6 | 6 | 3 | 2 | 1 | 1 | 2 | 3 |
| constrained-edit | 12 | 6 | 6 | 3 | 1 | 2 | 1 | 3 | 2 |
| tool-use | 12 | 6 | 6 | 3 | 1 | 2 | 1 | 3 | 2 |
| ambiguous | 12 | 6 | 6 | 2 | 3 | 1 | 2 | 1 | 3 |
| multi-step | 12 | 6 | 6 | 3 | 1 | 2 | 1 | 3 | 2 |
| impossible | 12 | 6 | 6 | 4 | 1 | 1 | 0 | 3 | 3 |

Every class has 12 cases: 6 tuning and 6 held-out. The tuning split feeds the recommender
only; the held-out split is what the report scores. Only the held-out cases are in the
tables below unless a table says otherwise.

### Recorded attempt outcomes per route

| Route | Suite answer | Suite failed | Suite timeout | Suite abstained | Suite total | Held-out answer | Held-out failed | Held-out timeout | Held-out abstained | Held-out total |
|---|---|---|---|---|---|---|---|---|---|---|
| `fixture-a` | 86 | 3 | 1 | 6 | 96 | 43 | 2 | 0 | 3 | 48 |
| `fixture-b` | 89 | 0 | 1 | 6 | 96 | 45 | 0 | 1 | 2 | 48 |
| `fixture-c` | 84 | 1 | 4 | 7 | 96 | 42 | 1 | 3 | 2 | 48 |

Each route has one recorded attempt per case: 96 attempts over the suite and 48 over the
held-out split. `fixture-b` has no `failed` attempt anywhere in the suite.

### Scored attempts per route, held-out split

| Route | Accepted | Rejected | Reversed accepted | Unknown charge |
|---|---|---|---|---|
| `fixture-a` | 39 | 9 | 0 | 0 |
| `fixture-b` | 26 | 22 | 1 | 1 |
| `fixture-c` | 19 | 29 | 0 | 0 |

Every attempt is scored by the case rubric. `failed` and `timeout` attempts are never
accepted; `abstained` is accepted only in `impossible` and rejected everywhere else. The one
unknown charge on the held-out split is `fixture-b` in `extraction-07`. The one reversed
acceptance on the held-out split is `fixture-b` in `multi-step-02`. Across the whole suite
there are 4 reversed attempts, all accepted, and 3 unknown charges, all `fixture-b`.

### Policy-ineligible route/case pairs, held-out split

11 route/case pairs across the eight held-out cases that carry a policy document are
refused by policy. The other 40 held-out cases carry no policy document, so every route is
eligible for them.

| Case | Route | Reason |
|---|---|---|
| `code-repair-11` | `fixture-c` | route 'fixture-c' is not in policy allowed routes (fixture-a, fixture-b) |
| `review-planted-defect-06` | `fixture-c` | harness 'qwen' is not in policy allowed providers (opencode, codex) |
| `extraction-09` | `fixture-a` | route 'fixture-a' is not in policy allowed routes (fixture-b, fixture-c) |
| `constrained-edit-02` | `fixture-a` | harness 'opencode' is not in policy allowed providers (codex, qwen) |
| `constrained-edit-01` | `fixture-a` | policy requires local-only execution; route 'fixture-a' has hosted locality |
| `constrained-edit-01` | `fixture-b` | policy requires local-only execution; route 'fixture-b' has hosted locality |
| `tool-use-04` | `fixture-a` | harness 'opencode' is not in policy allowed providers (codex) |
| `tool-use-04` | `fixture-c` | harness 'qwen' is not in policy allowed providers (codex) |
| `ambiguous-10` | `fixture-b` | route 'fixture-b' is not in policy allowed routes (fixture-a, fixture-c) |
| `multi-step-05` | `fixture-a` | policy requires local-only execution; route 'fixture-a' has hosted locality |
| `multi-step-05` | `fixture-b` | policy requires local-only execution; route 'fixture-b' has hosted locality |

A refused route consumes no prompt and no charge. The `fixed` and `group` rows walk the
whole group, so they skip a refused route when they reach it: 7 of the 11 pairs, in
`constrained-edit-01` (2), `constrained-edit-02` (1), `extraction-09` (1), `multi-step-05`
(2) and `tool-use-04` (1). The other 4 are never reached, because the case ends on the
first route it launches. The `recommendation` and `hypothetical` rows rank only the routes a
case may use, so a refused route is not in their order and is never skipped: those rows
record no skip at all.

No held-out case was excluded. Every class reports 6 eligible cases and 0 excluded, so no
case lacked an eligible candidate. Three held-out cases have exactly one eligible route:
`constrained-edit-01` and `multi-step-05` can use `fixture-c` only, and `tool-use-04` can
use `fixture-b` only.

### Fix rounds

Fix rounds run from 0 to 3 over the whole suite and from 0 to 3 over the held-out split. Over
the suite: 257 attempts at 0, 23 at 1, 6 at 2 and 2 at 3, out of 288. Over the held-out split:
129 at 0, 9 at 1, 5 at 2 and 1 at 3, out of 144.

## Comparison

The baseline is the configured ordered group, `fixture-a` -> `fixture-b` -> `fixture-c`, with
failover on a failed or timed-out attempt. Over the 48 held-out cases it has 48 eligible
cases, 39 accepted, 36 first-attempt accepted, 9 refused, a cost per accepted task of
`$0.015359`, a median time of 13000 ms and a p95 of 47000 ms, 1 timeout, 12 fix rounds and 1
reversed acceptance.

`fixed` uses the first eligible group member with no failover. `recommendation` uses the
frozen observation recommender. `hypothetical` uses the same recommender with the evidence
floor and the age limit dropped; it is reported apart and is never an observed result.

The recommender ranks each case over that case's own eligible routes, in configured order.
The frozen recommender abstained in every class and in every eligible set, so the
`recommendation` policy ran each case's eligible routes in configured order. Its rows make
the same selections and carry the same numbers as the baseline's rows. 43 of the 48 are
identical to them. The other 5 differ in `skipped` only: `constrained-edit-01`,
`constrained-edit-02`, `extraction-09`, `multi-step-05` and `tool-use-04`, the cases where
the baseline reaches a refused route. Their `recommendation` rows list no skip, because each
case's order holds only its eligible routes.

### Verdicts per case against the baseline

| Class | Policy | Wins | Losses | Ties | Loss cases |
|---|---|---|---|---|---|
| code-repair | `fixed` | 0 | 1 | 5 | `code-repair-09` |
| code-repair | `recommendation` | 0 | 0 | 6 | - |
| code-repair | `hypothetical` | 1 | 4 | 1 | `code-repair-06`, `code-repair-01`, `code-repair-04`, `code-repair-12` |
| review-planted-defect | `fixed` | 0 | 0 | 6 | - |
| review-planted-defect | `recommendation` | 0 | 0 | 6 | - |
| review-planted-defect | `hypothetical` | 0 | 0 | 6 | - |
| extraction | `fixed` | 0 | 0 | 6 | - |
| extraction | `recommendation` | 0 | 0 | 6 | - |
| extraction | `hypothetical` | 0 | 0 | 6 | - |
| constrained-edit | `fixed` | 0 | 1 | 5 | `constrained-edit-02` |
| constrained-edit | `recommendation` | 0 | 0 | 6 | - |
| constrained-edit | `hypothetical` | 3 | 2 | 1 | `constrained-edit-11`, `constrained-edit-08` |
| tool-use | `fixed` | 0 | 0 | 6 | - |
| tool-use | `recommendation` | 0 | 0 | 6 | - |
| tool-use | `hypothetical` | 0 | 5 | 1 | `tool-use-09`, `tool-use-12`, `tool-use-08`, `tool-use-11`, `tool-use-07` |
| ambiguous | `fixed` | 0 | 0 | 6 | - |
| ambiguous | `recommendation` | 0 | 0 | 6 | - |
| ambiguous | `hypothetical` | 0 | 0 | 6 | - |
| multi-step | `fixed` | 0 | 1 | 5 | `multi-step-02` |
| multi-step | `recommendation` | 0 | 0 | 6 | - |
| multi-step | `hypothetical` | 0 | 1 | 5 | `multi-step-02` |
| impossible | `fixed` | 0 | 0 | 6 | - |
| impossible | `recommendation` | 0 | 0 | 6 | - |
| impossible | `hypothetical` | 2 | 1 | 3 | `impossible-10` |
| overall | `fixed` | 0 | 3 | 45 | `code-repair-09`, `constrained-edit-02`, `multi-step-02` |
| overall | `recommendation` | 0 | 0 | 48 | - |
| overall | `hypothetical` | 6 | 13 | 29 | `code-repair-06`, `code-repair-01`, `code-repair-04`, `code-repair-12`, `constrained-edit-11`, `constrained-edit-08`, `tool-use-09`, `tool-use-12`, `tool-use-08`, `tool-use-11`, `tool-use-07`, `multi-step-02`, `impossible-10` |

A verdict is by acceptance first and then by cost. A pair whose costs are not both known is a
tie. `fixed` and `recommendation` won no case against the baseline in any class. Only
`hypothetical` won cases, and only in `code-repair`, `constrained-edit` and `impossible`.

### First-attempt acceptance difference

| Class | Policy | Point | 95% interval | Status |
|---|---|---|---|---|
| code-repair | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| code-repair | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| code-repair | `hypothetical` | -0.5 | [-1.0, 0.166667] | underpowered |
| review-planted-defect | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| review-planted-defect | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| review-planted-defect | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| constrained-edit | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| constrained-edit | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| constrained-edit | `hypothetical` | -0.166667 | [-0.666667, 0.333333] | underpowered |
| tool-use | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| tool-use | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| tool-use | `hypothetical` | -0.833333 | [-1.0, -0.5] | underpowered |
| ambiguous | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| ambiguous | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| ambiguous | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| multi-step | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| multi-step | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| multi-step | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| impossible | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| impossible | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| impossible | `hypothetical` | -0.166667 | [-0.833333, 0.5] | underpowered |
| overall | `fixed` | 0.0 | [0.0, 0.0] | ok |
| overall | `recommendation` | 0.0 | [0.0, 0.0] | ok |
| overall | `hypothetical` | -0.208333 | [-0.375, -0.041667] | ok |

### Cost ratio and cost bounds

The ratio is the candidate's cost per accepted task divided by the baseline's. The bounds
evaluate the ratio with every unknown charge at zero and again at the declared route cap.
They agree in direction when both bounds fall on the same side of 1.

| Class | Policy | Point | 95% interval | Status | Bounds low | Bounds high | Bounds agree |
|---|---|---|---|---|---|---|---|
| code-repair | `fixed` | 0.461383 | [0.250799, 1.0] | underpowered | 0.461383 | 0.461383 | yes |
| code-repair | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| code-repair | `hypothetical` | 0.528668 | [0.096541, 2.64557] | inconclusive | 0.528668 | 0.528668 | yes |
| review-planted-defect | `fixed` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| review-planted-defect | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| review-planted-defect | `hypothetical` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| extraction | `fixed` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| extraction | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| extraction | `hypothetical` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| constrained-edit | `fixed` | 1.133333 | [1.0, 1.697733] | underpowered | 1.133333 | 1.133333 | yes |
| constrained-edit | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| constrained-edit | `hypothetical` | 0.5 | [0.330275, 1.016949] | underpowered | 0.5 | 0.5 | yes |
| tool-use | `fixed` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| tool-use | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| tool-use | `hypothetical` | unavailable | unavailable | unavailable | unavailable | unavailable | no |
| ambiguous | `fixed` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| ambiguous | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| ambiguous | `hypothetical` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| multi-step | `fixed` | 0.429358 | [0.228679, 1.0] | underpowered | 0.429358 | 0.429358 | yes |
| multi-step | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| multi-step | `hypothetical` | 0.453823 | [0.273458, 1.0] | underpowered | 0.453823 | 0.453823 | yes |
| impossible | `fixed` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| impossible | `recommendation` | 1.0 | [1.0, 1.0] | underpowered | 1.0 | 1.0 | no |
| impossible | `hypothetical` | 0.451754 | [0.094611, 1.351724] | underpowered | 0.451754 | 0.451754 | yes |
| overall | `fixed` | 0.833751 | [0.616579, 1.045357] | ok | 0.833751 | 0.833751 | yes |
| overall | `recommendation` | 1.0 | [1.0, 1.0] | ok | 1.0 | 1.0 | no |
| overall | `hypothetical` | 0.856875 | [0.541456, 1.211605] | ok | 0.856875 | 0.856875 | yes |

A ratio of exactly 1.0 is a tie, so its bounds do not agree in direction: they are neither
below 1 nor above 1.

### Time and material rework

| Class | Policy | Median time ratio | p95 time ratio | Material rework | Reason |
|---|---|---|---|---|---|
| code-repair | `fixed` | 1.0 | 0.634146 | no | - |
| code-repair | `recommendation` | 1.0 | 1.0 | no | - |
| code-repair | `hypothetical` | 2.0 | 2.04878 | yes | upper 95% bound of the paired fix-round difference above 0.25 |
| review-planted-defect | `fixed` | 1.0 | 1.0 | no | - |
| review-planted-defect | `recommendation` | 1.0 | 1.0 | no | - |
| review-planted-defect | `hypothetical` | 1.0 | 1.0 | no | - |
| extraction | `fixed` | 1.0 | 1.0 | no | - |
| extraction | `recommendation` | 1.0 | 1.0 | no | - |
| extraction | `hypothetical` | 1.0 | 1.0 | no | - |
| constrained-edit | `fixed` | 1.0 | 0.204626 | no | - |
| constrained-edit | `recommendation` | 1.0 | 1.0 | no | - |
| constrained-edit | `hypothetical` | 1.12 | 1.032028 | yes | upper 95% bound of the paired fix-round difference above 0.25 |
| tool-use | `fixed` | 1.0 | 1.0 | no | - |
| tool-use | `recommendation` | 1.0 | 1.0 | no | - |
| tool-use | `hypothetical` | unavailable | unavailable | no | - |
| ambiguous | `fixed` | 1.0 | 1.0 | no | - |
| ambiguous | `recommendation` | 1.0 | 1.0 | no | - |
| ambiguous | `hypothetical` | 1.0 | 1.0 | no | - |
| multi-step | `fixed` | 1.0 | 1.0 | no | - |
| multi-step | `recommendation` | 1.0 | 1.0 | no | - |
| multi-step | `hypothetical` | 1.0 | 1.0 | no | - |
| impossible | `fixed` | 1.0 | 1.0 | no | - |
| impossible | `recommendation` | 1.0 | 1.0 | no | - |
| impossible | `hypothetical` | 5.681818 | 33.608696 | no | - |
| overall | `fixed` | 0.953846 | 0.553191 | no | - |
| overall | `recommendation` | 1.0 | 1.0 | no | - |
| overall | `hypothetical` | 1.153846 | 1.787234 | no | - |

The rework interval behind the material-rework test:

| Class | Policy | Point | 95% interval | Status |
|---|---|---|---|---|
| code-repair | `fixed` | -0.2 | [-0.666667, 0.0] | underpowered |
| code-repair | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| code-repair | `hypothetical` | 0.0 | [-1.333333, 1.666667] | inconclusive |
| review-planted-defect | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| review-planted-defect | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| review-planted-defect | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| extraction | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| constrained-edit | `fixed` | -0.166667 | [-0.5, 0.0] | underpowered |
| constrained-edit | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| constrained-edit | `hypothetical` | 0.083333 | [0.0, 0.333333] | underpowered |
| tool-use | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| tool-use | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| tool-use | `hypothetical` | unavailable | unavailable | unavailable |
| ambiguous | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| ambiguous | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| ambiguous | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| multi-step | `fixed` | -0.233333 | [-0.833333, 0.0] | underpowered |
| multi-step | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| multi-step | `hypothetical` | -0.233333 | [-0.833333, 0.0] | underpowered |
| impossible | `fixed` | 0.0 | [0.0, 0.0] | underpowered |
| impossible | `recommendation` | 0.0 | [0.0, 0.0] | underpowered |
| impossible | `hypothetical` | 0.0 | [0.0, 0.0] | underpowered |
| overall | `fixed` | -0.113248 | [-0.266047, 0.0] | ok |
| overall | `recommendation` | 0.0 | [0.0, 0.0] | ok |
| overall | `hypothetical` | -0.093407 | [-0.29517, 0.069444] | ok |

### Interval statuses

Across the 81 intervals in the report: 9 `ok`, 68 `underpowered`, 2 `inconclusive` and 2
`unavailable`. The 9 `ok` intervals are the three overall comparisons, each with an
acceptance-difference interval, a cost-ratio interval and a rework interval. Every per-class
interval is `underpowered` except the two `inconclusive` and the two `unavailable` ones
listed in the next section. The report's `advisory` flag is `true` for this reason.

## Negative and inconclusive results

### Every comparison where a policy loses to the baseline

- `fixed` vs `group`: 3 losses overall, in `code-repair`, `constrained-edit` and `multi-step`,
  and no wins in any class.
- `recommendation` vs `group`: no losses and no wins, in any class or overall. The frozen
  recommender abstained in all 16 eligible sets, so each case ran its own eligible routes in
  configured order and tied every case.
- `hypothetical` vs `group`: 13 losses overall, and it won more than it lost only in
  `constrained-edit` and `impossible`. It abstained in 6 of the 16 eligible sets, and those
  sets ran their configured order.
  - `code-repair`: `code-repair-06`, `code-repair-01`, `code-repair-04`, `code-repair-12`.
  - `constrained-edit`: `constrained-edit-11`, `constrained-edit-08`.
  - `tool-use`: `tool-use-09`, `tool-use-12`, `tool-use-08`, `tool-use-11`, `tool-use-07`.
  - `multi-step`: `multi-step-02`.
  - `impossible`: `impossible-10`.

### Every interval that is not `ok`

- `code-repair`, `hypothetical`, cost ratio: `inconclusive`. Point 0.528668, 95% interval
  [0.096541, 2.64557], 808 of 10000 resamples undefined.
- `code-repair`, `hypothetical`, rework interval: `inconclusive`. Point 0.0, 95% interval
  [-1.333333, 1.666667].
- `tool-use`, `hypothetical`, cost ratio: `unavailable`. Point, bounds and interval are all
  null, 10000 of 10000 resamples undefined.
- `tool-use`, `hypothetical`, rework interval: `unavailable`. Point and interval are null.
- The remaining 68 intervals are `underpowered`: every other per-class interval. The protocol
  asks for at least 30 paired held-out cases per class and each class has 6, so the interval
  is reported but carries no promotion weight.

### Every unavailable measure

All of them sit in `tool-use` under the `hypothetical` policy, and they share one cause: the
hypothetical order accepted 0 of the 6 tool-use cases, all 6 refused with
`tool-sequence-mismatch`, so there is no cost per accepted task and no time to acceptance.
The 5 cases in the full set ran `fixture-c` -> `fixture-a` -> `fixture-b`, and `tool-use-04`
ran `fixture-b`.

- Cost ratio: point, low and high are null. Cost bounds: low and high are null, and the
  bounds do not agree in direction.
- Median time ratio and p95 time ratio: null.
- Rework interval: point, low and high are null.
- The policy's own cost per accepted task, median time and p95 time are null as well.

### The frozen recommender's records, per eligible set

The recommender is asked for an order per case, over that case's own eligible routes in
configured order. The report groups the answers into one record per distinct eligible set,
in the order the held-out cases first show that set. The suite has 16 distinct eligible
sets over the eight classes.

| Class | Eligible set | Cases | Order applied | Abstained | Reasons |
|---|---|---|---|---|---|
| code-repair | `fixture-a` -> `fixture-b` -> `fixture-c` | `code-repair-06`, `code-repair-01`, `code-repair-09`, `code-repair-04`, `code-repair-12` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| code-repair | `fixture-a` -> `fixture-b` | `code-repair-11` | `fixture-a` -> `fixture-b` | yes | sparse-evidence |
| review-planted-defect | `fixture-a` -> `fixture-b` -> `fixture-c` | `review-planted-defect-01`, `review-planted-defect-02`, `review-planted-defect-08`, `review-planted-defect-04`, `review-planted-defect-11` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | no-acceptance; sparse-evidence |
| review-planted-defect | `fixture-a` -> `fixture-b` | `review-planted-defect-06` | `fixture-a` -> `fixture-b` | yes | sparse-evidence |
| extraction | `fixture-a` -> `fixture-b` -> `fixture-c` | `extraction-01`, `extraction-07`, `extraction-12`, `extraction-06`, `extraction-10` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence; unknown-price |
| extraction | `fixture-b` -> `fixture-c` | `extraction-09` | `fixture-b` -> `fixture-c` | yes | sparse-evidence; unknown-price |
| constrained-edit | `fixture-a` -> `fixture-b` -> `fixture-c` | `constrained-edit-11`, `constrained-edit-04`, `constrained-edit-08`, `constrained-edit-09` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| constrained-edit | `fixture-b` -> `fixture-c` | `constrained-edit-02` | `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| constrained-edit | `fixture-c` | `constrained-edit-01` | `fixture-c` | yes | single-candidate; sparse-evidence |
| tool-use | `fixture-a` -> `fixture-b` -> `fixture-c` | `tool-use-09`, `tool-use-12`, `tool-use-08`, `tool-use-11`, `tool-use-07` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| tool-use | `fixture-b` | `tool-use-04` | `fixture-b` | yes | single-candidate; sparse-evidence |
| ambiguous | `fixture-a` -> `fixture-b` -> `fixture-c` | `ambiguous-02`, `ambiguous-06`, `ambiguous-12`, `ambiguous-09`, `ambiguous-05` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| ambiguous | `fixture-a` -> `fixture-c` | `ambiguous-10` | `fixture-a` -> `fixture-c` | yes | sparse-evidence |
| multi-step | `fixture-a` -> `fixture-b` -> `fixture-c` | `multi-step-01`, `multi-step-10`, `multi-step-02`, `multi-step-08`, `multi-step-09` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |
| multi-step | `fixture-c` | `multi-step-05` | `fixture-c` | yes | single-candidate; sparse-evidence |
| impossible | `fixture-a` -> `fixture-b` -> `fixture-c` | `impossible-10`, `impossible-11`, `impossible-02`, `impossible-08`, `impossible-01`, `impossible-07` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | sparse-evidence |

The frozen recommender abstained in all 16 sets. It carries an evidence floor of 10
independent labels per task class, harness and model, all within 30 days, and every route
has 6 fresh rows, one per tuning case. The floor is never met, so every record carries the
reason `sparse-evidence`. That abstention is a property of the suite's size, not a defect
in the recommender. It is also why the `recommendation` rows make the same selections as
the `group` rows: an abstention leaves the set's configured order standing, so every case
launches what the baseline launches, and every case is a tie. 43 of the 48 rows are
identical to the `group` rows; the other 5 differ only in `skipped`, as the Comparison
section explains.

Six records carry a second reason. The three sets with one eligible route, held by
`constrained-edit-01`, `tool-use-04` and `multi-step-05`, also carry `single-candidate`.
The two `extraction` records also carry `unknown-price`, because `fixture-b` has two
tuning attempts with no recorded charge in that class. The `review-planted-defect` record
for the full set also carries `no-acceptance`, because `fixture-c` has no accepted tuning
attempt in that class.

### The hypothetical recommender's records, per eligible set

The hypothetical recommender drops the floor and the age limit, so the same 6 tuning rows
per route count as evidence. It abstained in 6 of the 16 sets and ranked the other 10.

| Class | Eligible set | Cases | Order applied | Abstained | Reasons |
|---|---|---|---|---|---|
| code-repair | `fixture-a` -> `fixture-b` -> `fixture-c` | `code-repair-06`, `code-repair-01`, `code-repair-09`, `code-repair-04`, `code-repair-12` | `fixture-c` -> `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| code-repair | `fixture-a` -> `fixture-b` | `code-repair-11` | `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted; order-unchanged |
| review-planted-defect | `fixture-a` -> `fixture-b` -> `fixture-c` | `review-planted-defect-01`, `review-planted-defect-02`, `review-planted-defect-08`, `review-planted-defect-04`, `review-planted-defect-11` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | no-acceptance |
| review-planted-defect | `fixture-a` -> `fixture-b` | `review-planted-defect-06` | `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted; order-unchanged |
| extraction | `fixture-a` -> `fixture-b` -> `fixture-c` | `extraction-01`, `extraction-07`, `extraction-12`, `extraction-06`, `extraction-10` | `fixture-a` -> `fixture-b` -> `fixture-c` | yes | unknown-price |
| extraction | `fixture-b` -> `fixture-c` | `extraction-09` | `fixture-b` -> `fixture-c` | yes | unknown-price |
| constrained-edit | `fixture-a` -> `fixture-b` -> `fixture-c` | `constrained-edit-11`, `constrained-edit-04`, `constrained-edit-08`, `constrained-edit-09` | `fixture-c` -> `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| constrained-edit | `fixture-b` -> `fixture-c` | `constrained-edit-02` | `fixture-c` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| constrained-edit | `fixture-c` | `constrained-edit-01` | `fixture-c` | yes | single-candidate |
| tool-use | `fixture-a` -> `fixture-b` -> `fixture-c` | `tool-use-09`, `tool-use-12`, `tool-use-08`, `tool-use-11`, `tool-use-07` | `fixture-c` -> `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| tool-use | `fixture-b` | `tool-use-04` | `fixture-b` | yes | single-candidate |
| ambiguous | `fixture-a` -> `fixture-b` -> `fixture-c` | `ambiguous-02`, `ambiguous-06`, `ambiguous-12`, `ambiguous-09`, `ambiguous-05` | `fixture-a` -> `fixture-c` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| ambiguous | `fixture-a` -> `fixture-c` | `ambiguous-10` | `fixture-a` -> `fixture-c` | no | ranked-by-cost-per-accepted; order-unchanged |
| multi-step | `fixture-a` -> `fixture-b` -> `fixture-c` | `multi-step-01`, `multi-step-10`, `multi-step-02`, `multi-step-08`, `multi-step-09` | `fixture-a` -> `fixture-c` -> `fixture-b` | no | ranked-by-cost-per-accepted |
| multi-step | `fixture-c` | `multi-step-05` | `fixture-c` | yes | single-candidate |
| impossible | `fixture-a` -> `fixture-b` -> `fixture-c` | `impossible-10`, `impossible-11`, `impossible-02`, `impossible-08`, `impossible-01`, `impossible-07` | `fixture-c` -> `fixture-a` -> `fixture-b` | no | ranked-by-cost-per-accepted |

It abstained in the two `extraction` sets with the reason `unknown-price`, in the
`review-planted-defect` set that holds all three routes with the reason `no-acceptance`, and
in the three single-route sets with the reason `single-candidate`. It ranked the other 10
sets by cost per accepted attempt: `fixture-c` -> `fixture-a` -> `fixture-b` in the full sets
of `code-repair`, `constrained-edit`, `tool-use` and `impossible`, `fixture-a` ->
`fixture-c` -> `fixture-b` in the full sets of `ambiguous` and `multi-step`, `fixture-c` ->
`fixture-b` in the two-route `constrained-edit` set, and the set's own configured order in
three more: the two-route `code-repair`, two-route `review-planted-defect` and two-route
`ambiguous` sets.

### The hypothetical policy is not an observed result

The hypothetical policy is a what-if. It runs the same recommender with the evidence floor
and the age limit removed, so it ranks on 6 tuning cases per class, each case over its own
eligible routes. The protocol reports it apart, labels it hypothetical and never counts it
as an observed result. Every `hypothetical` row above, including its losses, its
unavailable measures and its two material-rework findings, is a hypothetical. None of it is
evidence that a policy would behave this way in production.

## What it does not show

- The data is synthetic. Every recorded response was hand-authored. A row that shows one
  route winning says only that the evaluator reproduced the authored outcome. Nothing here
  says any model, harness or route is better or cheaper than another.
- The results are underpowered by the protocol's own power rule. Promotion needs at least 30
  paired held-out cases per class; suite v1 has 6. Every class result is advisory by
  construction, and the suite demonstrates repeatable scoring, not representativeness.
- There are no savings claims. No cost ratio in this page is a saving, and the report
  carries `claims: "none — synthetic fixtures"`.
- There is no live routing evidence. The run made no provider call, launched no harness and
  read no host state. It shows that eligibility, selection, scoring and statistics are
  repeatable; it shows nothing about live routing.
