# Project queue in Agent Routing — design

Status: draft, awaiting the maintainer's approval of the full document.

## 1. Intent

The maintainer wants Pitwall to give the benefits Ravenseat gives, built into what Pitwall already
does, with no second tool beside it. Ravenseat (https://github.com/vegardjorg/ravenseat, MIT,
v0.22.1, Node, by another author) is a Claude Code plugin that keeps a project's plan and task queue
in files, runs each task in its own worktree, runs the project's checks on each delivered commit,
sends a failed check back for a fix round, merges passing work one change at a time, and collects
what needs a human into a ranked list so only blocked work waits.

Pitwall does the dispatch half already: the orchestrating Claude session sends work to non-Claude
executors through shims, worktrees, a mailbox and a dependency scheduler. It lacks the delivery half:
nothing carries a plan between runs, a `verify` result holds back the task's dependents but is not
tied to a commit and never opens a merge, a failed check does not start a fix, merging is manual
(`runs apply`), and a task that cannot go on is not separated from the rest.

The result the maintainer wants: describe a project to the orchestrating session, let the queue run
for hours, and come back to merged and verified work plus a short ranked list of decisions.

Benefits to carry over, from Ravenseat's README:

| # | Benefit | Where it lands |
| --- | --- | --- |
| 1 | Plan and tasks survive chat compaction and restarts | Stage 2 |
| 2 | The queue starts eligible tasks by dependency and priority | Stage 2 |
| 3 | One worktree and branch per task | Exists (`workspace.py`) |
| 4 | Checks run by the orchestrator on the exact delivered commit; only that record opens a merge | Stage 1 |
| 5 | A failed check starts a fix round; still failing becomes one decision | Stage 1 and 3 |
| 6 | Merges happen one at a time, gated, resumable after a crash; nothing is pushed | Stage 1 |
| 7 | A task needing judgment parks that task and its dependents; other work continues | Stage 3 |
| 8 | Decisions ranked by what they unblock, with a recommendation | Stage 3 |
| 9 | "What happened while I was away" and cost per task | Stage 3 |
| 10 | A local verdict on whether a batch of merged work is worth pushing | Stage 3 |
| 11 | The project's existing checks found and proposed as gates; prioritized suggestions for what to add | Stage 4 |
| 12 | The same failure repeating is noticed and one guard against it is proposed; guards are recorded and measured | Stage 5 |
| 13 | A local web board: kanban, dependency graph, decisions with Answer buttons, a Checks tab, "since you left" | Stage 6 |

## 2. Goals, non-goals, anti-goals

Goals: the thirteen benefits above, in Python, inside `pitwall.agents`, stdlib only, with no daemon
and no database (the existing scheduler's stance, `docs/agents/architecture.md`).

Non-goals, each with its reason:

- Porting Ravenseat's Node code, plugin manifest, board code, or CLI surface. The reason is the
  single-project rule: one Python package, one version, one CI. The board is rebuilt in Python and
  static files (section 10), not copied.
- Claude Code subagents as workers. Executors are the non-Claude harnesses Pitwall already routes to.
- Cloud sessions, Windows support, and Ravenseat's lite and full modes. Pitwall is local, Linux and
  macOS, with one mode.
- Anything added to CI: no CI watch after a push, no draft pull request per batch, no change to
  `ci.yml`. The maintainer decided this (section 12). The queue's gates run locally.
- A spend limit that stops new starts, in dollars or in plan headroom. The maintainer decided this
  (section 12), and it keeps the subscription-usage design's rule that usage never refuses a dispatch.
- The orchestrator pushing on its own, in any mode. Nothing pushes unless the maintainer asks.
- Cost views on the board. Cost stays in the text report (`queue since`).

Anti-goals, any of which makes this a failure even if it works:

- Claude writes the code. The queue dispatches to non-Claude executors only, and the host
  boundaries in `workflow.py` stay.
- An executor commits, merges or pushes. The runtime makes delivery commits; the runtime merges;
  nothing is pushed unless the maintainer asks.
- A second state store beside the run store, a second lock implementation beside `RepositoryLock`
  and the workflow file lock, or a second dispatch path beside `_execute_task`.
- A change that makes existing workflow documents stop validating or behaving as they do.

## 3. Constraints

From `AGENTS.md` and the current code:

- Python 3.14 only. New code lives under `src/pitwall/agents/`, imports no broker, `pitwall.db`,
  fastapi, asyncpg, redis, arq, textual, runpod, mcp or prometheus_client, and passes
  `tests/test_startup_imports.py`, `tests/agents/test_dispatch_import_weight.py` and
  `tests/test_agents_import_direction.py`.
- State goes under `state_root(env)` (`~/.local/state/pitwall/agents`, relocatable with
  `PITWALL_AGENTS_STATE_HOME`), written through `atomic_write_json` with private modes.
- Isolated mode rejects a dirty source worktree (`DirtySourceError`), so no queue state may live
  uncommitted in the repository tree. The one file in the tree is the guard registry (section 9.3),
  which changes only through commits the runtime makes on the integration branch.
- `AgentsSettings` in `src/pitwall/config.py` forbids unknown keys and `profiles_toml.py` rewrites only
  `[agents.profiles...]`, so queue settings do not go in `pitwall.toml` (section 5.2).
- `docs/agents/architecture.md` says the runtime has no daemon and no web UI, and
  `docs/agents/workflows.md` says the same of the workflow runner. Stage 6 amends the architecture
  statement in the same change to say the board is an optional foreground command; the workflow runner
  statement stays true.
- Verification commands are argv arrays, never shell strings (`_normalize_verify`).
- Subagent-written data is untrusted input; every document the queue reads from a task directory is
  schema-validated on read, as the mailbox does.
- Tests are hermetic: no live providers, no live credentials. Docs, tests and `CHANGELOG.md` change
  in the same change as the code. No legacy names (`AGENTS.md`).

## 4. Approaches

| Approach | Verdict |
| --- | --- |
| A. Add the missing layers inside `pitwall.agents`, in three stages, reusing the run store, locks, mailbox, scheduler and worktrees | Chosen by the maintainer |
| B. Run Ravenseat's Node plugin beside Pitwall and bridge them | Rejected. Adds Node to a Python-only project, creates two state stores, and its tracks are Claude Code agents, so Claude would implement |
| C. Stage 1 only (verified delivery, no persistent queue, no decisions) | Not a separate option: it is the first milestone of A |

Ravenseat's `ARCHITECTURE.md` is a source of design lessons, not code. Where this document borrows an
idea it says so; nothing is copied. If any Ravenseat text or code is ever copied, `NOTICE` must carry
its MIT notice, as Ravenseat's own `NOTICE` does for Test Double.

## 5. Stage 1 — verified delivery

Scope: a write task that runs in an isolated worktree can be delivered, checked on the exact commit,
fixed when the check fails, and merged. It works for tasks in today's workflow documents and is the
base the queue in Stage 2 reuses.

### 5.0 Base commit and dependents (my call)

A queue or a workflow run that uses `merge` pins a base commit when it starts and creates the
integration branch from it (section 5.4). Every worktree it creates is given that base explicitly, the
way `--routing-base` already works, so the dirty-source rule never applies to the maintainer's
checkout and edits he makes there while the queue runs do not leak in. A task with dependencies is
ready only when every dependency that writes is `merged`, and its worktree branches from the
integration tip at that moment, so it sees its dependencies' files. A read-only dependency is ready when
it has `succeeded`, as today. Independent write tasks branch from the integration tip current when
they start.

### 5.1 Delivery commit

Today a finished isolated run leaves a worktree, patches and a changeset, and "no child changes are
auto-committed". Evidence needs a commit sha, and the executor must not be the one that commits. After
the executor exits, the runtime commits what the worktree holds (tracked, untracked and deleted files,
by the existing changeset capture rules) on the task branch `pitwall-agents/<dispatch-id>` with a fixed
author, and records `deliverySha`. A run with no changes records "nothing delivered" and no gate runs.

### 5.2 Gates and evidence

Gate commands come from configuration, not from the executor: `quick` (every delivery and every merge
tip) and `full` (the base, section 5.5), each a list of argv arrays plus a timeout, and an optional
`setup` list (argv arrays) run in a fresh worktree before its gates, for what a new checkout lacks
(a virtual environment, installed packages). A task may name extra commands, but cannot remove
configured ones (my call).

Where the configuration lives (my call). `pitwall.toml` is not used. `profiles_path` resolves one file
for the whole user (`PITWALL_CONFIG_FILE`, then `./pitwall.toml` in the current directory, then
`~/.config/pitwall/pitwall.toml`), so one gate table would serve every repository, or would dirty the
source checkout the isolated mode refuses to start from. The `[agents]` settings model also forbids
unknown keys, and the TOML writer in `profiles_toml.py` rewrites only `[agents.profiles...]`. Instead:

- A queue keeps its configuration in `config.json` beside `queue.json` in the queue state (section
  6.1): gates, push, inspection and checks settings. It is set with `queue set gates ...`,
  `queue set push ...` and the like, and by `queue checks gates --apply`. Each write goes through
  `atomic_write_json` and takes a new snapshot of the gates with a new `setupHash`.
- A workflow run takes its gates from `defaults.gates` (and per-task `gates`) in the workflow
  document, snapshotted into the workflow state when the run starts.
- The runtime never reads gate configuration from a task worktree or from a file the executor can
  reach through its worktree, so an executor cannot edit its own gates. A later edit to a source file
  changes nothing.

Gate runs go through one gate slot per repository, default 1 and configurable. Gate commands share
machine resources the runtime cannot see (the test database on port 5444, caches, ports), so by
default they run one at a time while executors keep running in parallel (my call).

The runtime runs the gates itself, in the task's worktree, after the executor has exited, and appends
one entry to a per-repository evidence store under the state root:

| Field | Rule |
| --- | --- |
| `sha` | HEAD at the start of the run; the run is void if HEAD moved |
| `clean` | no uncommitted tracked change at the start |
| `kind` | `quick`, `full` or `merge-tip` (a `quick` run on a new integration tip, after a merge) |
| `commands` | argv, exit code, wall time, truncated output (the existing verification record shape) |
| `setupHash` | hash of the gate configuration; a changed configuration needs a new run |
| `writer` | always `orchestrator`; the runtime writes it after the commands exit |
| `taskId`, `dispatchId`, `round` | which task, dispatch and fix round produced the commit; for `merge-tip`, the task being merged |
| `at` | UTC time of the run |
| `changedPaths` | the paths the delivery commit changed, relative to its base |

The newest entry for a sha and kind decides, so a later red run beats an earlier green one. The store
is append-only and capped (200 entries). The runtime compares the store before and after the gate
commands and, if it changed underneath, restores it and records the run red with `tampered: true`. A
merge reads only this store; an executor's own report or `verification.json` counts for nothing.

Stages 5 and 6 need history longer than a cap that exists to keep merge decisions fast. So each gate
run also appends one small row to an uncapped `gate-runs.jsonl` beside the store: `at`, `taskId`,
`round`, `kind`, the failing command's name and normalized first error line (or none when green), the
top-level paths of `changedPaths`, and the sha. It holds no output. Rows older than 400 days move to an
archive file. Signatures, incidents, measures and "runs since built" (section 9) are computed from this
log and never from the capped store (my call). Two cases get fixed values: a merge conflict records the
class `merge-conflict` with the conflicting paths as its area, and a red `merge-tip` run belongs to the
task being merged.

The store guards against claims and casual forgery. Executors run as the maintainer's OS user, so it is
not a security boundary; the documentation says so in the same words Ravenseat's `ARCHITECTURE.md` uses.

### 5.3 Fix rounds

When a gate is red, the runtime starts a fix round: a new dispatch, with its own dispatch id so run
records stay one per dispatch, that adopts the task's existing worktree and branch instead of creating
new ones. Today a worktree and branch belong to the dispatch that created them
(`pitwall-agents/<dispatch-id>`, `BranchCollisionError` otherwise) and resume works only on paused runs,
so this needs a new workspace capability: an adopt request that names the owning task, moves the
recorded owner to the new dispatch id under the repository lock, and keeps the branch name from the
task's first dispatch (my call). The round's prompt carries the failing command's output. Rounds are
bounded (default 3, configurable). The fix route defaults to the task's route and can be set to a
stronger one (`fixRoute`). Each round ends in a new delivery commit and a new gate run. When the rounds
are exhausted the task ends `verification_failed` in a workflow and `parked` in a queue (section 6.2)
with the last failure attached; Stage 3 turns that into a decision. Retry on timeout and transport
error stays as it is.

### 5.4 Serial merge

Only the runtime merges, one change at a time per repository, under a merge lock built on the
existing repository lock. The target is an integration branch named
`pitwall-queue/<queue-or-workflow-id>`, created from the base commit in a worktree owned by the runtime
(decided by the maintainer, section 12). Steps: refuse if git has a merge, rebase or cherry-pick in progress;
merge the task branch; run `quick` on the new tip; record evidence; mark the task merged only when the
task tip is contained in the integration tip. A conflict is not auto-resolved; the task goes back for a
fix round that merges the integration tip into the task branch, and fails or parks if rounds run out.

`queue land` (or `runs land` for a workflow run) is the controller's step from the integration branch to
the base branch. If the base has not moved it fast-forwards. If it has, the runtime first merges the
base into the integration branch under the merge lock and gates the result, then fast-forwards. After a
land the integration branch is removed, and the next merge creates a new one from the new base
(my call). Merges use `--no-ff`, so each merged task is one first-parent merge commit; section 7.4
counts them.

Each step is written to a per-task merge state file as it starts and ends. `merge --resume` continues a
merge a crash cut off. The state file is the reason a half-done merge cannot make the next merge commit
the wrong work, the first failure Ravenseat's `ARCHITECTURE.md` section 3 records.

### 5.5 Base health

After each merge the `full` gates may run on the integration tip (a configured option). A red tip
records base health red and the runtime refuses further merges until a task that repairs it merges or the
maintainer clears it. This is Ravenseat's base gate, and the reason is the same: two branches can each
be green and break the base together.

### 5.6 Pushes

The queue never pushes, and nothing in the runtime calls `git push`. Executors are told not to push.
As a guard against mistakes, the runtime injects `GIT_CONFIG_COUNT` and `GIT_CONFIG_KEY_n` into the
executor's environment so `core.hooksPath` points at a queue-owned directory whose `pre-push` hook
fails. That needs no change to the maintainer's repository configuration. It is not a boundary:
`git push --no-verify` or unsetting the variables gets past it, and the documentation says so. A real
boundary needs credentials the executor does not hold, or branch protection on the remote.

### 5.7 Commands and workflow schema

`pitwall agents runs deliver <dispatch-id>` (commit, gate), `runs merge <dispatch-id>` and
`runs merge --resume`, and `runs evidence <sha>` expose the steps on a single run. Workflow task
definitions gain optional `gates` and `merge` fields so a graph can use them. Both are additive;
documents without them validate and run exactly as today. Workflow state gains per-task `deliverySha`,
`gateRounds` and `mergeState`.

`verify` keeps its meaning and its record for a task with neither `gates` nor `merge`. For a task with
either, its `verify` commands are folded into that task's extra gate commands, so they produce
evidence and take part in fix rounds, and there is one check mechanism, not two (my call).

States: workflows keep their states, including `blocked` (an upstream task failed; terminal, as
today). A task with a `merge` policy adds `merged` to the terminal-success states for that task only.
Exhausted fix rounds end `verification_failed`, an existing failure state. No existing state changes
meaning.

## 6. Stage 2 — the persistent queue

### 6.1 State

One queue per repository, keyed by the repository's common git directory, under
`state_root/queues/<repo-key>/`: `queue.json` (tasks), `plans.json` (optional grouping of tasks under a
named objective), `config.json` (gates, push, inspection and checks settings, section 5.2), the evidence
store, `gate-runs.jsonl` and merge states from Stage 1, `checks-report.json` and `inspection.json`
(Stages 4 and 5), and a queue lock. It is outside
the working tree on purpose (section 3). Writes use `atomic_write_json`, keep a `.prev` copy of the last
good file, and stop on a corrupt file with the restore hint instead of repairing it.

### 6.2 Task record

`id` (`T-001`), `title`, `brief` (the prompt, or a file inside the repository), `dependsOn`, `priority`,
`mode` (`read` or `write`), `route` (provider, model, effort, or a named route), `gates` additions,
`maxFixRounds`, `state`, attempts, `deliverySha`, `mergedSha`, `cost`. The queue has its own state
names so that nothing in the workflow runner changes meaning: `proposed` (a task a checks suggestion or
an inspection scan suggested; it never starts until `queue approve`), `pending`, `ready`, `running`,
`waiting_for_answer`, `delivered`, `gated`, `merged`, `parked` (needs a decision; resumable), `held`
(a dependency is parked or failed; resumes when it clears), `cancelled`, `failed`. Terminal success is
`merged` for a write task and `succeeded` for a read task. A queue task runs through the same
`_execute_task` path and the same attempt records, and the queue translates the workflow runner's
states at its boundary (my call).

### 6.3 Runner

`pitwall agents queue run` is the existing scheduler with a different task source: instead of one
immutable workflow document, it re-reads the queue each cycle, picks ready tasks by dependency and
priority up to `maxConcurrency` and the per-provider limits, and executes each through the same
`_execute_task` path. It stays foreground and single-scheduler per queue (the workflow runner lease).
The orchestrating session starts it as a background job, and `queue wait` blocks without cost until a
decision, a red base or an empty queue needs the session, which is the pattern Claude Code already
re-invokes on. Restarting the runner resumes from the file; a task found `running` with a dead runner
is re-entered as the scheduler already does for paused dispatches.

The default `maxConcurrency` is 5, the cap the maintainer already works under. This is a configurable
default, not a hard limit.

### 6.4 Commands

`queue add --file tasks.json`, `queue show`, `queue set <id> ...`, `queue set gates|push|inspection ...`
(the queue's `config.json`), `queue approve <id>` (moves a `proposed` task to `pending`),
`queue cancel <id>` (any task, including a proposed one; a cancelled proposal stays rejected, section
9.2), `queue run`, `queue wait`, `queue explain <id>` (why a task stands where it does, from the rules the
runner starts by), `queue doctor` (state file, locks, orphaned worktrees, stale temporary files;
it reports and never deletes). An MCP tool and a skill let the orchestrating session add and read tasks
in plain language; the project controller's caller-keyed admission is used for the dispatches the
queue makes on the session's behalf when it runs under a controller.

## 7. Stage 3 — parking, decisions, away summary

### 7.1 Parking

A task that cannot go on becomes `parked` with a reason code: fix rounds exhausted, merge conflict not
fixed, an ask with no auto-answer, red base, a route that is down. Its transitive dependents become
`held`. Everything else keeps running. The runner stops only when nothing is runnable.

### 7.2 Decisions

`queue decide` lists open decisions, ranked by the number of tasks each one unblocks (its transitive
dependents), then by age. Each entry carries the question, the evidence (failing command and output, or
the ask's options), and a recommendation. A recommendation comes from the executor's own offered choices
for an ask, and from the last failure summary for a parked task; the orchestrating session may replace
it. `queue answer <id> <choice>` records the answer through the existing mailbox for asks, or sets the
task's next step (retry with a stronger route, edit the brief, cancel) for a parked task, then the
runner picks the task and its dependents up again.

### 7.3 Away summary and cost

`queue since [--window ...]` reports tasks merged with passing checks, tasks stuck, decisions waiting,
and spend since the last seen mark, plus a line saying whether anything was pushed (always no). Cost
per task is read from the per-run usage the runtime already records (`session_usage.py`, `token_usage.py`)
and summed across every attempt and fix round of a task.

### 7.4 Push verdict

`queue push-check` is a local, read-only report. It fetches nothing, pushes nothing, opens no pull
request and changes nothing in CI. It counts merged tasks, one per first-parent `--no-ff` merge
commit with distinct task ids, in `<remote>/<base>..<base>` as of the last fetch, and also reports how
many merged tasks still sit on an unlanded integration branch. It prints one verdict, the first row
below that applies, top to bottom (my call):

| Verdict | When |
| --- | --- |
| `NOTHING` | nothing unpushed |
| `BLOCKED` | base health is red at the tip, or the remote ref has commits the base lacks |
| `LARGE` | at least `warnTasks` merged tasks; push recommended, a warning and never a block |
| `READY` | at least `minTasks` merged tasks, or the oldest unpushed task is older than `maxAgeHours` when that is set |
| `NOT YET` | below `minTasks` |

Keys live under `push` in the queue's `config.json`: `minTasks` (10), `warnTasks` (50), `maxAgeHours`
(unset). The defaults are Ravenseat's (my call). The exit code is 0 for every verdict. A base branch with no
remote-tracking ref reports counts since the queue started and says there is nothing to compare to.

## 8. Stage 4 — checks advice

### 8.1 The report

`queue checks` reads files and runs nothing: not a test, a script, a workflow or a gate. It reads
`pyproject.toml`, `package.json`, `Makefile` targets, `.github/workflows/`, `.forgejo/workflows/`,
pre-commit configuration, lockfiles and marker files for linters, type checkers and test runners, the
queue's own gate configuration, and `gate-runs.jsonl` (which gates ran red or green). It writes
`checks-report.json` under the queue state. A card says "the files say this is set up", never "this
works". With no queue for the repository it prints the report and writes nothing, and `queue checks
plan` then says a queue must be created first.

The report has two parts: what the project already has for checking its code, and suggestions, each
with a key, a priority (important, useful, optional), why it matters, and a next step. Suggestions
are advice. The gates, the merge rules and every other guard behave the same whether the report is
read or not.

### 8.2 Acting on it

| Command | Effect |
| --- | --- |
| `queue checks show <key>` | what a suggestion's investigation and plan would cover |
| `queue checks plan <key>` | adds a `proposed` read-mode task (source `checks`) that investigates the suggestion and writes a plan as its output; it starts only after `queue approve`. Its output is a document for the maintainer and the orchestrating session to read. It is not ingested: any follow-up tasks are added with `queue add` |
| `queue checks dismiss <key>` / `restore <key>` | set a suggestion aside, or bring it back; a dismissed card stays away |
| `queue checks gates [--apply]` | proposes the project's existing checks as `quick` and `full` gates; `--apply` writes them into the queue's `config.json` (section 5.2) after the maintainer approves, never removes a configured gate, never runs one |
| `queue checks off` / `on` | hide or show the report and its tab; no guard is touched |

Nothing changes without the maintainer: a proposal waits, and the one write (`--apply`) asks first.
Stage 1 needs gate commands before anything can be delivered. Until Stage 4 exists they are set by
hand (`queue set gates`, or `defaults.gates` in a workflow document); `queue checks gates` then finds
and proposes them from what the project already has. A red marker shows while an important
suggestion is open, and can be turned off.

The catalogue of suggestions (for example no type check, tests present but not run in CI, a manifest
without its lockfile, gates that check nothing such as `true` or `exit 0`) is left to the builder
(section 13); Ravenseat's `docs/checks.md` is the model for its shape.

## 9. Stage 5 — repeated failures and the guard registry

### 9.1 Signatures and incidents

Every red row in `gate-runs.jsonl` (section 5.2), including a failed fix round, carries the failing
command's name and the normalized first error line of its output: paths, line numbers, times, ids and
shas removed, secrets redacted. That is the signature, so the same failure in two worktrees or on two
commits is one signature. An incident is a task: one task's red, fix, red loop counts once. At
`minRepeats` incidents (2) within `windowDays` (30) a signature becomes one proposal. The defaults are
Ravenseat's (my call).

### 9.2 Proposals

A proposal is an ordinary queue task in the `proposed` state with `source: inspection`, a title that
names the signature, and a brief to build the cheapest guard that works. It has a normal task id; no
separate id scheme exists (my call). At most three inspection proposals are `proposed` at a time; a
full cap leaves a due signature waiting for the next scan and drops nothing. Checks suggestions
(section 8) are separate and do not share the cap.

| Command | Effect |
| --- | --- |
| `queue approve <id>` | moves the proposal to `pending`; the runner builds it like any task |
| `queue cancel <id>` | rejects it; the signature stays rejected until its incidents in the window double |
| `queue inspection snooze <id> [--days 14]` | holds it, then proposes it again if it still repeats |

A proposal is never built without the maintainer's yes and is never auto-accepted. The guard kinds are
a gate (a test written red first), an instruction line in the file the brief names, or nothing.
Ravenseat also has a review checkpoint kind; Pitwall has no reviewer stage, so it is not offered (my
call). `inspection.mode off` turns the whole scan off.

A gate guard has to run. Gate commands come only from the snapshotted configuration, which an executor
cannot edit (section 5.2). So a guard task states in its report which gate command runs its new test.
If an existing gate already does, the guard is enforced when it merges. If none does, the task parks
with a decision "add this gate command", and answering yes runs `queue set gates` with that command
(my call). The approval of the proposal does not cover a configuration change.

### 9.3 The registry

A tracked file, default `.pitwall/guards.json` (configurable, my call), holds one entry per guard: id,
title, one-sentence explanation, kind, what it guards against, the task that built it, the date, and
`active` or `retired`. "What it guards against" stores both the original signature and its class and
area (section 9.4), and, for a gate guard, the guard's own gate command and test identifier (my call).
The guard task never writes the registry: the runtime adds the entry after the task merges. That keeps
guard tasks parallel, the reason Ravenseat's orchestration guide gives for the same rule. `queue guards`
lists the registry and `queue guards retire <id>` retires an entry without deleting it.

Registry changes (a new entry, a retirement) are runtime commits made through the merge path of
section 5.4 as a task with `source: runtime`. They take the merge lock, create the integration branch
when none exists, run the `quick` gates on the new tip like any merge, and land with the rest on
`queue land` (my call).

Measures are computed when the registry is shown, from `gate-runs.jsonl`, and never written back, so
the file does not change on every run. A gate guard's "caught N times since built" is the number of red
rows after its merge whose failing command and test match the guard's own; "runs since built" and
"last red" use the same match.

### 9.4 Class and area, and a guard that did not hold

Ravenseat counts repeats on a failure class and an area using a log of review findings. Pitwall has no
review stage, so there is no such log. Here the class is the name of the failing gate command and the
area is the top-level path where the failing task changed the most files (my call). A class and area
is due at 2 incidents in 90 days, or 3 across the project. A guard did not hold when the guard's
original signature, or its class and area, return after the guard's merge. An entry with only a
signature is matched by signature; one with a class and area, by class and area. That is reported as
an important item in `queue checks` and on the board. It stops nothing.

State is `inspection.json` under the queue state (snoozes, rejections, the last scan), rebuilt from
`gate-runs.jsonl` on each scan. A scan adds `proposed` tasks to `queue.json` and changes nothing else
in it. A scan runs during `queue run` cycles (at most hourly) and on demand with `queue inspection`.

## 10. Stage 6 — the board

### 10.1 What it is

`queue board` starts a local page that shows the queue and answers the maintainer's decisions. It is a
companion: it reads the same files as the commands, writes only through the same functions and locks
(`queue answer`, `queue approve`, `queue checks dismiss`, and the rest), and runs no engine of its own,
so the board and the conversation cannot disagree. Every button has a command behind it.

### 10.2 Views

| View | Content |
| --- | --- |
| Board | tasks as cards in columns by state (ready, running, delivered and gated, merged, parked and held), each with its route, round and dependencies |
| Graph | the dependency graph, drawn in the browser from the queue file |
| Decisions | the ranked list from `queue decide`, each with its evidence and recommendation and Answer buttons |
| Checks | the report and suggestions of section 8, the guards of section 9.3, and the open repeated failures and "guard did not hold" items, with the set-aside, approve and snooze buttons |
| Since you left | the output of `queue since` |

There are no cost views. Cost stays in `queue since` as text.

### 10.3 How it is built

The server is the standard library's `http.server`, so `pitwall.agents` stays stdlib-only and no
import-weight test sees a web framework (my call). The page is static HTML, CSS and JavaScript shipped
in the package's resources with no build step and no dependencies, and it polls the files on a short
timer. `resources.py` serves only `config/*.json` and `schemas/*.json` today, so Stage 6 adds an accessor
for the board's static files. The server is a foreground command, like `queue run`; it starts no daemon. It binds 127.0.0.1 only. Each start makes a random key; every request needs it, and a write
without the page's own Origin is refused even with the key. The server opens the browser itself with
the key in the URL fragment and prints the address without the key, so the orchestrating session that
starts the board in the background never sees it. With no browser available it says so and offers an
opt-in flag that prints the key. The board is not for exposure beyond the machine; the documentation
says so.

## 11. Failure and trust boundaries

- The queue lock, merge lock and run leases are file locks on one host. A queue directory shared across
  machines is unsupported, and `queue doctor` says so.
- A killed runner, merge or gate leaves state that `--resume`, a restart or `queue doctor` explains; new
  tests kill real processes at each step (runner, gate, merge), since no existing test does this for the
  workflow runner.
- An executor can write any file its OS user can. The evidence store, merge state and queue file are
  protected by the before-and-after comparison and by validation on read, and a hostile process is out of
  scope of that guarantee. The documentation lists this next to what needs a boundary outside Pitwall.
- Gate commands run with the maintainer's environment, in the task worktree. They are the maintainer's
  own commands from configuration; the queue never runs a command taken from executor output.
- The board's key keeps other local web pages and scripts from driving it; it is not a defense against
  another process running as the same OS user, which can read the same files. The board listens on
  127.0.0.1 only.
- Failure signatures are built from command output that may contain secrets. They are redacted before
  they are stored or shown, and the registry holds the class and area and one sentence, never an excerpt.

## 12. Decisions made by the maintainer

| Question | Decision |
| --- | --- |
| Approach | A: add the layers inside `pitwall.agents`, in stages |
| Where merges land | An integration branch `pitwall-queue/<id>`, reviewed and then landed on the base |
| Web board | Yes, with the board, graph, decisions with Answer buttons, Checks tab and "since you left"; no cost views |
| Guard registry and repeated-failure inspection | Full inspection |
| Checks suggestions | Full suggestions, with the Checks tab |
| Push threshold | The local read-only verdict only; nothing added to CI, no pull request, no push |
| Daily spend limit | None |

Everything marked "my call" in this document is the author's decision, not the maintainer's, and is
open to correction at review.

## 13. Left to the builder

File and module split inside `pitwall.agents` (for example `queue.py`, `delivery.py`, `gates.py`,
`merge.py`, `evidence.py`, `checks.py`, `inspection.py`, `board.py`); schema versioning of the queue,
evidence, report, registry and `config.json` files; the exact `config.json` keys; test layout; the wording of reason
codes and decision recommendations; the catalogue of check suggestions and their priorities; signature
normalization details; the board's visual design and port; how `_execute_task` is factored so the
workflow runner and the queue runner share it without changing workflow behaviour.
