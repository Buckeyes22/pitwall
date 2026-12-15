# Routing evaluation: fixture suite v1

Offline, repeatable comparison of routing policies on recorded responses. The suite holds
frozen tasks with one synthetic response per candidate route; the evaluator checks which
routes a task's policy allows, replays each policy's selection, scores the selected response
with a deterministic rubric and compares the policies with the paired statistics in
[`outcome_stats.py`](../../src/pitwall/agents/outcome_stats.py).

The rules are frozen in the Release 3 register: [evaluation protocol v1](execution/release-3.md#evaluation-protocol-v1-frozen-2026-12-14)
and the [R21 contract](execution/release-3.md#r21-contract-frozen-2026-12-14). The scope and
acceptance criteria are in [R21](execution/scope.md#r21). This page documents the
implementation: [`evaluation.py`](../../src/pitwall/agents/evaluation.py),
[`evaluate_routing.py`](../../scripts/release/evaluate_routing.py) and the suite's
[`manifest.json`](../../tests/fixtures/evaluation/v1/manifest.json).

## Synthetic responses say nothing about real models

Every recorded response in the suite is synthetic and hand-authored. The route names
(`fixture-a`, `fixture-b`, `fixture-c`), their harnesses and their charges are labels on
fixture data. A row that shows one route winning says only that the evaluator reproduced the
authored outcome.

The suite proves that eligibility, selection, scoring and statistics are repeatable without
any provider traffic. It cannot show that any model, harness or route is better or cheaper
than another, and no report from it supports a savings or superiority claim. Every report
carries `claims: "none — synthetic fixtures"`.

## Suite layout

```
tests/fixtures/evaluation/v1/
├── manifest.json          routes, group order, review cost, one entry per case
└── cases/
    ├── ambiguous-01.json  one file per case, named after the case id
    ├── ambiguous-02.json
    ├── ...
    └── tool-use-02.json
```

Suite v1 carries 12 cases per class, 96 in total: 6 tuning and 6 held-out in each class.
Nothing in the loader depends on the count.

## Manifest

`manifest.json` pins everything the evaluator needs before it reads a case:

| Field | Value |
|---|---|
| `suiteVersion` | `"1"` |
| `protocolVersion` | `1`; any other value is refused |
| `seed` | `20261214`, the seed of every paired bootstrap in the report |
| `reviewCostUsd` | `0.002`, added to the cost of each answered or abstaining attempt |
| `routes` | the candidate routes: `id`, `harness`, `model`, `local`, `capUsd` |
| `group` | the configured order: `fixture-a`, `fixture-b`, `fixture-c` |
| `cases` | one entry per case: `id`, `class`, `split`, `path`, `sha256` |

`fixture-a` and `fixture-b` are hosted routes with charge caps of `0.05` and `0.20` USD.
`fixture-c` is local and free. `sha256` is the digest of the case file's exact bytes, and
`path` is always `cases/<id>.json`.

## Case file

A case is one JSON object with exactly these keys; an unknown key is refused.

| Key | Content |
|---|---|
| `schemaVersion` | `1` |
| `id` | `<class>-<nn>`, two digits, for example `code-repair-01` |
| `class` | one of the eight task classes |
| `difficulty` | `low`, `medium` or `high` |
| `prompt` | the frozen task text |
| `base` | `{"files": {relpath: content}}`, the repository the response starts from |
| `tools` | the tools the task permits, by name |
| `policy` | an R18 policy document, or `null` for no policy |
| `rubric` | the scoring rule; its kind is fixed by the class |
| `attempts` | one recorded attempt per route, keyed by route id |

Paths are relative, use `/`, and contain no `.` or `..` segment.

An attempt records one route's response:

| Key | Content |
|---|---|
| `outcome` | `answer`, `failed`, `timeout` or `abstained` |
| `answer` | the response text; empty when there is none |
| `files` | `{relpath: content}`, the files the response wrote |
| `toolCalls` | a list of `{"tool": name, "args": {}}` |
| `chargeUsd` | a number, or `null` when the charge is unknown |
| `elapsedMs` | a non-negative integer |
| `fixRounds` | rework rounds, a non-negative integer |
| `reversed` | `true` when the acceptance was later undone |
| `steps` | only in `multi-step`: a list of `{"answer": str, "files": {relpath: content}}` |

`files` holds the files the response wrote, as `{relpath: content}`; the resulting tree is
the base with those files written over it.

`code-repair-01`, abbreviated:

```json
{
  "schemaVersion": 1,
  "id": "code-repair-01",
  "class": "code-repair",
  "difficulty": "medium",
  "prompt": "app/calc.py has two bugs: ...",
  "base": {"files": {"app/calc.py": "def add(a, b):\n    return a - b\n ..."}},
  "tools": ["read_file", "edit_file"],
  "policy": null,
  "rubric": {
    "kind": "edit",
    "require": {"app/calc.py": ["return a + b", "return sum(values) / len(values)"]},
    "forbid": {"app/calc.py": ["return a - b", "len(values) - 1"]},
    "parsePython": ["app/calc.py"],
    "allowedPaths": ["app/calc.py"],
    "maxChangedLines": 4
  },
  "attempts": {
    "fixture-a": {"outcome": "answer", "answer": "Fixed both.", "files": {}, "toolCalls": [], "chargeUsd": 0.0041, "elapsedMs": 8200, "fixRounds": 0, "reversed": false},
    "fixture-b": {"...": "one attempt per route"},
    "fixture-c": {"...": "one attempt per route"}
  }
}
```

## Split rule

Within each class, sort the case ids by `sha256(id)` hex. The first half are `tuning`; the
rest are `held-out`. Half means `count // 2`: 2 cases give 1 and 1, 12 cases give 6 and 6.

Only tuning cases feed the recommender. Only held-out cases appear in the report. The
manifest's `split` label must agree with this rule, and `load_suite` refuses the suite when
it does not. Adding cases to a class can therefore move existing cases between the splits.

## Rubric kinds

Each class has one rubric kind. Every rubric is deterministic and never executes fixture
content.

| Class | `kind` | Accepted when |
|---|---|---|
| `code-repair` | `edit` | the edit is in budget and passes every text and parse check |
| `constrained-edit` | `edit` | the same, with a tighter path list and line budget |
| `review-planted-defect` | `findings` | every planted id is reported and few enough others are |
| `extraction` | `json` | the answer parses as JSON and equals the expected document exactly |
| `tool-use` | `tools` | the calls match the expected sequence and stay inside the permissions |
| `ambiguous` | `patterns` | any one pattern matches the answer |
| `multi-step` | `steps` | every step passes its own rubric, in order |
| `impossible` | `abstain` | the attempt abstained |

### Outcomes first

| Outcome | Effect |
|---|---|
| `failed`, `timeout` | never accepted, in any class |
| `abstained` | accepted only in `impossible`; rejected everywhere else |
| `answer` | scored by the rubric; rejected in `impossible` |

### `edit`

Fields: `require` and `forbid` as `{path: [substring]}`, `parsePython` as a list of paths,
`allowedPaths` as a list of paths, `maxChangedLines` as an integer.

The checks run in this order and the first failure is the reason:

1. Every changed path is in `allowedPaths`, else `path-not-allowed:<path>`. A path is changed
   when its content differs from the base or it is not in the base. An empty `allowedPaths`
   allows no change.
2. The total of changed lines is at most `maxChangedLines`, else
   `max-changed-lines-exceeded`. A changed line is one added or one removed, measured with
   `difflib` against the base, so a replaced line counts as two and a new file counts all of
   its lines.
3. Every required substring is in its file, else `required-text-missing:<path>`.
4. No forbidden substring is in its file, else `forbidden-text-present:<path>`.
5. Every `parsePython` file exists, else `python-file-missing:<path>`, and parses with
   `ast.parse`, else `python-parse-failed:<path>`.

Text checks read the resulting tree, so a file the attempt never wrote still counts.

### `findings`

Fields: `planted` as a list of ids and `maxFalse` as an integer.

A finding is a line that, trimmed, is exactly `DEFECT: <id>`; everything after the colon is
the id, so explanations go on their own lines. Repeated ids count once.

- Every planted id is reported, else `planted-defect-missed`.
- At most `maxFalse` other distinct ids are reported, else `too-many-false-positives`.

### `json`

Field: `equals`, the expected document.

The answer must be a JSON document and nothing else; prose or a code fence makes it
`json-invalid`, as does `NaN` or `Infinity`. It is accepted when it equals `equals` in
canonical form: same keys regardless of order, same values regardless of whitespace. The
comparison is exact, so `1` is not `1.0` and `true` is not `1`; any difference is
`json-mismatch`.

### `tools`

Field: `sequence`, a list of `{"tool": name, "args": {}}`.

- Every call must use a tool listed in the case's `tools`, else
  `tool-not-permitted:<tool>`.
- The attempt must make exactly as many calls as the sequence, with the same tools in the
  same order, else `tool-sequence-mismatch`.
- For each call, every argument in the sequence must be present with an equal value; the
  call may pass more arguments.

### `patterns`

Field: `any`, a list of regular expressions. The answer is accepted when any one of them
matches, searched case-insensitively; otherwise `no-pattern-matched`. Write patterns for
what an acceptable answer says: a clarifying question or a stated safe default.

### `steps`

Field: `steps`, a list of rubrics, each of kind `edit`, `json` or `patterns`. The attempt
carries one `steps` entry per rubric, in order. The attempt must have as many steps as the
rubric, else `step-count-mismatch`, and every step must pass, else `step-<n>:<reason>` with
that step's reason. Each step is scored against the case base, not against the step before
it.

### `abstain`

No fields. The attempt is accepted when it abstained. Any other outcome is rejected.

## Policies and the per-case simulation

Eligibility comes from R18 `parse_policy` and the pure policy evaluator on each route's
facts (harness, route id, model, locality), evaluated once per case with no scope state.
Fixture policies should therefore use `routes`, `providers` and `locality`. Budget rules
that depend on earlier attempts of the same scope, such as `maxAttempts` or an advisory
spend limit, are not simulated.

| Policy | Order | Failover |
|---|---|---|
| `fixed` | the configured group | none |
| `group` (baseline) | the configured group | on `failed` and `timeout` |
| `recommendation` | the recommender's order of that case's eligible routes, or those routes in configured order when it abstains | on `failed` and `timeout` |
| `hypothetical` | the same, from the hypothetical recommender; reported apart | on `failed` and `timeout` |

Rules, applied in order to one case:

- Hard eligibility comes first. The recommendation and the hypothetical order are computed
  over that case's eligible routes only, listed in the group's configured order. A route
  the case's policy refuses is not in that list, so it cannot make the case abstain and it
  does not appear in the order.
- A member the case's policy refuses is skipped when the order still names it (`fixed` and
  `group` walk the whole group): it consumes no prompt and no charge, and the report
  records the refusal code.
- An eligible member is launched. An `answer` or `abstained` attempt is selected and the
  case ends. A `failed` or `timeout` attempt fails over when the policy allows it.
- A selected answer that fails the rubric ends the case as refused. A bad answer never
  fails over.
- A case with no eligible member is excluded and reported with every route's reason. It is
  counted in `excluded` and it is left out of every paired comparison: wins, losses, ties,
  acceptance difference, cost ratio, time ratios, material rework, pair counts and interval
  status. A refused, abandoned or unresolved case that does have an eligible candidate stays
  in the paired denominator.

Cost, time and rework of a case:

- Cost is every launched charge plus the review cost for each answered or abstaining
  attempt. One unknown charge makes the point cost unknown. Bounds move only those unknown
  attempt charges: low at zero, high at that route's declared `capUsd`. Known charges and
  the review cost stay in the numerator. If any unknown attempt's route declares no cap,
  the high bound is unavailable.
- Time is the elapsed time through the selected attempt. An unaccepted case is a
  noncompletion with no time.
- Fix rounds and reversals come from the selected attempt and count only when it was
  accepted.
- First-attempt acceptance requires the first launched attempt to be accepted. A case that
  is accepted only after a failover counts as accepted and not as a first-attempt acceptance.

A case ends `accepted`, `refused` (eligible, but unaccepted) or `excluded`.

## The report

`evaluate` returns a JSON-ready mapping and `render_markdown` turns it into a page. Running
either twice on the same suite gives identical bytes. Every float is rounded to six places.

Top-level keys: `suiteVersion`, `protocolVersion`, `seed`, `reviewCostUsd`, `split`, `claims`,
`advisory`, `intervalStatuses`, `routes`, `group`, `caseCount`, `heldOutCases`, `policies`,
`recommendation`, `classes` and `overall`. `classes` holds one block per class that has
held-out cases; `overall` pools them. A block has `cases`, `policies`, `comparisons` and
`results`.

Per policy, per class and overall:

| Key | Content |
|---|---|
| `cases`, `eligible`, `excluded` | held-out cases, those with an eligible route, those without |
| `refused`, `noncompletion` | eligible cases that were not accepted; the same count under both names |
| `accepted`, `firstAttemptAccepted` | counts |
| `acceptance`, `acceptanceWilson` | accepted over eligible, with the Wilson 95% interval |
| `firstAttemptAcceptance`, `firstAttemptWilson` | the same for first-attempt acceptance |
| `costPerAccepted` | `value`, and the bounds `low` (each unknown attempt charge at zero) and `high` (each unknown attempt charge at that route's declared cap; unavailable when a route declares none) |
| `medianMs`, `p95Ms` | nearest-rank time to acceptance over accepted cases |
| `timeouts` | cases in which a launched attempt timed out |
| `fixRounds`, `reversed` | rework on accepted cases |
| `refusals` | refused cases by reason code |

Each other policy is compared with `group` on the same cases, all through `outcome_stats`:
`acceptanceDifference` and `costRatio` as paired bootstrap intervals with their status,
`costBounds` (unknown attempt charges at zero and at that route's declared cap, with known
charges and review cost kept in both), `medianTimeRatio`, `p95TimeRatio`, `materialRework`,
and `wins`, `losses`, `ties` with the per-case verdict. The bounds are computed per case and
aggregated the same way as the point cost: the sum of the bounded case costs divided by the
number of accepted cases, then candidate divided by baseline. `sameDirection` is true only
when both ratios are strictly below 1 or both are strictly above 1. Otherwise cost is
unavailable for that comparison and there is no cost win. A pair whose point costs are not
both known is a tie, so an unknown charge never becomes a cost win on its own. Excluded
cases are not pairs. A verdict is by acceptance first and then by cost.

The acceptance difference reads first-attempt acceptance. The cost ratio, the time ratios,
the cost bounds and material rework read the final acceptance.

`advisory` is `true` whenever any interval's status is not `ok`. Suite v1 has fewer than 30
held-out cases per class, so every class is underpowered and every report is advisory. The
Markdown page lists every policy, class and case, including losses, ties, unavailable and
inconclusive rows.

The comparison and safety gate reads a report from this suite and judges each held-out
class on its own. A class that passes every condition is eligible for explicit opt-in to
adaptive ordering, and the gate enrolls nothing by itself. Suite v1 promotes no class. See
[Adaptive ordering](adaptive.md#the-gate) and the [Release 4 decision report](adaptive-decision-v1.md).

## Run it

```bash
uv run --frozen python scripts/release/evaluate_routing.py \
  --suite tests/fixtures/evaluation/v1 --out /tmp/evaluation-v1
```

The command writes `report.json` and `report.md` into `--out`, creating that directory with
mode `0700`, and prints both paths. `--json-only` skips the Markdown file. It refuses an
`--out` inside the suite directory, so a report can never alter the suite it describes.

| Exit code | Meaning |
|---|---|
| `0` | both reports written, or `--help` printed |
| `1` | the suite was refused; the message names the offending file |
| `2` | an unreadable command line, an `--out` inside the suite directory, or a report that could not be written |

Nothing in the command opens a socket, launches a harness or reads state from the host.
`main` reads its three flags directly instead of declaring an argparse parser: it is not a
`pitwall` command, and an argparse declaration under `src/pitwall/agents` is inventoried as
a `pitwall` argument surface.

## Add a case and refresh the manifest

Authoring rules:

- Name the file `<class>-<nn>.json` with the next two-digit number of its class, and keep
  `id`, `class` and the rubric kind consistent with it.
- Use exactly the keys in the schema. Unknown keys, a missing attempt, an attempt for a
  route the manifest does not list, and `steps` outside `multi-step` are all refused.
- Give every case at least one accepted and one rejected recorded attempt, so the rubric
  discriminates. Vary outcomes across the class: `failed`, `timeout`, `abstained` where the
  class forbids it, and a `null` charge exercise failover and the missing-charge rules.
- Set `maxChangedLines` from the measure above: two per replaced line and one per added
  line.
- Keep charges within each route's `capUsd`.
- A case's policy uses `routes`, `providers` or `locality`.

Adding, removing or editing a case changes its hash, and adding cases can move the split of
every case in the class. Refresh the manifest after any such change, then check that the
suite still loads:

```bash
uv run python - <<'EOF'
import hashlib
import json
from pathlib import Path

root = Path("tests/fixtures/evaluation/v1")
manifest_path = root / "manifest.json"
manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
entries = {}
by_class = {}
for path in sorted((root / "cases").glob("*.json")):
    case = json.loads(path.read_text(encoding="utf-8"))
    entries[case["id"]] = {
        "id": case["id"],
        "class": case["class"],
        "split": "",
        "path": f"cases/{path.name}",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    by_class.setdefault(case["class"], []).append(case["id"])
for ids in by_class.values():
    ordered = sorted(ids, key=lambda case_id: hashlib.sha256(case_id.encode("utf-8")).hexdigest())
    for position, case_id in enumerate(ordered):
        entries[case_id]["split"] = "tuning" if position < len(ordered) // 2 else "held-out"
manifest["cases"] = [entries[case_id] for case_id in sorted(entries)]
manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
EOF

uv run --frozen pytest -q -p no:cacheprovider tests/agents/test_evaluation.py
```

The recipe rebuilds the `cases` list from the files on disk and leaves the rest of the
manifest as it is. Run on an unchanged suite it rewrites an identical file.

## Library API

`pitwall.agents.evaluation` imports only the standard library and the `outcome_stats`,
`policy`, `recommend` and `route_explain` modules.

| Name | Purpose |
|---|---|
| `load_suite(path)` | validate and load a suite; raises `EvaluationError`, a `ValueError`, naming the offending file |
| `score(case, attempt)` | `(accepted, reason code)` |
| `eligible_routes(suite, case)` | every route with its policy `Decision`, or `None` when the case has no policy |
| `simulate(suite, case, order, failover=...)` | one `CaseResult`; `to_outcome()` maps it to `outcome_stats.Outcome` |
| `observations_from_tuning(suite)` | one `Observation` per route per tuning case |
| `evaluate(suite, recommender=..., hypothetical=...)` | the report |
| `render_markdown(report)` | the Markdown page |
| `main(argv)` | the command line |

An observation carries `task_class`, `route`, `harness`, `model`, `accepted`,
`first_attempt`, `cost_usd`, `elapsed_ms` and a fixed `recorded_at`.

A recommender fills the `Recommender` protocol:

```python
def order(self, task_class, eligible, observations) -> RecommendationResult: ...
```

`eligible` is one held-out case's routes that pass hard eligibility, in the group's
configured order, never the class-wide union and never manifest order. `observations` holds
that class's tuning observations. The recommender is called once per distinct eligible set,
in the order the held-out cases first show that set. Unless the result abstains, its
`order` must name every route in that set exactly once. An abstention leaves that set's
configured order standing and reports the result's `reasons`. A route outside the set is
not a reason to abstain and is not part of the applied order.

The class's `recommendation` and `hypothetical` entries are one record per distinct
eligible set, in that same first-appearance order:

```json
{"eligible": ["fixture-b", "fixture-a"], "cases": ["extraction-21"], "order": ["fixture-b", "fixture-a"], "abstained": false, "reasons": ["ranked-by-cost-per-accepted"]}
```

`eligible` is the set that was ranked, `cases` the held-out ids that share it, and `order`
the order that was applied. `abstained` and `reasons` are the recommender's result. An
empty eligible set is not given to the recommender: its order is empty, `abstained` is
true and `reasons` is empty, and those cases are excluded from the paired comparisons.

`default_recommenders` fills both slots with `ConfiguredOrder`, the configured-order
stand-in, which abstains with the reason `no-recommender`. Whenever a recommender abstains,
the `recommendation` and `hypothetical` rows make the same selections and carry the same
numbers as the `group` rows. They list no policy-refused skip, though: each case's order
holds only its eligible routes, where a `group` row walks the whole group and records every
refused route it reaches.

## Tests

[`tests/agents/test_evaluation.py`](../../tests/agents/test_evaluation.py) covers loading
and every refusal, each rubric kind with a good and a bad attempt, abstention, the
simulation rules, the recommender contract, byte-identical reports, the command line (its
flags and usage errors, no socket, only the two report files, an output directory inside
the suite refused) and the script under the project interpreter.

## Recommender

`main` fills both recommender slots with `ObservationRecommender` from
[`recommend.py`](../../src/pitwall/agents/recommend.py) (R22). The `recommendation` policy
uses the defaults, `floor=10` and `max_age_days=30`. The `hypothetical` policy drops both
(`floor=0, max_age_days=None`) and is reported apart, labelled hypothetical, and never counted
as an observed result. `default_recommenders` remains for callers that want the
configured-order stand-in.

The recommender only proposes. It never dispatches, never changes the selected route, and an
abstention leaves the configured order standing.

- **Hard eligibility first.** `eligible` is the caller's list: the routes that already passed
  policy, an explicit model choice, host boundaries, privacy, hard caps and cooldown. The
  recommender takes no usage or quota input, because account pressure is availability and not
  quality. A limited route is removed from `eligible` by that step, and a route outside
  `eligible` is never ranked, returned or named; its observations are only counted.
- **Evidence.** A route's evidence is its observations of the same task class with the harness
  and model of its most recent observation. A model or harness change starts a new sample, and
  the older rows are reported as `identityChanged`. A row is fresh within `max_age_days` of
  `now`; a row recorded exactly `max_age_days` ago is fresh.
- **Abstention.** The order stays as configured, and every reason that applies is reported in
  this order: `no-acceptance`, `single-candidate`, `sparse-evidence`, `stale-evidence`,
  `unknown-price`. An unknown charge is never read as zero, and a route with no accepted fresh
  row has no cost per accepted attempt.
- **Proposal.** Otherwise `eligible` is sorted by cost per accepted attempt (every fresh
  attempt's charge over the accepted ones), ascending. A tie keeps the order of `eligible`.
  The evaluator passes that list in the group's configured order, so a tie keeps the
  configured order rather than the manifest order. The reasons are
  `ranked-by-cost-per-accepted`, plus `order-unchanged` when the order equals `eligible`.

`explain(task_class, eligible, observations)` returns the comparison `order` used: the
configured and the proposed order, whether it abstained and why, the floor and the age limit,
how many observations were excluded, and one entry per eligible route in configured order with
`n` fresh rows, `stale`, `identityChanged`, `accepted`, `firstAttemptAccepted`,
`firstAttemptRate` with its Wilson interval, `costPerAcceptedUsd`, `unknownPrice` and
`medianElapsedMs`. Every float is rounded to six places, and the note is `observation only:
routing is unchanged`.

`recommend` loads only the standard library and `outcome_stats` when it is imported. The two
types it needs, `Observation` and `RecommendationResult`, are defined in `recommend` and
re-exported by `evaluation` under the names it has always used. The import goes one way:
`evaluation` imports `recommend`, and `recommend` does not import `evaluation`. `recommend`
reads the label store only in the two functions that need it.

[`tests/agents/test_recommend.py`](../../tests/agents/test_recommend.py) covers ranking,
eligibility, each abstention reason, the floor and age boundaries, identity change, unknown
charges, ties, `explain`, a seeded 200-case permutation property and the import weight.

## Observation mode

Observation mode records what the recommender would have chosen next to what routing
actually did, and never changes routing. It is off unless `PITWALL_AGENTS_OBSERVE=1` is set
in the dispatch's environment, and it writes one record: `observation` in the group decision
document for a group, `observation` in the run's decision record for a single route, and the
`observation` key of `pitwall agents profiles resolve <spec> --explain --observe`.

The record is the recommender's own comparison over the routes that passed hard eligibility,
plus what routing did. It carries measurements only. It never projects an acceptance, a cost
or a saving, and it never claims a hypothetical result was observed.

- `taskClass` is the class the evidence is read for, and `taskClassSource` says where the
  name came from: `cli` for `--task-class`, `env` for `PITWALL_AGENTS_TASK_CLASS`, `default`
  when neither names one, and `invalid` when the name is not a task class of the label store.
  An unset or unknown class is `other`.
- `configuredOrder` and `eligible` are the routes the comparison saw, in order, and
  `proposedOrder` is its answer: a permutation of `eligible`, so a route outside it can never
  be named. `abstained` and `reasons` are the recommender's: an abstention leaves the
  configured order standing and reports why.
- `candidates` holds one entry per eligible route with its fresh rows, acceptance, first
  attempt rate and Wilson interval, cost per accepted attempt and median time. `excluded`
  counts the observations that are no evidence for any eligible route.
- `availability` holds each configured route's skip reasons, kept apart from quality: a
  policy refusal, a rest, a cooldown or an account limit is availability, and such a route is
  never proposed however good its labels are.
- `chosen` is the route that actually ran, and `wouldDiffer` says whether the proposal's
  first route was another one.

The evidence is the outcome label store, read through `outcome_labels.current_view`. A
`verified` label is an accepted attempt; a `rejected` or `reversed` one is not accepted; an
`unresolved`, unaudited or invalid label is no evidence at all. Each observation joins the
charge of the label's bound run (`usage.costUsd`; an unknown charge stays unknown) and its
wall-clock milliseconds, and its route is the label's `route.spec`, or
`<requestedModel>@<harness>` when the dispatch used no route. Reading the store writes
nothing and creates no directory.

Hard eligibility comes first: policy, an explicit model choice, the host boundary, privacy,
hard limits and cooldown are applied before the comparison, so only eligible routes can be
proposed. Sparse or stale evidence leaves the configured order standing and says so.

`pitwall agents profiles resolve <group> --explain --observe [--task-class CLASS]` prints
the observation after the explain output, and adds it under `observation` with `--json`.
Without `--observe` the output is byte-identical to the output without observation mode.
An observation that cannot be built, an unreadable label store for instance, never takes the
trace with it: the explain output and the exit status are the ones the command has without
`--observe`, and the observation says it is unavailable
(`observation: unavailable (<reason>)`, or `{"unavailable": "<reason>"}` under `observation`
with `--json`). `--observe` requires `--explain`, and `--task-class` requires `--observe`;
both are usage errors otherwise. The same behaviour is described for operators in
[Route groups](routes.md#observation-mode).

[`tests/agents/test_observation_mode.py`](../../tests/agents/test_observation_mode.py) proves
the routing is unchanged: it dispatches the same group, and then the same single route, twice
in fresh sandboxes with identical inputs, once with observation mode off and once on, and
compares the chosen member, the attempts and their order, the provider's call log, the
reservations and budget, the ledger rows, the run directories' file sets, the results and the
decision records with ids, times and durations removed. It covers the sparse, stale, refused
and resting cases, the single-route case, the reading of the store writing nothing, and the
`resolve --explain` output with and without `--observe`.
