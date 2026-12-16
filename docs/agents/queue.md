# Persistent project queue

The project queue runs a repository's dependent tasks from one persistent list.
It is the same foreground runtime as [host-neutral workflows](workflows.md) with a
different task source: it re-reads the queue each cycle, dispatches ready tasks,
and sends every attempt through the existing delivery, gate, fix-round and merge
path described in [verified delivery](delivery.md). There is no daemon, database
or web service, and nothing in the queue calls `git push`.

One queue belongs to one repository. The directory is keyed by the repository's
resolved Git common directory, so linked worktrees of the same repository share
the queue.

## State location and files

The queue lives outside the working tree at:

```text
${XDG_STATE_HOME:-~/.local/state}/pitwall/agents/queues/<queue-key>/
```

`PITWALL_AGENTS_STATE_HOME` relocates the whole state root. `queue-key` is the
SHA-256 hex digest of the repository's resolved `git rev-parse --git-common-dir`.
The first twelve characters of the directory name are the queue id, which names
the integration branch `pitwall-queue/<queue-id>`.

| File | Contents |
| --- | --- |
| `queue.json` | The queue document: `schemaVersion`, `nextId`, `tasks`, and `lastSeenAt` after `queue since --mark`. |
| `queue.json.prev` | The last good queue document, used only in the restore hint. |
| `config.json` | Gate configuration, `push` thresholds, `inspection` settings, `concurrency` limits, and the gate `setupHash`. |
| `config.json.prev` | The last good configuration document. |
| `queue.lock` | Lock held for every queue write. |
| `runner.lock` | The one-runner lock; a normal exit empties the pid breadcrumb, a crash leaves it for `queue doctor`. |
| `prompts/<task-id>.md` | The brief snapshot written when the runner prepares runnable tasks. |
| `run.json` | The integration base commit and base branch for tasks that use delivery. |
| `gate-evidence.json` | Commit-bound gate evidence written by the shared delivery path; writes are serialized by `.gate-evidence.lock`. |
| `gate-runs.jsonl` | The uncapped one-row-per-gate-run log. |
| `gate-runs.archive.jsonl` | Rows moved out of `gate-runs.jsonl` when `GateRunLog.rotate` runs: it appends rows whose `at` is older than `keep_days` (default 400 days) to this file and writes back only the newer rows to the live log. No current command invokes `rotate`. |
| `base-health.json` | The fail-closed base health record. |
| `merge-state-<task-id>.json` | Per-task merge progress for a resumable merge. |
| `merge.lock` | Held for the whole time a task is merged onto the integration branch, and while `runs land` lands it. |
| `integration-<queue-id>.json` | Metadata for the `pitwall-queue/<queue-id>` integration branch: queue id, branch, recorded base sha, worktree path and creation time. |
| `gate-slots/` | The per-repository gate slot directory that serializes gate runs. |

Every queue and configuration write is atomic and keeps the previous good file.
A file that does not parse stops the command with its path and a restore hint; it
is never repaired silently. The evidence store, gate-run log, merge state and
base health file are shared with the Stage 1 delivery path, which documents their
fields in [verified delivery](delivery.md).

## Task record

`queue add --file tasks.json` accepts either a list of task objects or an object
with a `tasks` list. The queue assigns ids in order (`T-001`, `T-002`, ...); a
task object may not carry its own `id`. Dependencies may name ids assigned in the
same file, must name a task that exists, and the dependency graph must be
acyclic.

```json
{
  "tasks": [
    {
      "title": "Map the HTTP routes",
      "mode": "read",
      "priority": 5,
      "route": {"provider": "codex", "model": "gpt-5.6-terra"},
      "prompt": "List every HTTP route and the module that serves it."
    },
    {
      "title": "Check the route docs",
      "mode": "read",
      "dependsOn": ["T-001"],
      "route": {"provider": "codex", "model": "gpt-5.6-terra"},
      "prompt": "Compare the route list with the agent documentation and name gaps."
    }
  ]
}
```

| Field | Meaning |
| --- | --- |
| `id` | Assigned by the queue as `T-NNN`; ids grow past three digits when needed. |
| `title` | Optional short label used by `show`, `explain`, `decide` and `since`. |
| `brief` | The task prompt. A string that names an existing repository-relative file is read as that file; otherwise it is the prompt text. |
| `prompt` | The prompt as a string, or an object with `text` or a repository-relative `file`. `brief` wins when both are set. |
| `dependsOn` | Task ids that must be `merged` or `succeeded` before this task can start. |
| `priority` | Integer used for ordering; higher runs first. Default `0`. |
| `mode` | `read` or `write`. Default `write`. |
| `taskClass` | Optional outcome-label class: `code-repair`, `review-planted-defect`, `extraction`, `constrained-edit`, `tool-use`, `ambiguous`, `multi-step`, `impossible`, or `other`. `queue add` and `queue set` refuse any other value, and a queue file that already contains one is refused on load. When set, the task's dispatch gets `PITWALL_AGENTS_TASK_CLASS` set to that class, replacing an inherited value. When unset, the environment is left unchanged. |
| `route` | The scheduler route object, a named route, or `{"group": "<name>"}`, which names a configured route group; validated when the runner normalizes the task, and a group also at add time. |
| `gates` | Extra `quick` gate argv arrays appended to the configured gates. |
| `merge` | Boolean; a write task with `merge` uses the integration branch. |
| `fixRoute` | Optional stronger route used by `retry_stronger_route`. |
| `maxFixRounds` | Non-negative red-gate fix rounds. Default `3`. |
| `policy` | Optional task policy object (`schemaVersion: 1` with `providers`, `routes`, `locality`, `maxAttempts`, `maxElapsedMs`, `maxConcurrency`, `tokens`, `spendUsd`). |
| `timeoutSeconds` | Per-attempt timeout; default `1140`, the scheduler default. |
| `state` | One of the queue states below. New tasks default to `pending`. |
| `attempts` | One record per dispatch attempt, using the workflow attempt shape. |
| `gateRounds` | One record per red-gate fix round when the delivery path runs. |
| `deliverySha`, `mergedSha` | The delivery commit and the integration commit that contains it. |
| `mergeState` | The last per-task merge step and status. |
| `cost` | Per-task usage when the queue recorded it; otherwise absent or `null`. |
| `parkReason`, `parkDetail`, `parkedAt` | Why a parked task stopped and the evidence for the decision. |
| `outcome`, `error`, `verificationPath`, `finishedAt` | The terminal failure detail, evidence path and finish time. |

A task has no `title` requirement, but a runnable task needs a non-empty `brief`,
`prompt` or `title`. The runner snapshots the resolved prompt under the queue
directory, so editing the source file later does not change a task already being
prepared. When a task declares `policy`, it is validated and normalized at add
time; every attempt, fix round, and failover shares the scope
`queue/<queueId>/<taskId>` via `PITWALL_AGENTS_POLICY_SCOPE` and
`PITWALL_AGENTS_POLICY_FILE`, and changing the policy after attempts exist is
refused.

## Route groups in the queue

A task's `route` may name a configured route group instead of a provider and model:

```json
{"group": "cheap-read"}
```

The group must already be defined under `[agents.profiles.groups]` in
`pitwall.toml` with two to eight member routes. `queue add` rejects an unknown
group, an empty name, and any key besides `group`. The stored task record keeps
the group form; only the workflow definition is rewritten.

Each scheduling pass selects the first member that resolves and passes the task
policy, giving non-resting members priority. It writes the member's named route
(`name`, `provider`, `model`, and `effort` when the member sets one) into the
definition. A group with no `adaptive` table is tried in configured order and
writes no adaptive record. A group that has an `adaptive` table uses the same
decision as a shim group dispatch. Adaptive ordering considers non-resting members
that resolve and pass the task policy. Identities are the resolved harness and
model. The task class is the task's `taskClass` when set and otherwise
`PITWALL_AGENTS_TASK_CLASS`. The pass tries members in `appliedOrder`. Any
exception keeps configured order and records `reason` `error`. The record
(`applied`, `reason`, `decisionId`, `policyRevision`, `cohortPercent`,
`configuredOrder`, `appliedOrder`, `recommenderReasons`) is stored on the task
and copied onto `groups/<dispatch id>.json`, with route names redacted the same
way as other route text. Adapting does not add or repeat an attempt. See
[adaptive ordering](adaptive.md).

The resting check uses the same member subjects that dispatch records. If no
non-resting member can run, the queue considers resting members. A recorded rest
alone never parks a task.
The queue applies each profile's `CODEX_HOME` or `CLAUDE_CONFIG_DIR` override
before checking rests. Separate logins can take over for each other even when
they run the same model.

When an attempt fails with a quota, rate or credit failure whose
`failoverSafe` flag is true and another subject is available, the task goes back to
`ready` instead of parking; the failed attempt stays in `attempts` and the next
pass excludes subjects that already failed during failover. The queue emits a `task.failed_over`
lifecycle event carrying the group, the failure kind and the failed member's
rest end. If every member is unavailable or a limit failure has no safe handoff,
the task parks as `route_down`, like an ordinary route. A
task that already has a live dispatch keeps it.

## Queue states

Queue states are named so that the workflow runner keeps its own meanings. The
queue translates workflow states at the adapter boundary and persists only its
own names.

| Queue state | Meaning | Workflow state at the boundary |
| --- | --- | --- |
| `proposed` | A task added in the `proposed` state. It never starts until `queue approve`. | None; it is never dispatched. |
| `pending` | Queued, including a task whose dependencies are not satisfied. | `pending` |
| `ready` | A task whose dependencies are satisfied; the runner also accepts `pending`. | `ready` |
| `running` | A dispatch is active. | `running` |
| `waiting_for_answer` | The dispatch has an open ask and the scheduler is waiting for an answer. | `waiting_for_answer` |
| `delivered` | A delivery commit exists and the task has not entered gate rounds yet. | `running` with `deliverySha` |
| `gated` | Gate rounds are recorded for the task. | `running` with `gateRounds` |
| `merged` | A write task's delivery is in the integration tip. | `merged` |
| `succeeded` | A read task, or a write task that finished without merging, completed. | `succeeded` or `verified` |
| `parked` | The task cannot continue without an operator decision. It is resumable. | The failed workflow state that preceded parking. |
| `held` | A dependency is parked or failed, so the task cannot start. It returns to `pending` when the blocker clears. | `blocked` |
| `cancelled` | The task was cancelled and will not run. | `cancelled` |
| `failed` | The task ended in a failure the queue does not park. Dependents are blocked. | `failed`, `timed_out`, `verification_failed`, `blocked` or `skipped` |

`merged` is the success state for a write task that merged; `succeeded` is the
success state for a read task and for a write task that completed without
merging. Either state satisfies a dependency, whatever the dependent's mode.
Parking does not fail the task: a parked task and its `held` dependents keep
their place until `queue answer`.

## Runner

```bash
pitwall agents queue run
pitwall agents queue run --max-concurrency 3
```

`queue run` is foreground and single-scheduler per queue. It acquires
`runner.lock` non-blocking; a second runner exits 1 with "already has an active
runner". It re-reads `queue.json` each cycle, picks `pending` and `ready` tasks
whose dependencies are `merged` or `succeeded`, sorts them by priority descending
and then by id, and starts them through the scheduler's `_execute_task` path.

Concurrency defaults to 5. The `concurrency` section of `config.json` can set
`maxConcurrency` and a lower `providerConcurrency` per harness; `--max-concurrency`
overrides `maxConcurrency` for that run. A provider limit pauses new work for that
harness without stopping other providers.

The runner stays in the foreground until no task is runnable and no future is
active. SIGINT and SIGTERM cancel active work and mark remaining active tasks
`cancelled`. On a normal exit it prints one line with the task count and the
counts of `failed`, `parked` and `held` tasks, and reminds the session to run
`queue decide` when anything is parked. It exits 1 when any task in the queue is
`failed`, whether that failure happened in this run or earlier; parked tasks
alone do not set the exit code.

A restart resumes from the files, not from memory. A task found `running` or
`waiting_for_answer` whose recorded dispatch is no longer alive is put back to
`pending`; a waiting task carries its paused dispatch id, so the runner re-enters
that dispatch's ask wait instead of starting a fresh executor.

For tasks that use delivery, the first run pins the base commit and branch in
`run.json` and creates or reuses `pitwall-queue/<queue-id>`. Later runs use the
same base until the integration branch is landed. When the pin is made and the
local base is already behind its upstream tracking ref, the runner prints one
warning line to stderr saying so and continues on the local base; the queue
never fetches, so pull before starting if that matters.

```bash
pitwall agents queue wait
pitwall agents queue wait --timeout 600
```

`queue wait` blocks without dispatching, running gates or spending tokens. It
reads the queue about twice a second and returns one word:

- `decision` when a task is `parked` or `waiting_for_answer`.
- `base_red` when the base health record is red.
- `idle` when the queue is empty or no task is active.
- `timeout` when `--timeout` seconds pass first.

It exits 0 for `decision`, `base_red` and `idle`, and 1 for `timeout`.

## Commands

Global exit codes are `0` success, `1` a domain refusal or a report that found
problems, and `2` an argparse usage error. Individual commands add the
differences below.

| Command | Arguments and flags | Exit |
| --- | --- | --- |
| `queue add` | `--file FILE` (required) | 0 added; 1 invalid file or task; 2 missing or malformed arguments |
| `queue show` | `--json` | 0; 1 when the queue state cannot be read |
| `queue set` | `id key=value ...`, or `section JSON_FILE` | 0 changed; 1 unknown field or invalid value; 2 missing values or a section without exactly one file |
| `queue approve` | `task_id` | 0 approved; 1 the task is not `proposed` or does not exist |
| `queue cancel` | `task_id` | 0 cancelled; 1 the task is `merged` or does not exist |
| `queue run` | `--max-concurrency N` | 0 no failed tasks; 1 any task is `failed`, the runner is already active, or `N` is not positive; 2 malformed flag |
| `queue wait` | `--timeout SECONDS` | 0 decision, red base or idle; 1 timeout |
| `queue explain` | `task_id` | 0 explained; 1 no such task |
| `queue decide` | `--json` | 0, including "no open decisions"; 1 unreadable state |
| `queue answer` | `task_id choice` | 0 recorded; 1 unknown task, wrong state or unoffered choice |
| `queue since` | `--window last-seen\|24h\|7d`, `--mark`, `--json` | 0; 1 unreadable state; 2 bad flag or window |
| `queue push-check` | `--json` | Always 0, even when the report cannot be built |
| `queue doctor` | none | 0 no problems; 1 problems reported |
| `queue checks` | `--json`; subcommands `show KEY`, `plan KEY`, `dismiss KEY`, `restore KEY`, `off`, `on`, `gates --apply --yes` | 0; 1 no queue for `plan` or `gates --apply`, an unknown key, a refusal without `--yes`, or unreadable state; 2 malformed arguments |
| `queue inspection` | none; subcommand `snooze TASK_ID [--days N]` (default 14) | 0; 1 no queue or an unknown task; 2 malformed arguments |
| `queue guards` | `--json`; subcommand `retire GUARD_ID` | 0; 1 no queue, an unknown guard, or an unreadable registry; 2 malformed arguments |
| `queue board` | `--port N`, `--no-browser`, `--print-key` | 0 on Ctrl-C; 1 outside a git repository or a bad port; 2 malformed arguments |

`queue add` prints each assigned id on its own line. `queue show` prints a tab
table of id, state, priority, mode, dependencies and title; `--json` prints the
stored document plus the effective configuration.

Before the table, `queue show` prints one header line describing what the queue
is building on:

```text
base develop @ 1a2b3c4 | integration 5d6e7f8 | 2 merged, not landed | upstream origin/develop +1/-0 | health green
```

The segments are the pinned base branch and its short sha, the integration
branch tip (or `-` when no integration worktree exists), how many tasks are
merged but not landed, how the base stands against its upstream tracking ref as
of the last fetch (`+ahead/-behind`; the segment is omitted when there is no
upstream), and the saved base health (`green`, `red` or `unknown`). The header is
omitted when the queue never ran, so a repository without a queue still prints
only the empty table.

`queue show --json` adds the same values under `overview`: `baseBranch`,
`baseSha`, `integrationBranch`, `integrationTip`, `mergedUnlanded`, `upstream`
(`{"ref": ..., "ahead": ..., "behind": ...}` or `null`) and `baseHealth`, with
`null` where a value is unknown.

The queue records each task transition as a lifecycle event (`task.delivered`,
`task.gated`, `task.merged`, `task.parked`, `task.failed_over`,
`queue.base_red`) and offers it to
the hooks in `hooks.json`; see
[Queue and land events](lifecycle-hooks.md#queue-and-land-events). `queue approve` moves only a
`proposed` task to `pending`. `queue cancel` accepts any task that has not
merged, including a proposed one.

```bash
pitwall agents queue approve T-002
pitwall agents queue cancel T-003
```

### set

`queue set` has two forms. The task form takes one or more `key=value` pairs;
each value is parsed as JSON when it is valid JSON and otherwise stays a string.

```bash
pitwall agents queue set T-001 priority=10
pitwall agents queue set T-002 dependsOn='["T-001"]'
pitwall agents queue set T-002 route='{"provider":"codex","model":"gpt-5.6-terra"}'
```

Settable task keys are `priority`, `title`, `dependsOn`, `mode`, `route`,
`gates`, `merge`, `maxFixRounds`, `brief`, `prompt` and `timeoutSeconds`. A task
id cannot be changed. Changing `dependsOn` revalidates the graph.

The configuration form replaces one section from a JSON file:

```bash
pitwall agents queue set gates gates.json
pitwall agents queue set push push.json
pitwall agents queue set inspection inspection.json
pitwall agents queue set concurrency concurrency.json
```

- `gates` is parsed as a gate configuration and updates `setupHash`; the delivery
  page describes its keys.
- `push` accepts `minTasks`, `warnTasks` and `maxAgeHours`; omitted keys keep
  their defaults, and `maxAgeHours` must be a positive number.
- `concurrency` accepts `maxConcurrency` and `providerConcurrency`, both positive
  integers per key.
- `inspection` is read by the repeated-failure scan; omitted keys keep their defaults.

`queue explain` prints the one rule holding a task: the park reason, the parked
or failed ancestors for a held task, the dependency it waits on, a red base, or
the concurrency limit. It prints `ready` when none of those apply. It never
changes state.

## Shared configuration

The queue's own configuration lives outside the working tree in
`config.json`. To share gate commands, push thresholds, inspection settings and
concurrency limits with a team, commit a small `.pitwall/queue.json` at the
repository root. Only those four sections travel: the queue document, evidence,
merge state, locks and run metadata never do.

```json
{
  "schemaVersion": 1,
  "gates": {"quick": [["uv", "run", "--frozen", "pytest", "-q"]]},
  "push": {"minTasks": 20, "warnTasks": 60},
  "inspection": {"minRepeats": 2},
  "concurrency": {"maxConcurrency": 3, "providerConcurrency": {"codex": 2}}
}
```

`schemaVersion` is `1`; `gates`, `push`, `inspection` and `concurrency` are
objects, and any other top-level key is an error that names the file.

```bash
pitwall agents queue config status [--json]
pitwall agents queue config sync [--trust] [--json]
```

`config status` compares the committed file with this queue's private
configuration. It exits `0` when the file is absent or in sync, and `1` when a
section has drifted or the committed gate commands are untrusted. `--json`
prints `present`, `path`, `drift` (the section names), `untrusted`,
`committedSetupHash` and `currentSetupHash`. `config sync` applies each section
to the private configuration and exits `1` if any was skipped; `--json` prints
`applied`, `skipped` and `path`.

A committed file is untrusted in one place: `gates` names commands that run.
The queue compares the gate command snapshot (`quick`, `full`, `setup` and their
timeouts) with its current `setupHash`. If they differ, `sync` reports
`skipped: gates: gate commands changed (setup <old12> -> <new12>); rerun with
--trust`, applies the other sections and exits `1`. `--trust` is the deliberate
step that accepts the new commands. A pulled file must never make the queue run
new commands by itself; that is why the command-bearing section is the one that
needs consent.

When `queue show` sees drift it prints
`committed configuration differs from this queue (run: pitwall agents queue config status)`
after the overview line.

## Configuration reference

These are the keys `config.json` holds and `.pitwall/queue.json` may carry.
`queue set <section> FILE` replaces a whole section; omitted keys keep their
defaults.

| Section and key | Type | Default |
| --- | --- | --- |
| `gates.quick` | list of argv arrays | empty |
| `gates.full` | list of argv arrays | empty |
| `gates.setup` | list of argv arrays | empty |
| `gates.slots` | integer ≥ 1 | `1` |
| `gates.baseGate` | boolean | `false` |
| `gates.timeoutSeconds` | positive number | `600` |
| `push.minTasks` | integer ≥ 0 | `10` |
| `push.warnTasks` | integer ≥ 0 | `50` |
| `push.maxAgeHours` | positive number | unset |
| `inspection.mode` | `on` or `off` | `on` |
| `inspection.minRepeats` | integer ≥ 1 | `2` |
| `inspection.windowDays` | integer ≥ 1 | `30` |
| `inspection.classMinRepeats` | integer ≥ 1 | `2` |
| `inspection.classWindowDays` | integer ≥ 1 | `90` |
| `inspection.classProjectRepeats` | integer ≥ 1 | `3` |
| `inspection.maxProposed` | integer ≥ 0 | `3` |
| `inspection.registryPath` | non-empty string | `.pitwall/guards.json` |
| `concurrency.maxConcurrency` | integer ≥ 1 | `5` |
| `concurrency.providerConcurrency` | object of harness to integer ≥ 1 | empty |
| `setupHash` | string | written by the queue |

`concurrency.providerConcurrency` limits each named harness; a harness without
an entry uses `maxConcurrency`. `setupHash` is the SHA-256 of the gate command
snapshot; the queue writes it when `gates` changes, and it is not set by hand.

User defaults sit under `[agents.queue]` in `pitwall.toml` (the file
`PITWALL_CONFIG_FILE` names, else `./pitwall.toml`, the same resolution as
`[agents.profiles]`):

```toml
[agents.queue.push]
minTasks = 20
warnTasks = 60
maxAgeHours = 72

[agents.queue.concurrency]
maxConcurrency = 3

[agents.queue.concurrency.providerConcurrency]
codex = 2
```

Precedence, lowest to highest: built-in defaults, then these user defaults, then
the queue's private `config.json` (which `queue config sync` writes), then the
command-line flag (`queue run --max-concurrency`). An invalid user value is
dropped silently, never an error.

`queue show --json` reports where each effective push and concurrency value came
from in `configSources`, with one entry per key under `push` and
`concurrency`:

```json
"configSources": {
  "push": {"minTasks": "user", "warnTasks": "private"},
  "concurrency": {"maxConcurrency": "user"}
}
```

Each value is `default`, `user` or `private`.

## Parking, decisions and answers

A task that cannot continue is moved to `parked` with one of six reason codes,
and its transitive `pending` or `ready` dependents become `held`. Other tasks
keep running. The runner stops only when nothing else is runnable.

| Reason | When it is recorded | Choices accepted by `queue answer` |
| --- | --- | --- |
| `fix_rounds_exhausted` | Red gates used every `maxFixRounds` round. | `retry`, `retry_stronger_route`, `edit_brief:<text>`, `cancel` |
| `merge_conflict` | The merge hit a conflict that was not fixed. | `retry`, `retry_stronger_route`, `edit_brief:<text>`, `cancel` |
| `ask_unanswered` | A dispatch ask has no auto-answer, or the ask bound was reached. | One of the option ids the ask offered, as listed by `queue decide` |
| `base_red` | Base health was red at the integration tip. `retry` keeps the delivered work and retries only the merge; the other three retry reasons start a fresh attempt. | `retry`, `retry_stronger_route`, `edit_brief:<text>`, `cancel` |
| `route_down` | Preflight failed, the executor exited 78, or the attempt's failure was quota, rate or credit; for a route group, also when no member is free (see [Route groups in the queue](#route-groups-in-the-queue)). | `retry`, `retry_stronger_route`, `edit_brief:<text>`, `cancel` |
| `gate_command_needed` | A task needs gates and none are configured; the proposed gates are the detail. | `yes` or `no` |

`queue explain` names the failure kind and rest end for a failed task, such as
`task is failed: quota; rests until 2026-12-10T07:27:00+00:00`.

For `fix_rounds_exhausted`, `merge_conflict` and `route_down`, `retry` dispatches a
fresh attempt, clearing the last attempt's resumable status, delivery sha, gate
rounds and merge state.
`retry_stronger_route` first replaces the route with the task's `fixRoute`, so it
fails if no stronger route is configured. `edit_brief:<text>` replaces the
prompt with the text after the colon and drops `brief`. `cancel` ends the task.
A `base_red` retry keeps its delivered work: it clears only the merge state and
retries the merge. The other three retry reasons start a fresh attempt.

For `gate_command_needed`, `yes` applies the proposed gates to `config.json`,
then retries; `no` cancels the task. For `ask_unanswered`, the choice must be one
of the option ids in the ask. When the task is still `waiting_for_answer` and its
worker is alive, `queue answer` only writes the answer to the dispatch mailbox;
the running worker continues by itself and the task record is not changed. When
the task is parked as `ask_unanswered` and no worker is alive, `queue answer`
writes the answer and returns the task to `pending` with the paused dispatch
recorded, so the next `queue run` resumes that dispatch's ask wait. An ask whose
options include `abort` accepts `abort` like any other offered id. See [the
orchestrator channel](orchestrator-channel.md) for the mailbox contract.

```bash
pitwall agents queue decide
pitwall agents queue decide --json
pitwall agents queue answer T-003 yes
pitwall agents queue answer T-004 retry
pitwall agents queue answer T-005 'edit_brief:Add the missing migration and its test.'
```

`queue decide` lists one entry per parked task and one per live
`waiting_for_answer` task with an open ask. Entries are ranked by how many tasks
the decision unblocks (transitive dependents), then by age, then by task id. Each
entry prints the question, the evidence (the failing command and first error line,
the proposed gates, or the ask options) and a recommendation. The recommendation
comes from the ask's default or first option, recommends `retry_stronger_route`
when a `fixRoute` is set for exhausted fix rounds, and otherwise comes from the
last failure summary for a parked task. `--json` prints the same fields as
objects. With nothing open it prints `no open decisions`.

## since

```bash
pitwall agents queue since
pitwall agents queue since --window 24h
pitwall agents queue since --window 7d --mark
pitwall agents queue since --window last-seen --json
```

`queue since` reports what finished, what is stuck, what is waiting on you and
what the recorded dispatches cost. It reads the queue and the observations usage
ledger only; it never runs a task, a gate or a merge.

`--window` accepts `last-seen` (the default), `24h` or `7d`. `last-seen` starts at
`lastSeenAt` in `queue.json`; before any mark it has no lower bound and covers the
whole recorded queue. `24h` and `7d` are relative to now. `--mark` records the
current time as the next `lastSeenAt`, and is the only write the command makes.

The text report has four parts:

- `merged`: write tasks merged and read tasks succeeded inside the window.
- `stuck`: failed tasks inside the window, plus every task still `parked`
  whatever its age, with its reason.
- `waiting on you`: the open decisions and how many tasks each unblocks.
- `cost` and `pushed`.

Cost is summed from the runtime's per-dispatch usage records over every attempt
and gate round of the task. A task whose dispatches left no usage record shows
`null`, not zero; the total is `null` when no task has a record. The text report
prints `cost: n/a` in that case. `pushed` is always `no`: this command performs
no push. `--json` adds the raw per-task costs and the ten most recent task events.

## push-check

```bash
pitwall agents queue push-check
pitwall agents queue push-check --json
```

`queue push-check` is a local, read-only report. It fetches nothing, pushes
nothing, opens no pull request and changes nothing in CI. It counts distinct task
ids in first-parent merge commits whose subject names a `T-NNN` id, in
`<remote>/<base>..<base>` as of the last fetch. The base is the branch the queue
recorded in `run.json` when it first ran, so the verdict counts against that
branch even when another branch is checked out. It also counts merged tasks that
still sit on the queue's unlanded integration branch.

The remote is the base branch's configured upstream remote, defaulting to
`origin`. When there is no remote-tracking ref, it counts from the start of the
base branch and says so in the detail.

The first verdict row that applies, top to bottom, is printed:

| Verdict | When |
| --- | --- |
| `NOTHING` | Nothing is unpushed. |
| `BLOCKED` | Base health is red at the tip, or the remote ref has commits the base lacks. |
| `LARGE` | At least `warnTasks` merged tasks. This warns; it never blocks. |
| `READY` | At least `minTasks` merged tasks, or the oldest unpushed task is older than `maxAgeHours` when that is set. |
| `NOT YET` | Below `minTasks`. |

The thresholds live under `push` in `config.json`: `minTasks` defaults to 10,
`warnTasks` to 50, and `maxAgeHours` is unset by default. The exit code is always
0, including when the report cannot be built; that error goes to stderr.

## Checks suggestions

`pitwall agents queue checks` reads the repository's files and runs nothing. It
looks at manifests and build files (`pyproject.toml`, `package.json`, a
`Makefile`), CI workflows under `.github/workflows/` and `.forgejo/workflows/`,
pre-commit configuration, lockfiles and marker files such as `ruff.toml`,
`mypy.ini`, `tsconfig.json` or `.eslintrc`, and reports the checks the files show
and the ones that look missing. It never launches a linter, a test runner or a
gate command. The wording is deliberate: the files say this is set up, never
that it works.

The report is printed, and with `--json` it prints the report document. When the
repository has a queue it is also written to `checks-report.json` in the queue
directory; when there is no queue nothing is written. Each suggestion carries a
priority (`important`, `useful` or `optional`), a short title, why it fires, and
one next step. The catalogue is fixed: `no-gates-configured`, `noop-gate`,
`no-test-runner` and `gate-always-red` are important; `no-linter`,
`no-type-check`, `tests-not-in-ci` and `manifest-without-lockfile` are useful;
`no-precommit` and `no-ci-config` are optional. A suggestion that no longer
applies disappears from the next scan.

```bash
pitwall agents queue checks
pitwall agents queue checks --json
```

```bash
pitwall agents queue checks show <key>
pitwall agents queue checks plan <key>
pitwall agents queue checks dismiss <key>
pitwall agents queue checks restore <key>
pitwall agents queue checks off
pitwall agents queue checks on
```

`queue checks show <key>` describes one suggestion: what it found, why it
matters and the one next step. `queue checks plan <key>` adds one `proposed`
read-mode task with source `checks`, whose prompt asks for an investigation and
a plan document. It prints the new task id; the task starts only after
`queue approve <id>`. With no queue, `plan` exits 1 and says a queue must be
created first.

`queue checks dismiss <key>` sets a suggestion aside and keeps it away across
scans; `queue checks restore <key>` brings it back. `queue checks off` hides the
report's suggestions and the marker below; `queue checks on` shows them again.
Neither touches a gate or any other configuration.

### gates proposal

```bash
pitwall agents queue checks gates
pitwall agents queue checks gates --apply
pitwall agents queue checks gates --apply --yes
```

`queue checks gates` prints a gate proposal built only from checks the files
already show: linters and type checkers go to `quick`, the test runner is added
to `full`, and every command already configured keeps its place. `--apply`
writes the proposal into the queue's gate configuration after you confirm. On a
terminal it asks first; with stdin not a terminal it refuses with exit 1 and a
message naming `--yes`, so non-interactive use passes `--yes`. Applying never
removes a configured gate and never runs a command.

### the marker

While at least one important suggestion is open and not dismissed, `queue show`
prints one line on stderr:

```text
checks: 2 important suggestion(s) open
```

`queue checks off` hides the marker, and `queue checks on` shows it again. The
line goes to stderr so it never changes the table `queue show` prints on stdout.

## Repeated failures and guards

Every red row in the gate-run log carries the failing command's name and the
normalized first error line of its output: paths, line numbers, times, ids and
shas removed, secrets redacted. That pair is the signature, so the same failure
in two worktrees or on two commits is one signature. An incident is one task's
red, fix, red loop; a task that fails three times in a row is still one
incident, not three.

A failure is proposed when the same signature has two incidents inside 30 days,
or when a class and area pair reaches two incidents in 90 days or three across
the project. The class is the failing gate command's name and the area is the
top-level path where the failing task changed the most files. At most three
inspection proposals are `proposed` at once; a signature beyond the cap waits
for the next scan and nothing is dropped. A cancelled proposal rejects its
signature until that signature's incidents double the count it had when it was
cancelled. `queue inspection snooze <id> --days 14` holds one proposal; when the
snooze expires and the failure still repeats, a later scan proposes it again.

A proposal is an ordinary task in the `proposed` state with source `inspection`
and a title naming the signature. It starts only after `queue approve <id>`;
`queue cancel <id>` rejects it. Approving a proposal never changes the gate
configuration.

```bash
pitwall agents queue inspection
pitwall agents queue inspection snooze T-004 --days 14
```

`queue inspection` forces a scan now and lists the open repeated failures and
the proposals the scan added; the runner scans by itself at most hourly.
Inspection mode is `on` by default. To turn the whole scan off, write a section
file and set it:

```bash
pitwall agents queue set inspection inspection.json
```

```json
{"mode": "off"}
```

### the guard registry

Guards live in `.pitwall/guards.json`, a tracked file (the `registryPath`
inspection setting names another path if needed). One entry per guard holds its
id, title, one-sentence explanation, kind, what it guards against, the task that
built it, its date and `active` or `retired`. A guard's kind is `gate` (a test
written red first), `instruction` (one line in the file the brief names) or
`nothing`.

The guard task never writes the registry. When an inspection task merges, the
runtime reads the task's validated `guard-report.json` and records the entry
through the merge path, as a task with source `runtime`. A task whose delivery
changes the registry file itself is refused at merge, because only the runtime
writes it. The entry lands with the rest on
`queue land`. Entries are never deleted: `queue guards retire <id>` marks one
`retired` and keeps it.

```bash
pitwall agents queue guards
pitwall agents queue guards --json
pitwall agents queue guards retire guard-x
```

`queue guards` lists every entry with its kind, state and measures. The
measures of a gate guard (caught n of m runs, last red) are computed from the
gate-run log each time the registry is shown and are never written back.

### a guard that did not hold

A guard did not hold when its original signature, or its class and area, return
after the guard merged. That shows up as one important item per guard, keyed
`guard-did-not-hold:<guard_id>`, in `queue checks` and on the board. It stops
nothing: the gates and the runner behave exactly as before.

A gate guard has to run. Its report names the gate command that runs its new
test. If a configured gate already runs that command, the guard is enforced when
it merges. If none does, the task parks as `gate_command_needed` with the
decision "add this gate command"; answering yes adds that argv to the `quick`
gates and never removes a configured gate. Approving the proposal does not cover
that configuration change. A missing or invalid `guard-report.json` parks the
task as `guard_report_invalid` with decisions to retry it or skip it.

## The board

`queue board` serves a page about the queue and its decisions from the command
itself. It runs in the foreground like `queue run`: there is no daemon, nothing
stays listening after it stops, and Ctrl-C exits 0. It reads the same files as
the commands and writes only through the same functions and locks, so the page
and the terminal cannot disagree.

The page has five views:

| View | Content |
| --- | --- |
| Board | tasks as cards in columns by state, each with its route, round and dependencies |
| Graph | the dependency graph drawn from the queue |
| Decisions | the ranked list from `queue decide`, with evidence, a recommendation and Answer buttons |
| Checks | the `queue checks` report and suggestions, the guards with their measures, open repeated failures and "guard did not hold" items |
| Since you left | the `queue since` report as text |

There are no cost views.

The page's buttons call the same functions as the commands: approve and cancel a
task, answer a decision, dismiss or restore a suggestion, and snooze an
inspection proposal.

Each start makes a random key. The page reads it from the URL fragment and sends
it in an `X-Board-Key` header, then clears the fragment from the address bar; a
request needs a Host header naming the loopback address, and a write also needs
the page's own Origin. The key is never printed unless `--print-key` is given,
and the printed address never contains it.

The server binds 127.0.0.1 only and there is no host option. It is not for
exposure beyond this machine.

```bash
pitwall agents queue board
pitwall agents queue board --port 8765 --no-browser --print-key
```

`--port 0`, the default, picks a free port. `--no-browser` skips opening the
default browser; when no browser can be opened the command says so.

## MCP tool and skill

An MCP server running for the orchestrator role exposes the `queue` tool with two
operations. `show` returns the stored queue document plus the effective
configuration. `add` takes a `tasks` array, validates it exactly like
`pitwall agents queue add --file`, and returns the assigned ids. The tool does
not run, answer or cancel anything; those stay on the CLI. Specialist roles do
not get the tool.

The `## Project queue` section of the
[subagent model routing skill](../../plugins/claude/skills/subagent-model-routing/SKILL.md#project-queue)
tells an orchestrating session to add tasks from a JSON file, start the runner as
a background job, block in `queue wait`, use `queue explain` and `queue decide`,
and keep the queue directory on one machine.

## Integration branch workflow

For a write task with `merge`, the runner delivers a commit, runs the configured
gates, merges onto the integration branch, and gates the new tip. The base branch
does not move during the queue run.

```bash
pitwall agents queue set gates gates.json
pitwall agents queue run
git log --oneline --first-parent pitwall-queue/<queue-id>
pitwall agents runs land
pitwall agents queue push-check
```

Review the integration branch before landing. `pitwall agents runs land` is the
only step that moves the base branch: it lands onto the branch the queue
recorded in `run.json` when the queue first ran, and refuses from any other
checkout (`the checkout at <path> is not on <base>`), moving nothing. It
requires a clean checkout on that base branch, fast-forwards when the base has
not moved, and first merges and gates a moved base before fast-forwarding. It
also refuses while the base is behind or has diverged from its upstream
tracking ref as of the last fetch, naming the ref and the counts, so pull first
and then land. A conflict or a red tip leaves the base untouched. After a
successful land it
removes the integration branch and its worktree; the next run creates a fresh
branch from the new base. When more than one queue integration branch exists,
pass `--queue-id <queue-id>` to `runs land`. Nothing in this workflow pushes.

A land that moved the base also frees the task worktrees behind the delivery:
an owned task worktree is removed when the task's run has finished, the
worktree is clean, no merge, rebase, cherry-pick, revert, sequencer operation
or bisect is in progress, and the delivery is merged into the base or the
branch holds no commit beyond the base it started from. Its owned
`pitwall-agents/<id>` branch is deleted and the task records
`worktreeRemovedAt`. Everything else stays: a running, paused or waiting task,
a dirty worktree, an operation in progress, an unmerged delivery, and every
worktree Pitwall does not own. The land output names each removed or kept
worktree, and `pitwall agents worktrees prune` applies the same rule on demand
(see [delivery](delivery.md#worktrees)).

### Using a git-flow branch model

A queue and git-flow sit side by side when the queue lives on a long-lived
branch instead of `main`:

- Start the queue on `develop`, so its integration branch is created from
  `develop` and every task merge is recorded there.
- Pull `develop` before landing. `runs land` refuses while `develop` is behind
  or has diverged from `origin/develop` as of your last fetch, and the queue
  never fetches, so bringing `develop` up to date is your step.
- Land on `develop` with `pitwall agents runs land`; it refuses from `main` or
  any other checkout.
- Make releases with your own `git flow release` steps after landing. The queue
  has no release step and moves no tag.
- Do not register `pitwall-queue/` or `pitwall-agents/` as git-flow branch
  types. They are the queue's working branches, not release branches.
- git-flow's push options are your own publishing step, never the queue's. The
  queue never pushes; `push-check` only reports what is unpushed.

The division of work is the same in any branch model:

| The queue does | You do |
| --- | --- |
| Lands each merged delivery on the base branch, fast-forwarding it and refusing while the base is behind or divergent. | Fetch and bring the base branch up to date; decide when a landing happens. |
| Records evidence for the landed commit and writes `land.completed` or `land.refused`. | Read the evidence and the land status; act on a refusal. |
| Nothing about publishing: it never pushes and never fetches. | Push the base branch and your working branches. |
| Nothing about pull requests: it merges onto the local integration branch only. | Open, review and merge pull requests in your forge. |
| Nothing about tags: it moves no tag. | Tag the landings you release. |
| Nothing about releases: releases are not a queue step. | Run your release process (for git-flow, `git flow release`) after landing. |

## Worked example

```bash
cat > queue-tasks.json <<'JSON'
{
  "tasks": [
    {
      "title": "Map the HTTP routes",
      "mode": "read",
      "priority": 5,
      "route": {"provider": "codex", "model": "gpt-5.6-terra"},
      "prompt": "List every HTTP route and the module that serves it."
    },
    {
      "title": "Check the route docs",
      "mode": "read",
      "dependsOn": ["T-001"],
      "route": {"provider": "codex", "model": "gpt-5.6-terra"},
      "prompt": "Compare the route list with the agent documentation and name gaps."
    }
  ]
}
JSON

pitwall agents queue add --file queue-tasks.json
pitwall agents queue show [--json]
pitwall agents queue run
```

To wait without spending tokens while the run continues:

```bash
pitwall agents queue wait --timeout 600
pitwall agents queue explain T-002
pitwall agents queue decide
pitwall agents queue since --window 24h --mark
pitwall agents queue doctor
```

If the queue parks a task, read `queue decide`, then answer it:

```bash
pitwall agents queue answer T-002 retry
pitwall agents queue run
```

## Limits

- The queue locks and run leases are files on one host. A queue directory shared
  across machines is unsupported, and `queue doctor` says so.
- The queue is not a security boundary. An executor runs as the maintainer's OS
  user and can write any file that user can, including the queue, evidence,
  merge state and base health files. The before-and-after comparison and
  validation on read catch mistakes and ordinary tampering, not a hostile
  process with the same account.
- The push guard is a guard, not a boundary. It points the executor's
  `core.hooksPath` at a private refusing hook, but `git push --no-verify`,
  unsetting the variables, or using the maintainer's own credentials gets past
  it. A real boundary needs credentials the executor does not hold, or branch
  protection on the remote.
- Cost covers only dispatches that left usage records. A task run by a dispatch
  with no usage record shows `null`, not zero, and the total is `null` when no
  task has a record.
- The queue never pushes, opens a pull request or changes CI. `runs land` moves
  the local base branch; publishing it is the operator's step.

### Inspect a dispatch

Use `pitwall agents runs show <dispatch_id> --decision` to check the current
artifact and completion evidence. The default view retains the raw run record.
If reporting was deferred, restore access to the configured ledger and run
`pitwall agents runs repair-ledger <dispatch_id>`. Repair reconciles staged
events without launching a provider. Cleanup retains the run until repair.
