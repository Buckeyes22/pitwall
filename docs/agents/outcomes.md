# Outcome labels

An outcome label records whether a finished dispatch did its work, as judged by a test, a
reviewer or a person. `pitwall agents outcomes` records labels and reports audit coverage.

Labels are stored in `outcomes/labels.jsonl` under the routing state root
(`${PITWALL_AGENTS_STATE_HOME:-${XDG_STATE_HOME:-~/.local/state}/pitwall/agents`). The
directory is mode `0700` and the file is mode `0600`, like the run records beside it (see
[run records](run-records.md#reading-acceptance-evidence)).

Nothing here promotes a model. A run that was never labelled stays unlabelled: no label is
inferred afterwards for a past run. Curated model cards are never written.

## What a label is

A label is one verdict for one recorded dispatch. It holds these fields:

| Field | Content |
|---|---|
| `verdict` | `accepted`, `rejected` or `unresolved` |
| `source` | Who judged: `machine-check`, `blinded-review`, `human` or `self-report` |
| `taskClass` | `code-repair`, `review-planted-defect`, `extraction`, `constrained-edit`, `tool-use`, `ambiguous`, `multi-step`, `impossible` or `other` |
| `difficulty` | `low`, `medium`, `high` or `unknown` (the default) |
| `reason` | One line of at most 200 characters. Required when the verdict is `rejected`. |
| `evidenceRef` | One line of at most 200 characters that points at the evidence. A URL with a password in it is refused. |
| `fixRounds` | Rework rounds before the verdict, `0` by default |
| `minutes` | Minutes of work, when known |

Only a finished run with a schema-versioned `result.json` can be labelled. An unfinished
run, a run without a result and a result from before the result schema are refused.

## What a label binds to

A label stores the facts it was judged against. They are read from the run directory and the
result, not from the command line:

- the dispatch id, its workflow and task ids, and the attempt's position in that task when
  the task record lists it;
- the SHA-256 digest of `result.json`, without its integration state, which landing may update;
- the artifact that was judged: `changes.patch` when the run produced one, else `stdout.log`,
  each with its SHA-256, or none;
- the attempt verdict of the acceptance predicate, the one `pitwall agents runs show
  <dispatch-id> --decision` prints, such as `usable`, `verified`, `needs-verification`,
  `recorded`, `stopped` or `awaiting-review`;
- whether the model the harness reported matches the requested model: `match`, `mismatch` or
  `unknown`;
- the harness, the requested model, the reported model, and the route of a route dispatch.

The status of a label is computed again each time the report runs. When the result or the
artifact has changed since an accepted label was recorded, the label is `invalid`.

## Evidence sources

| Source | Who judged |
|---|---|
| `machine-check` | A test, a gate or a rubric |
| `blinded-review` | A reviewer who was not told which model produced the work |
| `human` | A person |
| `self-report` | The dispatch itself |

The first three are independent. `self-report` is not: a dispatch that says it succeeded has
only said so. A self-reported acceptance is kept as `accepted-unaudited`. It is never
verified, and it does not count as audited.

## The verified rule

A label counts as verified only when all of these hold:

1. Its verdict is `accepted`.
2. Its source is independent: `machine-check`, `blinded-review` or `human`.
3. The identity matched.
4. The attempt verdict is an answer-bearing completion: `usable`, `verified` or
   `needs-verification`.
5. The bound artifact still matches its recorded digest.

A transport-only success, a missing or unknown identity, a stopped run, a self-assessment, a
modified or missing artifact, and a repeated resume never count as verified. A dispatch that
is resumed and labelled again still counts once (see the next section).

| Status | Meaning |
|---|---|
| `verified` | The label passes the rule. |
| `accepted-unaudited` | The verdict is `accepted` and the binding is intact, but the source is `self-report`, the identity is unknown or mismatched, the attempt verdict is not answer-bearing, or there is no bound artifact. |
| `rejected` | The verdict is `rejected`. |
| `unresolved` | The verdict is `unresolved`. |
| `reversed` | A reversal was recorded after the label. |
| `invalid` | The verdict is `accepted`, but the run is gone, its result changed, or its artifact is missing, modified or unreadable. |

## Corrections, retractions and reversals

The store is append-only. Every record is a new line, and no line is rewritten or deleted. A
record is a `label`, a `correction` or a `reversal`:

- A **correction** changes fields of an earlier label, named by its label id. The label keeps
  its id and its binding. A correction must change at least one label field. A named field
  counts only when its value, normalized as the store normalizes it, differs from the value
  the label already holds. Otherwise the correction is refused and nothing is appended.
- A **retraction** is a correction that takes a label back. The label leaves the current
  view. When the dispatch had an earlier label, that label applies again.
- A **reversal** records a rollback, a regression or reopened work for a labelled dispatch.
  The run directory may already be gone. A label recorded afterwards for the same dispatch
  is in effect again and is not reversed.

Lines apply in file order. A dispatch that was labelled more than once, for example after a
resume, counts once: its last label applies, with every later correction. When several
attempts of one workflow or queue task are labelled, only the attempt with the highest
attempt number counts.

A line that is malformed, comes from another schema version or fails validation is not read.
It is counted in `invalidLines`, and the other lines are unaffected.

## The report

`pitwall agents outcomes report` reads the store and every run directory. It writes nothing.

A run is **eligible** when it has a schema-versioned result and finished at or after
`--since`. It is **audited** when its label has an independent source.

| Field | Content |
|---|---|
| `eligible` | Eligible runs in the group. This is the sample size. |
| `audited` | Eligible runs whose label has an independent source |
| `unaudited` | Eligible runs with no label or with a self-reported label |
| `coverage` | `audited` divided by `eligible`, or `null` (`n/a` in text) when `eligible` is 0 |
| `verified` | Counted labels with the status `verified` |
| `acceptedUnaudited` | Counted labels with the status `accepted-unaudited` |
| `rejected`, `unresolved`, `reversed`, `invalid` | Counted labels with that status |
| `invalidLines` | Lines of the store that could not be read |
| `groups` | The same counts for each task class, harness and model. A run without a label is grouped under the class `unlabeled`. |

The status counts cover only the labels that count, as defined in the previous section. They
can therefore add up to less than `audited`.

`--json` prints one JSON object with `since` and the fields above. Without it, the command
prints a totals line, a header and one row per group:

```text
eligible=2 audited=1 unaudited=1 coverage=50.0% verified=1 accepted-unaudited=0 rejected=0 unresolved=0 reversed=0 invalid=0 invalidLines=0
class       harness model   eligible audited unaudited coverage verified accepted-unaudited rejected unresolved reversed invalid
code-repair codex   gpt-5.4 1        1       0         100.0%   1        0                  0        0          0        0
unlabeled   claude  opus    1        0       1         0.0%     0        0                  0        0          0        0
```

The second run has no label, so it is grouped under `unlabeled`.

## Command reference

Every command exits `0` when it succeeds. An unknown dispatch or label, a refused label, an
unreadable store or an invalid time exits `1` and prints `pitwall agents: <message>` on
stderr. A usage error exits `2`. Nothing is written when a command exits non-zero.

With `--json`, `label`, `correct` and `reverse` print the stored record instead of the line
shown below.

### `outcomes label`

Binds a verdict to one recorded dispatch and prints the new label id.

```bash
pitwall agents outcomes label <dispatch-id> --verdict accepted --source blinded-review --class code-repair --difficulty medium --evidence reviews/42.md
```

`--verdict`, `--source` and `--class` are required. `--reason` is required for a rejected
verdict. `--fix-rounds N` and `--minutes M` record rework and time.

### `outcomes correct`

Changes the given fields of a label and prints `<label-id> corrected`.

```bash
pitwall agents outcomes correct <label-id> --verdict rejected --reason "tests still fail"
```

Every field option of `label` can be given. `--retract` takes the label back instead and
prints `<label-id> retracted`; it cannot be combined with a field. With neither `--retract`
nor a field the command exits `2` and writes nothing. A correction whose fields all keep
their current normalized values exits `1`, prints
`pitwall agents: a correction must change at least one label field`, and appends nothing.

### `outcomes reverse`

Records a reversal for a labelled dispatch and prints `<label-id> reversed: <reason>`.

```bash
pitwall agents outcomes reverse <dispatch-id> --reason rollback
```

`--reason` is required and is `rollback`, `regression` or `reopened`.

### `outcomes report`

Prints audit coverage in total and per task class, harness and model.

```bash
pitwall agents outcomes report --since 2026-12-01
```

`--since` takes a date (`YYYY-MM-DD`) or an ISO-8601 time. A time without an offset is UTC.
Without `--since` every finished run counts.
