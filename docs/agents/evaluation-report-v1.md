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
| `/tmp/evaluation-v1/report.json` | `0c913d680ad10118063b06e2cd9a56df5b8f174e9e960e5043d332fabbb56b61` |
| `/tmp/evaluation-v1/report.md` | `8dc84e4aad3955e054429d697887e6ce3186b6c075ae4eb6ba153f2c2251be7c` |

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
0c913d680ad10118063b06e2cd9a56df5b8f174e9e960e5043d332fabbb56b61  /tmp/evaluation-v1/report.json
8dc84e4aad3955e054429d697887e6ce3186b6c075ae4eb6ba153f2c2251be7c  /tmp/evaluation-v1/report.md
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
refused by policy and skipped without consuming a prompt or a charge. The other 40 held-out
cases carry no policy document, so every route is eligible for them.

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

No held-out case was excluded. Every class reports 6 eligible cases and 0 excluded, so no
case lacked an eligible candidate.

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

Because the recommender abstained in every class, the `recommendation` policy ran the
configured order everywhere. Its rows are identical to the baseline's rows.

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
- `recommendation` vs `group`: no losses and no wins, in any class or overall. It ran the
  configured order in every class, so it tied every case.
- `hypothetical` vs `group`: 13 losses overall, and it won more than it lost only in
  `constrained-edit` and `impossible`.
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

- Cost ratio: point, low and high are null. Cost bounds: low and high are null, and the
  bounds do not agree in direction.
- Median time ratio and p95 time ratio: null.
- Rework interval: point, low and high are null.
- The policy's own cost per accepted task, median time and p95 time are null as well.

### Every class where the recommender abstained

The frozen recommender abstained in all eight classes. The configured order
`fixture-a` -> `fixture-b` -> `fixture-c` therefore stood in every class.

| Class | Abstained | Reasons | Order applied |
|---|---|---|---|
| code-repair | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| review-planted-defect | yes | no-acceptance; sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| extraction | yes | sparse-evidence; unknown-price | fixture-a -> fixture-b -> fixture-c |
| constrained-edit | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| tool-use | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| ambiguous | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| multi-step | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |
| impossible | yes | sparse-evidence | fixture-a -> fixture-b -> fixture-c |

The frozen recommender carries an evidence floor of 10 independent labels per task class,
harness and model, all within 30 days. Each class has 6 tuning cases, so each class has at
most 6 observations per route and the floor is never met. That is why it abstains in every
class: the abstention is a property of the suite's size, not a defect in the recommender. It
is also why the `recommendation` rows repeat the `group` rows exactly.

The hypothetical recommender drops the floor and the age limit. It abstained in two classes,
`review-planted-defect` with the reason `no-acceptance` and `extraction` with the reason
`unknown-price`, and proposed an order in the other six: `fixture-c` -> `fixture-a` ->
`fixture-b` in `code-repair`, `constrained-edit`, `tool-use` and `impossible`, and
`fixture-a` -> `fixture-c` -> `fixture-b` in `ambiguous` and `multi-step`.

### The hypothetical policy is not an observed result

The hypothetical policy is a what-if. It runs the same recommender with the evidence floor
and the age limit removed, so it ranks on 6 tuning cases per class. The protocol reports it
apart, labels it hypothetical and never counts it as an observed result. Every `hypothetical`
row above, including its losses, its unavailable measures and its two material-rework
findings, is a hypothetical. None of it is evidence that a policy would behave this way in
production.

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
