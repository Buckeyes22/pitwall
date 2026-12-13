# Runtime architecture

This document defines the compatibility and ownership boundaries for the local Agent Routing runtime, the `pitwall.agents` package behind `pitwall agents`. It is an implementation contract, not a model-ranking guide; model evidence and prompting guidance remain under `docs/prompting/` and the package-local skill references.

## Product boundary

The project remains a local plugin and command-line transport layer. It does not run a daemon, web UI, SQLite service, tmux control plane, mobile client, or persistent agent-team service. The shared runtime adds bounded process supervision, local run artifacts, non-destructive diagnostics, opt-in worktrees, and a foreground JSON dependency scheduler to the existing one-shot shims. Stage 1 verified delivery adds no daemon either: delivery commits, gate runs, evidence, merge, and land all execute in the foreground on the calling process.

`pitwall agents install` writes sixteen public shell entrypoints under `~/.claude/scripts/`: fifteen provider shims plus the route shim. Each is a two-line wrapper, `exec pitwall agents _shim <harness> "$@"`:

- `codex-shim.sh`
- `claude-shim.sh`
- `agy-shim.sh`
- `grok-shim.sh`
- `kimi-shim.sh`
- `opencode-shim.sh`
- `qwen-shim.sh`
- `route-shim.sh`
- `pi-shim.sh`
- `hermes-shim.sh`
- `cline-shim.sh`
- `muse-shim.sh`
- `goose-shim.sh`
- `zcode-shim.sh`
- `mcode-shim.sh`
- `dsh-shim.sh`

Their prompt-source syntax, forwarded provider arguments, exit status, ledger behavior, and final `SHIM-DONE exit=<n>` line are public compatibility surfaces. `tests/agents/test_shim_contract.py` pins this behavior.

## Client ownership

Client-native routing boundaries are intentional:

- Claude Code keeps Claude work in native Agent or Workflow calls and exposes Codex, Gemini, Kimi, Grok, Qwen, OpenCode, Pi, Hermes, Cline, Muse, goose, ZCode, MiniMax Code, and dsh transports.
- Codex keeps GPT/Codex work in the native Codex harness and exposes Claude, Gemini, Kimi, Grok, Qwen, OpenCode, Pi, Hermes, Cline, Muse, goose, ZCode, MiniMax Code, and dsh transports.
- GitHub Copilot may invoke all fifteen provider transports.

Generated route assets may share a canonical registry, but client-specific prose, commands, agents, hooks, and manifests must remain separate. Claude-only Workflow and Stop-hook instructions must never misroute into the Codex or Copilot packages.

## Layer responsibilities

```text
host plugin or direct shell
          │
          ▼
two-line shim wrapper (`pitwall agents _shim`)
          │
          ▼
Python 3.14 pitwall agents runtime
  ├── provider registry and adapter
  ├── prompt/provider preflight
  ├── child process supervision
  ├── legacy ledger append
  ├── structured run artifacts
  ├── delivery commits, gates, evidence, and merge
  └── fail-open lifecycle events/hooks
```

The wrappers only hand off to `pitwall agents _shim`, which imports no broker, web, or database module. Provider adapters own binary resolution, model parsing, provider argv, prompt delivery, permission flags, and provider-specific telemetry. MiniMax Code uses JSON output and records its reported token usage. The shared runtime owns timeout/cancellation, streaming, the sentinel, run state, artifact permissions, ledger writes, and lifecycle hooks.

`route-shim.sh` adds a resolver above the same runtime: it reads the `[agents.profiles]` tables of `pitwall.toml`, picks the harness from the route, validates the combination before any child starts, and calls the provider dispatch path with route metadata. No provider adapter changes behavior for routed dispatches.

Provider commands are always executed as argument arrays without `shell=True`.

## Dispatch lifecycle

Core dispatch states are:

```text
created → preflighting → ready → workspace_preparing → workspace_ready → running → succeeded
```

Every non-terminal state also has failure and channel exits:

```text
preflighting        → preflight_failed | failed
ready               → running | failed
workspace_preparing → workspace_ready | failed
workspace_ready     → running | failed
running             → failed | timed_out | cancelled | paused
paused              → preflighting | running | failed | cancelled
```

Terminal states never transition back to `running`. A `paused` run is not terminal: it holds an unresolved channel ask and re-enters through `runs resume`, which replays the retained prompt with the answers appended. Later worktree application is integration metadata, not a dispatch state.

Each accepted dispatch receives a UUID used by its run directory, lifecycle events, and extended ledger fields. Usage failures that occur before a run begins write no ledger row.

## Local state

Run artifacts live below `${XDG_STATE_HOME:-~/.local/state}/pitwall/agents/runs/<dispatch-id>/`. Directories use mode `0700`; files use mode `0600`. Prompt bodies are not retained unless explicitly requested. Provider stdout and stderr are retained for recovery and inspection and may contain source or secrets. A dispatch that opted into the orchestrator channel also carries `channel.json` and a private `mailbox/` tree beside these artifacts; see [run records](run-records.md) and [the orchestrator channel](orchestrator-channel.md).

The existing observations ledger path and record fields remain supported. Extended fields are additive, and `distill` continues treating unmatched `started` records as interrupted-run visibility rather than completed outcomes.

The Python supervisor owns the timeout and process-group termination. There is no `timeout` or `gtimeout` prerequisite.

## Prompt exposure

Grok Build, Pi, and Muse Code take the prompt as a file path (`file` delivery). Grok Build and Pi always receive a private mode-`0600` copy, `prompt.deliver.md` in the run directory. Muse Code receives that copy when the prompt came from stdin or the run has ask support, and otherwise the caller's own file path. The runtime removes `prompt.deliver.md` after the run unless the prompt is retained (see [run records](run-records.md#the-delivery-prompt)). Claude Code, Codex, OpenCode, goose, and MiniMax Code receive prompts on stdin. The rest, Antigravity CLI, Kimi Code, Qwen Code, Hermes Agent, Cline CLI, ZCode, and dsh, pass prompt bodies in argv, which can expose them to same-user process inspection while the provider runs. On-disk retention controls do not mitigate argv visibility. Changing those providers to stdin or a file requires separately verified CLI support.

## Hooks and failure policy

Runtime lifecycle hooks receive versioned JSON on stdin, execute without a shell, have independent timeouts, and fail open by default. Hook output is captured to run artifacts and must never be appended after the public sentinel. Claude Stop hooks remain host-specific guardrails and are not replaced by runtime lifecycle hooks.

## Worktrees, discovery, and workflows

The runtime adds opt-in isolated worktrees, the local doctor, explicit discovery, and a foreground, host-neutral dependency scheduler on top of the run store. Workflow state is atomically persisted under the same private state root; every attempt is still an ordinary dispatch with workflow/task/attempt lineage. The runner adds no daemon or database. Claude's native Workflow remains authoritative for Claude-hosted DAGs, and self-declared `--host` validation is advisory while Claude tripwire hooks remain the enforcement layer.

## Verified delivery

Stage 1 extends a workflow task that declares `gates` or `merge`: the runtime makes the delivery commit, runs the maintainer's gate commands in the task worktree, writes commit-bound evidence under the private state root, loops bounded fix rounds, and merges onto an integration branch `pitwall-queue/<workflow-id>` under a merge lock. `runs land` fast-forwards the base branch only after gating the integration tip, and a serial per-task merge state file makes an interrupted merge resumable. No runtime path calls `git push`; the executor push guard is a guard, not a boundary, because executors run as the maintainer's OS user. The evidence store is likewise protected against mistakes and casual forgery, not against a hostile process with the same account. See [verified delivery](delivery.md).

## Project queue

The persistent project queue is a second task source for the same foreground scheduler, not a new service. It stores one queue per repository outside the working tree under the private state root, re-reads `queue.json` each cycle, and runs ready tasks through the existing `_execute_task`, delivery, gate, fix-round and merge path under one `runner.lock`. Parking, ranked decisions, `queue answer`, the away summary and the local read-only push verdict are operator surfaces over that state; nothing in the queue pushes, opens a pull request or changes CI. `queue board` serves a loopback-only page from the standard library's `http.server` with no framework, and the board modules are imported only when the command runs. The queue locks are file locks on one host and the evidence and push guards remain guards rather than security boundaries, because executors run as the maintainer's OS user. See [the project queue](queue.md) for state, commands, parking reasons and limits.

## Clean-room constraint

Devchain informed the capability analysis, but this implementation is independently designed for this repository and must not copy Elastic License 2.0 source code.

### Opt-in project controller

An orchestrator MCP process started with `PITWALL_AGENTS_PROJECT_CONTROL=1` additionally exposes
`project_control`. It remains hidden by default and from specialist-role clients. This local
trusted-controller operation adds caller-keyed admission to the existing managed launcher and
mailbox; it does not replace their lifecycle or expose a separate provider dispatcher.

Each controller ID binds a configuration hash and canonical working directory. `status` returns
its epoch; `acquire` compares the expected epoch and records a new owner at the next epoch. Exact
lost-response replay by the same owner returns the acquired epoch. All other operations require
the current owner and epoch. A per-controller POSIX file lock covers both ownership replacement
and mutation admission, so a replaced controller cannot launch a different action key.

`dispatch` records a request hash and deterministic dispatch UUID before calling the managed
launcher. Repeating the same key/request returns that UUID without another launch; a different
request conflicts. `observe` returns absence only when no admission exists. A reservation lacking
its launch sidecar is unknown, never permission to relaunch. `answer` binds a separate caller key
to an admitted launch key, ask ID and offered choice; the native mailbox reconciles a crash between
answer publication and controller receipt persistence. Both launch and answer receipts survive
MCP process replacement under the same state root.

The caller supplies `operation`, `controller_id`, `binding_hash` and, after acquisition, `owner`
and `epoch`. Dispatch requires `key` and a `request` with `route`, `prompt`, `task_mode` and optional
`timeout_seconds`. Answer requires `key`, `launch_key`, `ask_id` and `choice`. Start the MCP server
in the desired worktree: there is no caller-controlled cwd argument. Existing child-channel
capability checks, managed harness pinning and MCP call-rate limits still apply.

### Host-authenticated project dispatch

A trusted Linux parent can separate controller admission from launch. The controller calls
`prepare_dispatch` with a request containing the exact `intent` and expected `issuer`. This
permanently closes the controller's direct dispatch path, even after an epoch change. The
intent binds the project, controller, decision, scope, action, session and specialist request.
Builders and fixers request write mode. Reviewers request read mode. Scope matching verifies
the host's authorization for the requested paths. The managed launcher uses a shared workspace
and does not enforce a filesystem sandbox. Spending-bound intents and route admission are
unavailable and fail closed.

With project control enabled, the parent starts `pitwall agents project-issuer --identity-fd N`
with one end of a Unix stream socket pair. The parent must authenticate the orchestrator
independently. The issuer sends a newline-delimited `{"method":"current"}` request at each
identity check. The host replies on one line with the current JSON principal defined by
`ProjectDispatchPrincipal` in `src/pitwall/agents/project_dispatch.py`, or `null` to deny.
The issuer checks the parent socket credentials and live ancestor identity. Its only MCP tool,
`project_dispatch`, takes `controller_id`, `binding_hash`, `key` and the prepared `request_hash`.
Ordinary channel servers never expose it.

Use `dispatch_receipt` to reconcile a lost reply or `cancel_dispatch` to fence an unissued
request. A launch reservation with missing execution evidence remains unknown.
`retire_unissued_dispatch` requires the matching admission, checkpoint, revisions and new owner.
Only an unissued key can be retired. For an issued launch, use `stop` with its own key,
`launch_key` and full `dispatch_id`, then `observe_stop` with those same values. A stop
acknowledgement and a terminal state each carry less evidence than verified process cleanup.
The Linux supervisor records cleanup separately and guards against resuming a stopped run.
Run cleanup retains abandoned runs with recorded harnesses when termination is unconfirmed.
It checks again after distillation, under the same lock that protects abandonment records.

An `answer` may include a nonce of 32 to 64 lowercase hexadecimal digits. Compare it with
the stored answer's note. The receipt's `created` flag records whether the original operation
wrote that answer. A replay of the same key returns the saved receipt.

For a host launching a harness itself, `pitwall agents profiles resolve SPEC --json --env-values`
includes resolved environment values. They can contain credentials. Keep the output out of
logs and transcripts. By default the command lists only environment names.
