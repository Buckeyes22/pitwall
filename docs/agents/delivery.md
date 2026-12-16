# Verified delivery, gates, and merge

Stage 1 adds the delivery half to isolated workflow tasks: the runtime turns a
finished worktree into a commit, checks that exact commit with the maintainer's
own gate commands, repeats with fix rounds when a gate is red, and merges the
result onto a per-run integration branch that only `runs land` moves onto the
base branch. It is still a foreground runtime with no daemon, database, or new
dependency, and nothing here calls `git push`.

A task opts into this path when it declares `gates` or `merge` (see
[Workflow keys](#workflow-keys)). A task with neither keeps today's
verification path and its `verify` commands unchanged. The same mechanism is
what a queue reuses later; this page documents only the Stage 1 surface.

## Commands

```bash
pitwall agents runs list [--json]
pitwall agents runs show [dispatch-id] [--decision]
pitwall agents runs repair-ledger <dispatch-id>
pitwall agents runs diff [dispatch-id]
pitwall agents runs path [dispatch-id] [--cd]
pitwall agents runs deliver <dispatch-id>
pitwall agents runs merge <dispatch-id> [--resume | --abort] [--queue-id ID] [--json] [--verbose]
pitwall agents runs land [--queue-id ID] [--json] [--verbose]
pitwall agents runs evidence <sha>
pitwall agents runs usage [--session KEY | --current] [--since YYYY-MM-DD] [--json]
pitwall agents runs timing <dispatch-id> | --workflow ID | --group ID | --queue-task ID [--json]
pitwall agents runs logs <dispatch-id> [--channel stdout|stderr|both]
pitwall agents runs cleanup [--older-than DAYS] [--all] [--dry-run] [--json] [--class raw-diagnostics]
pitwall agents runs apply [dispatch-id] [--target PATH] [--commits]
pitwall agents runs discard [dispatch-id] [--yes]
pitwall agents runs resume <dispatch-id>
pitwall agents runs stop <dispatch-id> [--message TEXT] [--grace SECONDS]
pitwall agents shell-init bash|zsh|fish [--quiet]
pitwall agents completion bash|zsh|fish
```

Use `runs show --decision` for the [dispatch decision](dispatch-decisions.md).
For deferred reporting, `runs repair-ledger` reconciles stored rows without
launching another child. See [ledger repair](../../src/pitwall/agents/ledger_repair.py).

`runs list` prints one tab-separated line per recorded run: id, provider, model
and status, with `-\t-\tcorrupt` for a run whose record does not parse. `--json`
prints one array instead, one object per run with `id`, `provider`, `model`,
`status`, `state`, `workspace` (the worktree path, or `null`), `branch`,
`merged` (whether the current HEAD already contains the run's delivery commit)
and `corrupt`; an empty state prints `[]`. The tab-separated output is unchanged
when the flag is absent.

`runs timing` reads `timing.json` for one dispatch id or aggregates timing
across a workflow (`--workflow ID`), route group (`--group ID`), or queue task
(`--queue-task ID`). Pass exactly one selector; otherwise it prints an error and
exits `2`. For a single run, a missing dispatch id exits `1`, while a missing or
invalid `timing.json` reports that it has no timing record and exits `0` (with
`--json`, `{"dispatchId": ..., "timing": null, "reason": ..., "message": ...}`).
For an aggregate, `elapsedMs` is the union of attempt wall intervals,
`workerMs` is the sum of measured `endToEndMs` values, and `timeToAcceptanceMs`
runs from the earliest attempt origin (including `queueWait` when measured) to
the latest `acceptedAt`. Runs without a valid `timing.json` are listed under
`unfinished` and are never counted as zero. `--json` prints the raw timing
record for one run or the aggregate summary object.

`runs cleanup` requires `--older-than DAYS` or `--all` (otherwise it exits
`2`). `--dry-run` previews the cleanup without modifying any state, logs,
ledger, or run files: it reports what would be removed and byte totals per
retention class (`recovery`, `accepted`, and `raw-diagnostic`), plus which runs
would be retained and why. `--json` prints the structured preview or cleanup
report instead of plain text. `--class raw-diagnostics` prunes only heavy
diagnostic logs (`harness-output.jsonl`, `stderr.log`, and rotated
`stdout.attempt<N>.log` / `stderr.attempt<N>.log`) from accepted terminal runs,
writing `retention.json` (file names, byte sizes, and streamed SHA-256 digests)
atomically before deleting them. Runs in the `recovery` class (active, paused,
abandoned with unconfirmed cleanup, pending staged ledger events, retained
isolated workspace, or non-accepted terminal state) are never touched by
`--class raw-diagnostics`.

Every command that takes a dispatch id accepts a unique prefix. When a prefix
matches more than one run, the command stops before touching anything and names
the matches, sorted, at most ten followed by `(and N more)`, and exits `1`:

```text
$ pitwall agents runs show 2f
pitwall agents: run '2f' ambiguous: 2f0b1c2d-..., 2f14a6e8-... (and 3 more)
```

`runs show`, `runs diff`, `runs apply` and `runs discard` also take no id when
the current checkout is on a `pitwall-agents/<id>` branch: they use that id and
say where it came from on stderr. On any other branch they print the usage line
and `pitwall agents: no dispatch id given and the current branch is not a
pitwall-agents/ branch`, and exit `2`. `runs discard` still requires `--yes`.

```text
$ git branch --show-current
pitwall-agents/7c9e6679-7425-40de-944b-e07fc1f0b0d1
$ pitwall agents runs show
using dispatch 7c9e6679-7425-40de-944b-e07fc1f0b0d1 (from branch pitwall-agents/7c9e6679-7425-40de-944b-e07fc1f0b0d1)
{"id": "7c9e6679-...", "status": "finished", ...}
```

`deliver` commits the dispatch worktree and runs its `quick` gates, then prints
`sha=<commit> gates=green|red`. `merge` merges the delivered dispatch onto the
run's integration branch and prints `status=<status> tip=<sha>`. `merge --abort`
discards a stale merge state instead of merging and prints `status=<status>`.
`land` fast-forwards the base branch and prints `status=<status> base=<sha>`.
`evidence` prints the recorded entries for one commit.

`--resume` and `--abort` are mutually exclusive. `merge --abort` removes
`merge-state-<task_id>.json` only when nothing is in progress in the
integration worktree and the integration tip still equals the `tipSha` the
state recorded, so a live merge is never disturbed. It reports exactly one of
three statuses: `removed` (the state was discarded), `none` (there was no state
to discard, a quiet success), or `refused` (the worktree is busy, the tip has
moved, or the state does not parse; the file is left in place and the detail
names it). `removed` and `none` exit `0`; `refused` exits `1`. The status line
is always the first stdout line, and the detail follows it on stdout when the
command exits `0` and on stderr when it exits `1`; `--json` prints one object
with `status` and `detail` instead.

`merge` and `land` print the outcome detail after the status line when there is
one: the refusal reason, or git's own message when a merge could not be made.
The status line itself is unchanged. The detail goes to stdout when the command
exits `0` and to stderr when it does not, so a caller that parses the first line
sees the same text as before. With `--json` each command prints one object
instead of those lines: `{"status": ..., "tipSha": ..., "detail": ...}` for
`merge` and `{"status": ..., "baseSha": ..., "detail": ...}` for `land`, with
`null` for a sha that does not exist. Exit codes are unchanged.

`merge --verbose` and `land --verbose` print `+ git <args>` to stderr before
each git command the command runs, for following along when a merge or land
takes a while. Without the flag nothing extra is printed, and the echo is
restored after the command, so it never leaks into a later invocation.

`runs land` also records one lifecycle event: `land.completed` when it finishes
`landed` or `up_to_date`, and `land.refused` for every other status. The event
carries the status, base sha, detail (cut to 300 characters), base branch and any
hint, is appended to the queue's `events.jsonl`, and is offered to the hooks in
`hooks.json`. `runs merge` emits no event, and neither event changes what the
command prints or its exit code. See
[Queue and land events](lifecycle-hooks.md#queue-and-land-events).

Exit codes are `0` success, `1` red or refused, and `2` usage. A bare
`merge`, `land`, or `evidence` that cannot find what it needs exits `1` or `2`
with a message rather than guessing; `merge --abort` exits `0` when it had
nothing to discard. `deliver`, `merge`, and `land` read their
gate configuration from the per-repository queue state (`config.json`); a
workflow run reads `defaults.gates` and the task's `gates` from the workflow
document instead. There is no gate configuration in `pitwall.toml` and none is
read from a task worktree.

## Delivery commit

After the executor exits, the runtime calls `deliver` on the dispatch's owned
worktree:

- It runs `git add -A`, so tracked, untracked, renamed, deleted, and binary
  files are captured while `.gitignore` keeps ignored files out.
- If anything is staged it adds one commit with the fixed author
  `pitwall-queue <queue@pitwall.invalid>`, the message
  `pitwall: deliver <dispatch-id>`, and `--no-verify`. The executor's own
  commits are kept and the delivery commit sits on top of them.
- If the worktree holds nothing beyond its recorded base, it reports
  `sha=none` ("nothing delivered"); no gate runs and nothing is merged.
- A second call with no new changes is idempotent: it adds no commit and
  returns the same `HEAD`.

The commit lands on the task branch `pitwall-agents/<dispatch-id>`, and the
changed paths are recorded relative to the recorded base. The delivery commit
sha is what evidence binds to and what a merge must contain.

## Gates

Gate configuration is an immutable snapshot validated by `parse_gate_config`:

| Key | Meaning |
| --- | --- |
| `quick` | argv arrays run on every delivery and every merge tip |
| `full` | argv arrays run on the base or integration tip when `baseGate` is on |
| `setup` | argv arrays run before the gates on a fresh checkout that lacks a virtual environment or packages |
| `slots` | how many gate runs may execute at once for the repository (default 1) |
| `baseGate` | run `full` on the integration tip after a merge |
| `timeoutSeconds` | per-command timeout (default 600) |

Every command is an argv array executed directly, never a shell string. A task
may append extra commands to `quick`; it can never remove or reorder the
configured ones. A write task with `merge` and no configured gate commands is
refused instead of merged unchecked.

The runtime runs the gates itself, in the task worktree, after the executor has
exited, and always stops at the first failing command. A command that does not
exist records red with exit `127`; a command that runs past its timeout records
red with exit `124`. Missing commands and timeouts are results, not exceptions.
Gate runs share machine resources, so a per-repository slot directory
(`gate-slots/`) serializes them; the default is one run at a time while
executors keep running in parallel.

`setup` commands are supported by the gate runner for a fresh checkout that
lacks a virtual environment or packages. They run only when a caller requests
setup before the gates; the Stage 1 workflow and merge paths do not request
it, so configured `setup` commands are not exercised by those paths yet. When
they do run, a failing `setup` command stops the run before the gates, so it
cannot be hidden by a later green gate.

## Evidence

Each run appends one entry to the per-repository `gate-evidence.json` under the
queue state directory. An entry carries:

- `sha` — `HEAD` at the start of the run; a run is void if `HEAD` moves.
- `clean` — no tracked edits or non-ignored untracked files at either boundary.
- `kind` — `quick`, `full`, or `merge-tip` (a `quick` run on a new integration
  tip after a merge).
- `commands` — argv, exit code, wall time, byte counts, and truncated output.
- `setupHash` — a hash of the gate command snapshot; a changed configuration
  needs a new run and cannot reuse old evidence.
- `writer` — always `orchestrator`.
- `policyVersion` — the acceptance policy that issued this verdict. Older
  entries remain inspectable. Rerun the gate under the current policy before
  relying on them for delivery.
- `taskId`, `dispatchId`, `round` — which task, dispatch, and fix round made
  the commit.
- `at`, `changedPaths` — UTC time and the paths the delivery changed.
- `green`, `tampered` — the verdict and whether the store was modified during
  the run.

The newest entry for a sha and kind decides, so a later red run beats an
earlier green one. The store is append-only and capped at 200 entries; the
oldest entries are dropped first. Every entry is validated on read, and a
corrupt store raises with its path instead of being repaired.

The store is guarded against a command that rewrites it mid-run. The runtime
compares the store before and after the gate commands; if a command changed it,
the runtime restores the prior text and records the run red with
`tampered: true`. A dirty tree before or after verification records `clean: false`.
If a gate leaves edits or moves the tip, inspect the retained worktree before
retrying. The scheduler refuses to commit gate output as a new delivery.

The scheduler records the executor’s result and patch digests under
`deliveryInput` before committing. A successful independent gate binds the
task and dispatch to the delivery commit and configured commands. Resume
rechecks those inputs, the current policy and any merge-tip proof. A changed
result, a competing verdict or missing evidence requires reconciliation.
A production fix attempt whose completion cannot be confirmed stays unverified.

Each run also appends one small row to the uncapped `gate-runs.jsonl` beside
the store: `at`, `taskId`, `dispatchId`, `round`, `kind`, the failing command's
name and normalized first error line (or none when green), a failure signature,
the top-level changed paths, the sha, `green`, and `void`. It holds no output.
The log has a rotation helper that moves rows older than 400 days to
`gate-runs.archive.jsonl`; nothing in the Stage 1 path calls it yet. Failure
signatures are normalized and redact secrets before they are stored.

### Limits of the evidence guard

Same-user execution provides no sandbox for hostile code. Executors run as the maintainer's OS user and can write any
file that user can, so a hostile process can rewrite the store, the gate-run
log, the merge state, or the queue file. The before-and-after comparison and
validation on read catch mistakes and ordinary tampering, not an attacker who
already has the maintainer's account. A real boundary needs credentials the
executor does not hold, or branch protection on the remote. Gate commands
themselves are the maintainer's own commands from configuration; the runtime
never runs a command taken from executor output.

## Fix rounds

A failed command on a clean, unchanged checkout can start a fix round.

- A new dispatch gets its own dispatch id, so run records stay one per
  dispatch, and adopts the task's existing worktree and branch under the
  repository lock. The branch keeps the name of the task's first dispatch.
- The round's prompt carries the failing command's output.
- The fix route defaults to the task's route and can be set to a stronger one
  with `fixRoute`.
- Each round ends in a new delivery commit and a new gate run, and its verdict
  is recorded in the task's `gateRounds` with the round, dispatch id, green
  flag, evidence path, and exit codes.

Rounds are bounded by `maxFixRounds` (default 3) in a workflow. When the
rounds are exhausted the task ends `verification_failed`; dependents become
`blocked`, as an upstream failure always has. Timeout and transport retry
behavior is unchanged. Only exit codes and paths go into state, not gate
output.

## Integration branch and serial merge

A run that uses `merge` pins its base commit when it starts and creates the
integration branch `pitwall-queue/<workflow-id>` from it in a runtime-owned
worktree under `state_root/integration/<workflow-id>`. The source checkout is
never touched, so the maintainer's uncommitted edits there do not leak in and
do not make the run dirty.

Every write task starts from the integration tip current when it starts, so a
dependent task sees its dependencies' merged files. Independent write tasks
also branch from the current tip. A read-only dependency is ready when it has
`succeeded`, as today.

Only the runtime merges, one task at a time per run, under `merge.lock`. A
merge:

1. Refuses if git already has a merge, rebase, cherry-pick, revert, a
   multi-commit cherry-pick or revert (the sequencer), or a bisect in progress,
   and refuses if an unfinished merge state exists without `--resume`. The
   detail names the operation.
2. Requires a green `quick` evidence entry for the delivery sha bound to the
   current `setupHash`, policy, task and dispatch. An empty command list or a
   moved task branch prevents the merge.
3. Merges the task branch with `--no-ff`, so each task is one first-parent
   merge commit.
4. Runs `quick` on the new tip and records its own commit-bound evidence.
5. Marks the task merged only when the integration tip contains the delivery
   commit.

A conflict aborts cleanly and reports `conflict`; the integration tree is left
clean and the task goes back for a fix round that merges the integration tip
into the task branch. A red merge tip reports `red` and marks nothing merged.
The task is never marked merged when its tip is not in the integration branch.

The runtime's `--no-ff` merge commits (task merges and the land merge) pass
`--no-verify`, so a maintainer's `commit-msg` or `pre-merge-commit` hook cannot
block them; the delivery commit is already created with `--no-verify`. A merge
that fails with no conflicted paths, for example because signing failed, is
`refused` with git's reason in the detail, not `conflict`, because retrying
may succeed once the environment is fixed.

Every step (`lock`, `precheck`, `merge`, `gates`, `verify`) is written to
`merge-state-<task_id>.json` before and after it runs. `runs merge --resume`
continues a merge a crash cut off without creating a second merge commit, and
refuses state that belongs to another task, branch, or setup hash.
`runs merge --abort` is the way out of a state that `--resume` will not take: it
discards the file, subject to the checks above, without touching the integration
branch.

## Base health and land

Before merging an advanced base, landing records both tips and the approved
gate configuration in `land-<queue-id>.json`. After an interruption, rerunning
`runs land` checks those parents and reruns verification on the existing
merge commit. If the worktree changed, the operator must reconcile the edits
before a fast-forward.

When `baseGate` is enabled, `full` runs on the integration tip after a merge. A
red tip records base health red in `base-health.json`, and further merges are
refused unless the record names the merging task as its fix task; the
maintainer can otherwise clear the record. A corrupt health file is treated as
red (fail-closed), so a damaged file blocks merges rather than letting them
through unchecked.

`runs land` is the only step that moves the base branch:

- The base branch is the one the queue recorded in `run.json` when it first
  ran, not whichever branch happens to be checked out. The checkout must be on
  that base branch; from any other checkout `land` refuses with
  `the checkout at <path> is not on <base>` and moves nothing. A queue with no
  recorded base branch keeps the old behaviour and uses the current branch,
  and a `run.json` that does not parse exits `1` naming the file.
- The checkout must be clean and free of an in-progress merge, rebase,
  cherry-pick, revert, sequencer operation, or bisect; a detached `HEAD` is a
  usage error.
- The base must not be behind or diverged from its upstream tracking ref as of
  the last fetch. When the base is behind, `land` refuses with
  `base 'main' is N commit(s) behind 'origin/main' as of your last fetch; pull
  first, then land`; when it is both ahead and behind it refuses with
  `base 'main' has diverged from 'origin/main' (A ahead, B behind) as of your
  last fetch; pull or rebase first, then land` (counts and ref names as they
  apply). Nothing is fetched: `land` only reads the tracking ref your last
  fetch left behind, so pull first if that ref is stale. A base that is only
  ahead of its upstream, or has no upstream or tracking ref (including a
  `branch.<base>.remote` of `.`), lands as before, and there is no override
  flag. This is the same comparison `queue push-check` makes.
- If the base has not moved, the runtime fast-forwards it to the gated
  integration tip.
- If the base has moved, the runtime first merges the base into the
  integration branch under the merge lock and gates the result, then
  fast-forwards. Both the maintainer's commit and the run's work remain.
- A conflict or a red tip leaves the base untouched; a red tip made by merging
  a moved base resets the integration branch first.
- Landing refuses uncommitted tracked changes in the integration checkout,
  including when recovering a previous fast-forward. Commit or stash your
  edits before retrying.
- After a successful fast-forward, Git removes the integration worktree and
  branch without force. If untracked files prevent removal, the land reports
  `cleanup incomplete` and retains the metadata for a retry. Save the files
  elsewhere and rerun `runs land`. Recovery only removes a leftover branch if
  the worktree is absent and its metadata matches the queue. A different
  checkout at the old path is left alone.

Nothing in `land` pushes; the base branch is the only ref outside
`pitwall-queue/*` that moves.

## Worktrees

Pitwall creates one worktree per dispatch and one per integration branch under
the state root. `runs discard` still removes a single owned run, and
`runs cleanup` skips any run whose owned worktree still exists; use
`worktrees prune` for bulk removal.

```bash
pitwall agents worktrees list [--json]
pitwall agents worktrees prune [--dry-run] [--force]
```

`worktrees list` is read-only: it prints one row per directory under the state
root's `worktrees/` and per registered `pitwall-agents/*` or `pitwall-queue/*`
worktree of the current repository. The columns are `ID`, `STATE`, `TASK`,
`CHANGED`, `MERGED` and `PATH`; `-` marks a value that does not apply,
`(missing)` marks a registered directory that is gone, and `(foreign)` after an
id marks a worktree no `workspace.json` owns, with `[N]` giving its
changed-entry count. An empty repository prints `no worktrees`. A worktree is
foreign when no `workspace.json` names it, or the one that does names a
different dispatch, branch or path. `--json` prints one object,
`{"worktrees": [...]}`, with `id`, `kind` (`dispatch`, `integration` or
`foreign`), `state`, `task`, `branch`, `path`, `changed`, `present`, `owned`
and `merged` per row.

`worktrees prune` applies the same rule as the post-land cleanup below to every
Pitwall worktree of the repository. It runs `git worktree prune` first, unless
this is a dry run, then compares each worktree's recorded delivery with the
queue's recorded base branch, or `HEAD` when there is no queue. A worktree whose
branch holds no commit beyond the base it started from has nothing to lose and
is removed without a delivery, in any repository; this is the usual state after
an executor edits files and the caller copies the changes elsewhere. A worktree
of another repository that does hold commits is kept with the reason
`belongs to <repo>; prune from that repository`. Each decision
is one line: `remove <path>`, `kept <path>: <reason>`, or `would remove <path>`
in a `--dry-run`. `--force` also removes a dirty owned worktree. A foreign
worktree, an operation in progress and an unmerged delivery are never removed,
even with `--force`. When the current directory was inside a removed worktree,
the last line is `now in a removed worktree; cd <repo root>`.

After a `runs land` that moved the base (`landed` or `up_to_date`), Pitwall
removes the queue tasks' worktrees that it owns when all of these hold:

- the run is not `running`, `paused` or `waiting`;
- no merge, rebase, cherry-pick, revert, sequencer operation or bisect is in
  progress;
- `git status` is clean;
- the delivery is merged into the base.

Each removal deletes the owned `pitwall-agents/<id>` branch through the same
ownership-checked discard `runs discard` uses, and records `worktreeRemovedAt`
on the task. Every removed or kept worktree is one line appended to the land
detail, `removed worktree <path>` or `kept worktree <path>: <reason>`. A
cleanup failure never changes the land status, and a refused land cleans
nothing.

## Changing directory into a run

```bash
pitwall agents runs path [dispatch-id] [--cd]
```

`runs path` prints the isolated worktree path of the run, one line, and prints
nothing else on success:

```text
$ pitwall agents runs path 7c9e
$HOME/.local/state/pitwall/agents/worktrees/7c9e6679-7425-40de-944b-e07fc1f0b0d1
```

It exits `1` for a shared workspace, which has no separate path, and for an
unknown or ambiguous id. Like the other `runs` commands it infers the id from a
`pitwall-agents/<id>` branch when none is given.

With `--cd` and `PITWALL_AGENTS_CD_FILE` set, the path is written to that file
instead of printed; the file is written only after the run is resolved, so a
failed lookup leaves it untouched. A write failure warns and prints the path
anyway, and still exits `0`. Without the variable, `--cd` prints the path and a
tip on stderr. `worktrees prune` writes the repository root to the same file
when you were standing in a worktree it removed, so a shell can follow along.

`shell-init` prints a shell function, `pwcd <id>`, that does the three steps
together: a temporary file, `runs path --cd`, and `cd` to what was written. It
returns the tool's exit status, changes directory only on success, and removes
the temporary file.

```bash
eval "$(pitwall agents shell-init bash)"   # bash and zsh
pitwall agents shell-init fish | source    # fish
pwcd 7c9e
```

`--quiet` drops the leading comment lines from the script.

## Shell completion

`completion` prints a completion script generated from the live parser, so it
covers every `pitwall agents` command, its options and their choices, plus the
`pitwall` group names:

```bash
eval "$(pitwall agents completion bash)"
source <(pitwall agents completion zsh)
pitwall agents completion fish | source
```

Commands whose names start with an underscore are not offered.

## Push guard

Nothing in the runtime calls `git push`, and executors are told not to push. As
a guard against mistakes, the runtime adds `GIT_CONFIG_COUNT`,
`GIT_CONFIG_KEY_n`, and `GIT_CONFIG_VALUE_n` to the executor environment so
`core.hooksPath` points at a private queue-owned directory whose executable
`pre-push` hook prints a refusal and exits 1. Existing `GIT_CONFIG_COUNT`
pairs are preserved; the hook is appended at the next index rather than
replacing them. No repository configuration is changed.

This is a guard, not a boundary. `git push --no-verify` or unsetting the
variables gets past it, and the executor holds the maintainer's credentials. A
real boundary needs credentials the executor does not have, or branch
protection on the remote.

## Workflow keys

Task definitions gain four optional keys:

```json
{
  "defaults": {
    "gates": {
      "quick": [["uv", "run", "pytest", "-q"]],
      "full": [["uv", "run", "pytest", "-q", "-m", "not slow"]],
      "baseGate": false,
      "slots": 1,
      "timeoutSeconds": 600
    },
    "maxFixRounds": 3
  },
  "tasks": {
    "change": {
      "mode": "write",
      "workspace": "isolated",
      "merge": true,
      "gates": [["git", "diff", "--check"]],
      "fixRoute": {"provider": "codex", "model": "example-stronger-model"},
      "maxFixRounds": 2
    }
  }
}
```

- `gates` (task or defaults) appends argv arrays to `quick`, or carries the
  full `GateConfig` object in `defaults`.
- `merge` (task) enables the integration path; it requires write mode and an
  isolated or `auto` workspace.
- `fixRoute` (task) is validated like `route`.
- `maxFixRounds` (task or defaults) is a non-negative integer, default 3.

Documents without these keys validate and behave exactly as today; the keys
are additive and the `schemaVersion` does not change. A task with either
`gates` or `merge` has its `verify` commands folded into its extra `quick`
gates, so there is one check mechanism and one evidence trail. The task's
state gains `deliverySha`, `gateRounds`, and `mergeState`.

States keep their meanings. `merged` is added to the terminal-success states
for tasks with `merge` only; exhausted fix rounds end in the existing
`verification_failed`, and `blocked` still means an upstream task failed. The
runner adds no daemon or database, and this path changes no existing workflow's
behavior when the new keys are absent.

See [host-neutral workflows](workflows.md) for scheduling and resume, and
[isolated worktree dispatch](worktree-dispatch.md) for worktree ownership.
