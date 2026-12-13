# Project Queue Implementation Plan (Stages 1 to 6)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In this repository the maintainer's routing rule overrides who implements: every implementation task is dispatched to a non-Claude executor through Pitwall, and the controller (Claude) reviews the diff and commits. Executors never commit.

**Goal:** Give Pitwall's agent routing a delivery half: commit-bound gate evidence, fix rounds, a serial gated merge onto an integration branch, a persistent per-repository queue, parked tasks with ranked decisions, an away summary, and a local push verdict.

**Architecture:** New stdlib-only modules under `src/pitwall/agents/` reuse `RunStore`, `RepositoryLock`, `atomic_write_json`, the mailbox, and `_execute_task`. Stage 1 adds delivery, gates, evidence and merge to workflow tasks. Stage 2 adds a queue that feeds the same scheduler path. Stage 3 adds parking, decisions, `since` and `push-check`. Stage 4 adds read-only checks advice, Stage 5 the repeated-failure inspection and the guard registry, Stage 6 a local web board over the same functions. No daemon, no database, no new dependency.

**Tech Stack:** Python 3.14.7, stdlib only (argparse, subprocess, fcntl, json, hashlib), pytest with the existing `tests/agents/` fixtures, git CLI.

**Spec:** `docs/superpowers/specs/2026-12-05-project-queue-design.md` (sections 5 to 7 and 11 to 13 for Stages 1 to 3; sections 8 to 10 for Stages 4 to 6, planned in Tasks 21 to 31 below).

## Global Constraints

- Python 3.14 only; set up with `uv sync --frozen --extra dev --python 3.14.7`; run Python through `uv run`, never bare `python`.
- New code lives in `src/pitwall/agents/`; it imports no broker, `pitwall.db`, fastapi, asyncpg, redis, arq, textual, runpod, mcp or prometheus_client, and keeps `tests/test_startup_imports.py`, `tests/agents/test_dispatch_import_weight.py` and `tests/test_agents_import_direction.py` green.
- State lives under `state_root(env)` (`~/.local/state/pitwall/agents`, relocated by `PITWALL_AGENTS_STATE_HOME`), written with `atomic_write_json` and private modes; tests set `PITWALL_AGENTS_STATE_HOME` to a temp directory.
- Gate and verification commands are argv arrays, never shell strings.
- Everything an executor writes (task directories, mailbox files) is untrusted: validate on read.
- Gate configuration comes only from the snapshot taken when a queue or workflow run starts; never from a task worktree; never from `pitwall.toml`.
- The executor never commits, merges or pushes; the runtime makes delivery commits and merges; nothing calls `git push`.
- Existing workflow documents validate and behave exactly as today; new keys are optional; no existing state changes meaning (`blocked` stays "an upstream task failed").
- Defaults: 3 fix rounds, gate slot 1, evidence cap 200 entries, gate-runs archive after 400 days, `maxConcurrency` 5, push `minTasks` 10, `warnTasks` 50.
- Tests are hermetic: no live providers or credentials; real git in temp directories is fine.
- Docs, tests and `CHANGELOG.md` change in the same change as the code. No legacy names (`pitwall-agent-routing`, `pitwall-mcp`, `PITWALL_AGENT_ROUTING_*`).
- Executor hygiene: keep each node under the 19-minute ceiling; do not name a variable `GROUPS`; run test commands as shown and pipe long output through `| tail -40`; never run two DB or full suites in parallel and cap xdist at `-n 8`.

## Review Focus

Failure modes the spec implies that no task's happy-path tests would reach, most likely first. Each is pinned by a test in the task named.

1. No gates configured: a task with `merge` and an empty gate config must refuse to merge, not merge unchecked (Task 4, Task 11).
2. A gate command that does not exist or hangs: it records red with exit 127 or 124, not an exception (Task 4).
3. HEAD moves or the tree is dirty during a gate run: the run is void or recorded `tampered: true` (Task 4).
4. The maintainer commits to the base while a queue runs: `land` merges the base in and gates before fast-forwarding, never loses either side (Task 9).
5. A runner or merge killed mid-way: restart and `merge --resume` finish without a second merge commit and without marking a task merged whose tip is not in the integration branch (Task 8, Task 12).
6. Deletions, renames, binary and ignored files in a delivery: gitignored files stay out; deletions and binary files are in the commit (Task 5).
7. A corrupt `queue.json`: every command stops with the restore hint and nothing is repaired (Task 14).

## Task Routing

Risk tiers for the `pitwall:subagent-model-routing` skill; the controller picks the concrete model at dispatch time. Critical = merge, lock, evidence and crash paths. Mid = other new modules. Small = CLI wiring, docs. At most 5 executors run at once. Dependencies are listed per task; tasks with no shared dependency can run in parallel.

## File Structure

Create in `src/pitwall/agents/`: `gate_config.py`, `failure_signature.py`, `evidence.py`, `gates.py`, `delivery.py`, `git_guard.py`, `merge.py`, `landing.py`, `queue_store.py`, `queue_runner.py`, `queue_cli.py`, `decisions.py`, `since.py`, `push_check.py`; Stages 4 to 6 add `checks.py`, `inspection.py`, `guards.py`, `board.py` and the static page under `resources/board/`. Modify: `workspace.py`, `dispatch.py`, `workflow.py`, `scheduler.py`, `cli.py`, `mcp_tools.py`. Tests in `tests/agents/` named `test_<module>.py`. Docs: create `docs/agents/queue.md`; modify `docs/agents/workflows.md`, `worktree-dispatch.md`, `architecture.md`, `CHANGELOG.md`.

---

## Stage 1: Verified delivery

### Task 1: Gate configuration and snapshot

**Files:** Create `src/pitwall/agents/gate_config.py`; Test `tests/agents/test_gate_config.py`
**Dependencies:** none. **Tier:** Mid.

**Interfaces:**
- Produces: `GateCommand(argv: tuple[str, ...], timeout_seconds: float)`; `GateConfig(quick, full, setup: tuple[GateCommand, ...], slots: int = 1, base_gate: bool = False)` with `setup_hash(self) -> str` (sha256 of canonical JSON) and `with_extra(self, extra: Sequence[Sequence[str]], *, timeout_seconds: float) -> GateConfig` (appends to `quick`, never removes); `parse_gate_config(value: Mapping[str, Any] | None) -> GateConfig`; `GateConfigError(ValueError)`.

- [ ] **Step 1: Write failing tests** — `test_parse_accepts_argv_lists`; `test_shell_string_command_rejected` (`"pytest -q"` raises `GateConfigError`); `test_empty_argv_rejected`; `test_none_gives_empty_config` (`quick == ()`); `test_setup_hash_changes_when_a_command_changes`; `test_setup_hash_stable_across_key_order`; `test_with_extra_keeps_configured_commands` (original commands still first, extras appended); `test_slots_must_be_positive`.
- [ ] **Step 2:** `uv run pytest tests/agents/test_gate_config.py -q` → FAIL (module missing).
- [ ] **Step 3: Implement** the signatures above. Validation mirrors `_normalize_verify` in `workflow.py` (non-empty array of non-empty strings); default timeout 600 s.
- [ ] **Step 4:** same command → PASS.
- [ ] **Step 5:** Controller reviews the diff and commits (`feat(agents): gate configuration model`).

### Task 2: Failure signature normalization

**Files:** Create `src/pitwall/agents/failure_signature.py`; Test `tests/agents/test_failure_signature.py`
**Dependencies:** none. **Tier:** Small.

**Interfaces:** Produces `normalize_first_error(output: str) -> str | None` (the first non-empty line that looks like an error, normalized; `None` when the output is empty or green) and `signature(command_name: str, normalized: str | None) -> str` (16 hex chars of sha256).

- [ ] **Step 1: Write failing tests** — paths, line numbers, `HH:MM:SS` times, UUIDs, 7 to 40 hex shas and `0x` addresses are replaced by fixed tokens (`<path>`, `<n>`, `<time>`, `<id>`, `<sha>`); `test_secrets_are_redacted` (a `sk-...` key and `Bearer <token>` become `<secret>`); `test_same_failure_in_two_worktrees_same_signature` (two outputs differing only in path and line give equal signatures); `test_green_output_gives_none`; `test_error_line_found_after_noise` (a preamble of progress lines is skipped; a line starting `E `, `Error`, `error:`, `FAILED` or containing `Traceback`'s final exception line wins).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** both functions with `re`; no I/O. **Step 4:** run → PASS. **Step 5:** controller commits.

### Task 3: Evidence store and gate-run log

**Files:** Create `src/pitwall/agents/evidence.py`; Test `tests/agents/test_evidence.py`
**Dependencies:** none. **Tier:** Critical.

**Interfaces:**
- Produces: `EvidenceEntry` (frozen dataclass with fields `sha, clean, kind, commands, setup_hash, writer, task_id, dispatch_id, round, at, changed_paths, green, tampered`; `to_dict()` / `from_dict()` validating every field); `EvidenceStore(directory: Path, *, cap: int = 200)` with `append(entry) -> None`, `latest(sha: str, kind: str, *, setup_hash: str | None = None) -> EvidenceEntry | None`, `text() -> str`, `restore(text: str) -> None`; `GateRunLog(directory: Path)` with `append(row: Mapping[str, Any]) -> None`, `rows(*, since: str | None = None) -> Iterator[dict[str, Any]]`, `rotate(*, now: str, keep_days: int = 400) -> int` (rows moved to `gate-runs.archive.jsonl`, returns the count). Files: `gate-evidence.json`, `gate-runs.jsonl`.
- Consumes: `atomic_write_json`, `ensure_private_directory`, `utc_now` from `run_store`.

- [ ] **Step 1: Write failing tests** — `test_latest_newest_entry_wins` (green then red for one sha and kind returns red); `test_latest_filters_by_setup_hash`; `test_writer_must_be_orchestrator` (`from_dict` with another writer raises); `test_cap_drops_oldest` (201 appends leave 200, oldest gone); `test_corrupt_store_raises_with_path` (truncated JSON is not repaired); `test_text_restore_roundtrip`; `test_gate_runs_append_one_line_each_and_survive_half_line` (a trailing half line left by a dead writer gets a newline before the next row and is skipped on read); `test_rotate_moves_old_rows` (rows older than 400 days move to the archive; newer stay); `test_rows_since_filters`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** The store is one JSON document `{"schemaVersion": 1, "entries": [...]}` rewritten atomically under an `fcntl` lock file in the same directory; the log is append-only JSONL opened with `O_APPEND`. **Step 4:** run → PASS. **Step 5:** controller commits.

### Task 4: Gate runner

**Files:** Create `src/pitwall/agents/gates.py`; Test `tests/agents/test_gates.py`
**Dependencies:** Tasks 1, 2, 3. **Tier:** Critical.

**Interfaces:**
- Consumes: `GateConfig`, `GateCommand`, `EvidenceStore`, `EvidenceEntry`, `GateRunLog`, `normalize_first_error`, `run_bounded_capture` (already used in `scheduler._run_verification`).
- Produces: `NoGatesConfigured(RuntimeError)`; `GateSlot(directory: Path, slots: int)` context manager (blocking `flock` on `slot-<n>.lock`, first free slot); `GateResult(entry: EvidenceEntry, green: bool, output_tail: str)`; `run_gates(env: Mapping[str, str], *, worktree: Path, config: GateConfig, kind: str, store: EvidenceStore, log: GateRunLog, task_id: str, dispatch_id: str, round: int, extra: Sequence[Sequence[str]] = (), run_setup: bool = False, slot_dir: Path) -> GateResult`.

- [ ] **Step 1: Write failing tests** (real git repo in a temp dir, commands like `["python3","-c","raise SystemExit(0)"]`) — `test_green_run_records_entry_and_log_row`; `test_red_run_stops_at_first_failing_command_and_records_signature`; `test_no_commands_raises_no_gates_configured` (Review Focus 1); `test_missing_executable_is_red_127` and `test_timeout_is_red_124` (Review Focus 2); `test_head_moves_during_run_voids_run` (a command that makes a commit in the worktree; result is red, entry `tampered` false but `green` false and a `void` marker in the row); `test_dirty_tree_at_start_records_clean_false_and_is_not_green`; `test_store_changed_by_command_is_restored_and_tampered` (a command that rewrites `gate-evidence.json` in the state dir; store text is restored, entry red with `tampered=True`); `test_setup_runs_before_gates_and_failure_stops_run`; `test_slot_serializes_two_runs` (two threads with `slots=1` never overlap); `test_extra_commands_append_to_quick`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** `run_gates` per spec 5.2: read HEAD, check clean, compare `store.text()` before and after, append the entry and one `gate-runs.jsonl` row (`at, taskId, round, kind, command name, normalized first error, top-level paths, sha`, no output). **Step 4:** run → PASS. **Step 5:** controller commits.

### Task 5: Delivery commit

**Files:** Create `src/pitwall/agents/delivery.py`; Test `tests/agents/test_delivery.py`
**Dependencies:** none. **Tier:** Mid.

**Interfaces:**
- Consumes: `load_worktree_metadata(env, dispatch_id) -> WorktreeMetadata` from `workspace.py`.
- Produces: `Delivery(dispatch_id: str, sha: str | None, branch: str, changed_paths: tuple[str, ...])`; `deliver(env: Mapping[str, str], dispatch_id: str) -> Delivery`. Commits with a fixed author `pitwall-queue <queue@pitwall.invalid>`, message `pitwall: deliver <dispatch-id>`, `--no-verify`, `git add -A` (so `.gitignore` is respected).

- [ ] **Step 1: Write failing tests** (a worktree made with `prepare_isolated_worktree` in a temp repo) — `test_new_modified_deleted_renamed_files_are_in_the_commit`; `test_binary_file_is_in_the_commit`; `test_gitignored_file_is_not_committed` (Review Focus 6); `test_no_changes_returns_sha_none`; `test_deliver_twice_without_new_changes_is_idempotent` (second call returns the same sha, no new commit); `test_executor_commit_is_kept_and_remaining_changes_added` (executor already committed; uncommitted extra file lands in a second commit; `sha` is HEAD); `test_executor_made_hooks_do_not_run`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** with `workspace._run_git`-style subprocess calls (reuse the helper if importable, else a local one). **Step 4:** run → PASS. **Step 5:** controller commits.

### Task 6: Workspace adopt capability

**Files:** Modify `src/pitwall/agents/workspace.py`, `src/pitwall/agents/dispatch.py:274`; Test `tests/agents/test_workspace_adopt.py`
**Dependencies:** none. **Tier:** Critical.

**Interfaces:**
- Produces: `adopt_worktree(env: Mapping[str, str], *, from_dispatch_id: str, to_dispatch_id: str) -> WorktreeMetadata` (under `RepositoryLock`; rewrites `ownerDispatchId` to `to_dispatch_id`, keeps `dispatchId`, `branch` and `path`; raises `OwnershipError` if `from_dispatch_id` is not the current owner); a `--routing-adopt <dispatch-id>` shim argument, parsed beside `--routing-base`, that makes `resolve_workspace` adopt instead of create (the `WorkspaceRequest` dataclass gains `adopt: str | None = None`).

- [ ] **Step 1: Write failing tests** — `test_adopt_moves_owner_and_keeps_branch_and_path`; `test_adopt_by_non_owner_raises_ownership_error`; `test_apply_and_discard_use_new_owner` (old id now raises `OwnershipError`, new id works); `test_adopt_unknown_dispatch_raises`; `test_resolve_workspace_with_adopt_returns_existing_path_and_does_not_create_branch`; `test_routing_adopt_flag_parsed` (dispatch argument parsing test in the style of the existing `--routing-base` tests).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** run these plus `tests/agents/test_workspace.py` (or the existing workspace test file; find with `ls tests/agents | grep -i workspace`) → PASS. **Step 5:** controller commits.

### Task 7: Push-block environment

**Files:** Create `src/pitwall/agents/git_guard.py`; Test `tests/agents/test_git_guard.py`
**Dependencies:** none. **Tier:** Small.

**Interfaces:** Produces `push_block_env(env: Mapping[str, str], *, state_dir: Path) -> dict[str, str]` returning the executor environment additions `GIT_CONFIG_COUNT=1`, `GIT_CONFIG_KEY_0=core.hooksPath`, `GIT_CONFIG_VALUE_0=<state_dir>/queue-hooks`; it creates that directory with an executable `pre-push` script that prints a refusal and exits 1. It adds to any `GIT_CONFIG_COUNT` already present instead of replacing it.

- [ ] **Step 1: Write failing tests** (real git, bare remote in a temp dir) — `test_plain_push_is_refused` (with the env applied, `git push` to the remote exits non-zero and the remote has no new commit); `test_no_verify_push_is_not_blocked` (documents the stated limit: this guard is not a boundary); `test_existing_git_config_env_is_extended`; `test_hook_dir_is_private_and_script_executable`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 8: Serial merge with resumable state

**Files:** Create `src/pitwall/agents/merge.py`; Test `tests/agents/test_merge.py`
**Dependencies:** Tasks 3, 4, 5. **Tier:** Critical.

**Interfaces:**
- Consumes: `RepositoryLock`, `run_gates`, `EvidenceStore`, `GateConfig`.
- Produces: `integration_branch_name(queue_id: str) -> str` (`pitwall-queue/<queue_id>`); `IntegrationWorktree(path: Path, branch: str, base_sha: str)`; `ensure_integration(env, repo: Path, *, queue_id: str, base_sha: str) -> IntegrationWorktree` (creates the branch and a runtime-owned worktree under `state_root/integration/<queue_id>`; idempotent); `MergeOutcome(status: str, merged_sha: str | None, tip_sha: str | None, detail: str)` with status in `merged | conflict | red | base_red | refused`; `merge_task(env, repo: Path, *, queue_id: str, task_id: str, branch: str, delivery_sha: str, config: GateConfig, store: EvidenceStore, log: GateRunLog, dispatch_id: str, resume: bool = False) -> MergeOutcome`. Merge state file `merge-state-<task_id>.json` in the queue state, written at the start and end of each step (`lock`, `precheck`, `merge`, `gates`, `verify`). Merge lock: `merge.lock` under the queue state with `flock`.

- [ ] **Step 1: Write failing tests** (temp repo, two task branches) — `test_merges_with_no_ff_and_records_merge_tip_evidence` (first-parent merge commit exists; a `merge-tip` entry for the new tip); `test_two_tasks_merge_one_at_a_time_under_lock` (two threads; second waits; both end merged); `test_refuses_while_git_merge_in_progress` (`status == "refused"`); `test_requires_delivery_green_evidence` (no green `quick` entry for `delivery_sha` with the current `setup_hash` → `refused`; Review Focus 1 variant); `test_empty_gate_config_refused` (Review Focus 1); `test_conflict_aborts_cleanly_and_reports_conflict` (merge aborted, integration tree clean, `status == "conflict"`); `test_red_merge_tip_reports_red_and_marks_nothing_merged`; `test_task_marked_merged_only_when_tip_contains_delivery_sha`; `test_resume_after_kill_between_merge_and_gates_runs_only_remaining_steps` (Review Focus 5: state file says `merge` done; resume does not create a second merge commit); `test_resume_with_stale_state_for_other_task_is_rejected`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** per spec 5.4. **Step 4:** PASS. **Step 5:** controller commits.

### Task 9: Base health and landing

**Files:** Create `src/pitwall/agents/landing.py`; Test `tests/agents/test_landing.py`
**Dependencies:** Task 8. **Tier:** Critical.

**Interfaces:**
- Produces: `BaseHealth(directory: Path)` with `is_red() -> bool`, `mark(sha: str, *, red: bool, fix_task: str | None = None) -> None`, `read() -> dict`; `LandOutcome(status: str, base_sha: str | None, detail: str)` with status `landed | up_to_date | base_red | conflict | refused | red` (`red`: the gates were red on the tip made by merging a moved base; the integration branch is reset first); `land(env, repo: Path, *, queue_id: str, base_branch: str, config: GateConfig, store: EvidenceStore, log: GateRunLog) -> LandOutcome`. `merge_task` (Task 8) must call `BaseHealth.is_red()` first and return `base_red`; update Task 8's tests accordingly when this task lands.

- [ ] **Step 1: Write failing tests** — `test_land_fast_forwards_when_base_unmoved_and_removes_integration_branch`; `test_land_when_base_moved_merges_base_in_gates_then_fast_forwards` (Review Focus 4: both the maintainer's commit and the queue's work are present afterwards); `test_land_refuses_with_dirty_base_checkout`; `test_land_conflict_reports_conflict_and_leaves_base_untouched`; `test_base_red_blocks_further_merges_until_cleared`; `test_full_gates_run_on_tip_when_base_gate_enabled`; `test_next_merge_after_land_creates_new_integration_branch_from_new_base`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** per spec 5.4 and 5.5. **Step 4:** PASS. **Step 5:** controller commits.

### Task 10: Workflow schema additions

**Files:** Modify `src/pitwall/agents/workflow.py` (task key allow-list at the `_require_keys` call near line 350, `defaults` validation, `_normalize_verify`); Test `tests/agents/test_workflow_gates.py`
**Dependencies:** Task 1. **Tier:** Mid.

**Interfaces:** Task keys (optional): `gates` (array of argv arrays added to the task's gates), `merge` (boolean), `fixRoute` (a route object validated like `route`), `maxFixRounds` (non-negative int). Defaults keys: `gates` (the `GateConfig` object of Task 1: `quick`, `full`, `setup`, `slots`, `baseGate`), `maxFixRounds` (default 3). Normalized output carries `gates`, `merge`, `fixRoute`, `maxFixRounds` for every task (explicit defaults). `workflow_digest` of a document without the new keys is unchanged.

- [ ] **Step 1: Write failing tests** — `test_documents_without_new_keys_normalize_and_digest_as_before` (digest equals the value from the current main for a fixture document; record it in the test); `test_gates_must_be_argv_arrays`; `test_merge_requires_write_mode_and_isolated_or_auto_workspace`; `test_merge_requires_gate_commands_in_defaults_or_task` (Review Focus 1); `test_fix_route_validated_like_route`; `test_max_fix_rounds_must_be_non_negative_int`; `test_verify_folded_into_gates_when_merge_or_gates_present` (normalized `gates` contains the `verify` commands; the task's `verify` list is emptied) and `test_verify_untouched_without_gates_or_merge`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** additively; do not change `schemaVersion`. **Step 4:** run these plus `tests/agents/test_workflow.py` → PASS. **Step 5:** controller commits.

### Task 11: Scheduler integration: deliver, gate, fix rounds, merge

**Files:** Modify `src/pitwall/agents/scheduler.py` (`_execute_task`, `_run_verification` call sites, `_ProductionRunner.__call__` and `_child_env`, `TERMINAL_SUCCESS`, `_initial_state`); Test `tests/agents/test_scheduler_delivery.py`
**Dependencies:** Tasks 4, 5, 6, 7, 8, 9, 10. **Tier:** Critical.

**Interfaces:**
- Consumes: everything above. A task with `gates` non-empty or `merge` true takes the new path; all others take today's `_run_verification` path unchanged.
- Produces: per-task state fields `deliverySha`, `gateRounds` (list of `{round, dispatchId, green, evidencePath}`), `mergeState`; state `merged` added to the success states only for tasks with `merge` true; the runner receives `task` copies carrying `adopt` (the previous dispatch id) and `fixOutput` (the failing command's `output_tail`) on fix rounds, and `_ProductionRunner` turns `adopt` into `--routing-adopt` and prepends `fixOutput` to the prompt; `push_block_env` is merged into the child environment for write tasks.

- [ ] **Step 1: Write failing tests** (extend `FakeRunner` style from `tests/agents/test_scheduler.py`; a fake runner that edits files in a real temp worktree) — `test_green_task_is_delivered_gated_and_merged` (state `merged`, integration branch contains the change); `test_red_gate_starts_fix_round_with_adopt_and_output` (second runner call sees `adopt` equal to the first dispatch id and `fixOutput` containing the failure); `test_fix_rounds_exhausted_ends_verification_failed_and_dependents_blocked`; `test_fix_route_used_on_fix_rounds`; `test_no_changes_means_nothing_delivered_and_no_gates_and_task_succeeds_without_merge`; `test_merge_conflict_runs_fix_round_merging_integration_tip` ; `test_task_without_gates_or_merge_behaves_as_before` (existing verify path); `test_resume_after_scheduler_death_between_gate_and_merge_does_not_merge_twice` (Review Focus 5); `test_gate_failure_output_not_in_state_json` (only paths and exit codes in state).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** a helper `_deliver_and_gate(...) -> tuple[str, str | None]` called where `_run_verification` is called today (both call sites), looping fix rounds through the same `runner`. **Step 4:** run `tests/agents/test_scheduler.py tests/agents/test_scheduler_delivery.py -q | tail -40` → PASS. **Step 5:** controller commits.

### Task 12: `runs` commands and crash tests

**Files:** Modify `src/pitwall/agents/cli.py` (`_add_run_commands` near line 1653, handler near line 2066); Test `tests/agents/test_runs_delivery_cli.py`, `tests/agents/test_delivery_crash.py`
**Dependencies:** Task 11. **Tier:** Mid (CLI), Critical (crash tests).

**Interfaces:** `pitwall agents runs deliver <dispatch-id>` (commit and gate; prints sha and green/red), `runs merge <dispatch-id> [--resume]`, `runs land [--queue-id ID]`, `runs evidence <sha>` (prints entries). Exit codes: 0 success, 1 red or refused, 2 usage.

- [ ] **Step 1: Write failing tests** — CLI: `test_deliver_prints_sha_and_green`; `test_merge_without_evidence_exits_1`; `test_evidence_lists_entries_for_sha`; crash (real subprocesses, killed with SIGKILL): `test_kill_during_gate_leaves_no_evidence_and_rerun_works`; `test_kill_between_merge_and_gates_then_resume_merges_once`; `test_kill_scheduler_mid_fix_round_then_resume_continues_same_task`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement** wiring only. **Step 4:** PASS (`| tail -40`). **Step 5:** controller commits.

### Task 13: Stage 1 documentation and gate

**Files:** Modify `docs/agents/workflows.md`, `docs/agents/worktree-dispatch.md`, `docs/agents/architecture.md`, `CHANGELOG.md`; Create `docs/agents/delivery.md`
**Dependencies:** Task 12. **Tier:** Small.

- [ ] **Step 1:** Write `delivery.md` (delivery commit, gates, evidence and its stated limits, fix rounds, integration branch, `land`, pushes guard and its limit) and update the others; the architecture doc keeps "no daemon" and notes Stage 1 adds none.
- [ ] **Step 2:** Run the repository's doc checks exactly as `.github/workflows/ci.yml` runs them (link checker scans code fences; mind the detect-secrets `pwd` trap noted in the repo's docs gate), then `make test-fast | tail -40` and `uv run ruff check . && uv run ruff format --check .`.
- [ ] **Step 3:** Expected: all green. Controller commits with `-s` (DCO).

---

## Stage 2: The persistent queue

### Task 14: Queue store

**Files:** Create `src/pitwall/agents/queue_store.py`; Test `tests/agents/test_queue_store.py`
**Dependencies:** Tasks 1, 3. **Tier:** Critical.

**Interfaces:**
- Produces: `QUEUE_STATES = ("proposed","pending","ready","running","waiting_for_answer","delivered","gated","merged","parked","held","cancelled","failed","succeeded")`; `queue_directory(env, repo_root: Path) -> Path` (`state_root/queues/<sha256-of-git-common-dir>`); `QueueStore(env, repo_root)` with `read() -> dict`, `edit(fn: Callable[[dict], None]) -> None` (queue lock, atomic write, `.prev` copy only when the current file parses), `add(tasks: Sequence[Mapping]) -> list[str]` (ids `T-001`…; validates `dependsOn` exist and form no cycle), `set(task_id, **fields)`, `cancel(task_id)`, `approve(task_id)` (`proposed` to `pending`), `config() -> dict` and `set_config(section: str, value: Mapping) -> None` (sections `gates`, `push`, `inspection`; `gates` validated with `parse_gate_config`; changing it stores a new `setupHash`); `QueueCorruptError` carrying the restore hint when `queue.json` does not parse and `.prev` does.

- [ ] **Step 1: Write failing tests** — `test_ids_increment_and_deps_validated`; `test_dependency_cycle_rejected`; `test_corrupt_queue_stops_with_restore_hint_and_repairs_nothing` (Review Focus 7); `test_prev_not_overwritten_by_broken_file`; `test_two_processes_adding_concurrently_get_distinct_ids` (real `multiprocessing`); `test_approve_only_moves_proposed`; `test_cancel_any_state_except_merged`; `test_set_gates_rejects_shell_string_and_changes_setup_hash`; `test_queue_directory_stable_for_same_repo_and_distinct_for_two`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 15: Queue runner

**Files:** Create `src/pitwall/agents/queue_runner.py`; Modify `src/pitwall/agents/scheduler.py` (factor `_run_state_machine`'s task source behind a small `TaskSource` protocol so the workflow runner and queue runner share `_execute_task`; workflow behavior unchanged); Test `tests/agents/test_queue_runner.py`
**Dependencies:** Tasks 11, 14. **Tier:** Critical.

**Interfaces:**
- Produces: `ready_task_ids(state: Mapping[str, Any]) -> list[str]` (pending tasks whose write dependencies are `merged` and read dependencies `succeeded`, ordered by `priority` descending then id); `run_queue(env, repo_root: Path, *, runner: TaskRunner | None = None, max_concurrency: int | None = None) -> dict[str, Any]` (foreground; one scheduler per queue via a runner lease; pins the base commit and creates the integration branch on first run; every worktree gets the explicit base or the current integration tip; re-reads `queue.json` each cycle; returns when nothing is runnable); `wait_for_attention(env, repo_root, *, timeout_seconds: float | None = None) -> str` (blocks until a decision, red base or empty queue; returns `"decision"|"base_red"|"idle"|"timeout"`).

- [ ] **Step 1: Write failing tests** — `test_priority_then_id_order`; `test_dependent_starts_only_after_dependency_merged_and_sees_its_files` (Review Focus: dependent branches from the integration tip); `test_read_dependency_ready_on_succeeded`; `test_max_concurrency_and_provider_limits_respected`; `test_second_runner_refused_while_first_alive`; `test_restart_reenters_running_task_with_dead_runner`; `test_maintainer_edits_to_source_checkout_do_not_leak_in` (dirty source checkout does not fail the run; its changes are absent from worktrees); `test_workflow_runner_behavior_unchanged` (re-run `tests/agents/test_scheduler.py` in the same command).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS (`| tail -40`). **Step 5:** controller commits.

### Task 16: Queue commands, MCP tool and skill guidance

**Files:** Create `src/pitwall/agents/queue_cli.py`; Modify `src/pitwall/agents/cli.py`, `src/pitwall/agents/mcp_tools.py`; Test `tests/agents/test_queue_cli.py`
**Dependencies:** Tasks 14, 15. **Tier:** Mid.

**Interfaces:** `add_queue_commands(subparsers) -> None` and `handle_queue(args, env) -> int` registered under `pitwall agents queue`: `add --file`, `show [--json]`, `set <id> k=v...`, `set gates|push|inspection <json-file>`, `approve <id>`, `cancel <id>`, `run`, `wait`, `explain <id>`, `doctor`; a read-and-add MCP tool `queue` (operations `show`, `add`) in `mcp_tools.py`, hidden unless the orchestrator role is present, following how `project_control` is gated. `explain` returns the rule that holds the task (unmet dependency, parked reason, concurrency, base red). `doctor` reports, never deletes: unparseable files, stale lock, orphaned worktrees under the state root, stale `*.tmp`, and a note that a queue directory shared across machines is unsupported.

- [ ] **Step 1: Write failing tests** — `test_add_show_roundtrip_json`; `test_explain_names_unmet_dependency`; `test_set_gates_then_show_includes_setup_hash`; `test_doctor_reports_orphan_worktree_and_does_not_delete_it`; `test_mcp_queue_tool_hidden_without_orchestrator_role` and `test_mcp_queue_add_validates_like_cli`; `test_exit_codes` (0 ok, 1 refused, 2 usage).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** Then find where the routing skill text lives (`grep -rl "subagent-model-routing" docs src` ) and add a short "queue" section naming `queue add`, `queue run` in the background, `queue wait`, `queue decide`. **Step 4:** PASS. **Step 5:** controller commits.

---

## Stage 3: Parking, decisions, away summary, push verdict

### Task 17: Parking and decisions

**Files:** Create `src/pitwall/agents/decisions.py`; Modify `src/pitwall/agents/queue_runner.py`, `src/pitwall/agents/queue_cli.py`; Test `tests/agents/test_decisions.py`
**Dependencies:** Tasks 15, 16. **Tier:** Critical.

**Interfaces:**
- Produces: reason codes `fix_rounds_exhausted | merge_conflict | ask_unanswered | base_red | route_down | gate_command_needed`; `park(state: dict, task_id: str, reason: str, *, detail: str) -> None` (sets `parked`, sets every transitive dependent `held`); `release(state: dict, task_id: str) -> None` (back to `pending`, dependents back from `held` when no other parked ancestor remains); `Decision(task_id, reason, unblocks: int, age_seconds: float, question: str, evidence: str, recommendation: str)`; `open_decisions(state, *, now: str) -> list[Decision]` ranked by `unblocks` descending, then age descending; `answer(env, repo_root, task_id: str, choice: str) -> None` (asks go through the existing mailbox answer path; a parked task takes `retry`, `retry_stronger_route`, `edit_brief:<text>` or `cancel`; `gate_command_needed` with `yes` runs `set_config("gates", ...)`). Commands: `queue decide [--json]`, `queue answer <id> <choice>`.

- [ ] **Step 1: Write failing tests** — `test_park_holds_transitive_dependents_and_leaves_independent_work`; `test_runner_continues_independent_tasks_while_one_is_parked`; `test_runner_stops_only_when_nothing_runnable`; `test_decisions_ranked_by_unblocked_count_then_age`; `test_recommendation_from_ask_options_and_from_last_failure_summary`; `test_release_keeps_dependents_held_while_another_ancestor_parked`; `test_answer_retry_stronger_route_changes_route_and_requeues`; `test_gate_command_needed_yes_updates_gates_and_new_setup_hash`; `test_ask_answer_uses_mailbox` (answer file appears with the offered choice).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement**; the runner calls `park` where the Stage 1 path returns `verification_failed`, a conflict past its rounds, an unanswered ask past `maxAsks`, or `base_red`. **Step 4:** PASS. **Step 5:** controller commits.

### Task 18: Away summary and cost

**Files:** Create `src/pitwall/agents/since.py`; Modify `src/pitwall/agents/queue_cli.py`; Test `tests/agents/test_since.py`
**Dependencies:** Task 17. **Tier:** Mid.

**Interfaces:** `since_report(env, repo_root, *, window: str = "last-seen", mark: bool = False) -> dict[str, Any]` with keys `merged`, `stuck`, `waiting_on_you`, `cost`, `pushed` (always `false`), `latest_events`; `window` is `last-seen`, `24h` or `7d`; `mark=True` stores the seen time in the queue state. Cost per task sums usage over every attempt and fix round by dispatch id, read through the same loaders as `runs usage` (`session_usage.load_finished`, `token_usage`); a task with no usage record reports `null`, never zero. Command `queue since [--window W] [--json] [--mark]`.

- [ ] **Step 1: Write failing tests** — `test_report_lists_merged_stuck_waiting`; `test_window_filters_events`; `test_mark_moves_seen_time`; `test_cost_sums_attempts_and_fix_rounds`; `test_missing_usage_is_null_not_zero`; `test_pushed_is_false`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 19: Push verdict

**Files:** Create `src/pitwall/agents/push_check.py`; Modify `src/pitwall/agents/queue_cli.py`; Test `tests/agents/test_push_check.py`
**Dependencies:** Tasks 9, 14, 16 (Task 16 creates `queue_cli.py`, which this task modifies). **Tier:** Small.

**Interfaces:** `push_verdict(env, repo_root, *, base_branch: str, now: str | None = None) -> dict[str, Any]` returning `{"verdict": ..., "merged_tasks": int, "commits": int, "oldest_age_hours": float | None, "unlanded_merged_tasks": int, "detail": str}`; verdict is the first that applies of `NOTHING`, `BLOCKED`, `LARGE`, `READY`, `NOT YET`. Counting: first-parent merge commits in `<remote>/<base>..<base>` whose subject names a task id, distinct ids, as of the last fetch (no fetch, no network). Thresholds come from `config()["push"]` (defaults 10, 50, unset). Exit code always 0. Command `queue push-check [--json]`.

- [ ] **Step 1: Write failing tests** — one per verdict row, including precedence (`test_blocked_beats_ready`, `test_nothing_beats_blocked`, `test_large_beats_ready`); `test_task_merged_twice_counts_once`; `test_no_tracking_ref_counts_since_start_and_says_so`; `test_max_age_makes_ready_below_min_tasks`; `test_command_never_fetches_or_pushes` (a fake `git` on PATH records its argv; no `fetch` or `push`).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 20: Stage 2 and 3 documentation and full gate

**Files:** Create `docs/agents/queue.md`; Modify `docs/agents/architecture.md`, `docs/agents/workflows.md`, `CHANGELOG.md`
**Dependencies:** Tasks 16, 17, 18, 19. **Tier:** Small.

- [ ] **Step 1:** Document the queue (state location and files, task record, states and their meaning next to workflow states, runner and `wait`, `decide` and `answer`, `since`, `push-check`, the integration branch workflow `queue run` then review then `runs land`), including the stated limits (one host, not a security boundary, the push guard is not a boundary).
- [ ] **Step 2:** Run every command in `.github/workflows/ci.yml` locally as the repository requires: whole-tree ruff and format check, the lint job, type checking, semgrep, pip-audit, doc checks, the docker builds, and `make test-fast | tail -40` (one suite at a time, `-n` capped at 8). Run the journey runner once at the end (`tests/agents/test_journeys.py` and the harness the repo documents) because per-suite gates skip harness-only journeys.
- [ ] **Step 3:** Expected: every command exits 0. Report any failure with its output and fix it before finishing; do not note it as a gap.
- [ ] **Step 4:** Controller commits with `-s` and opens one pull request from one integration branch for the whole batch.

---

## Continuation: Stages 4 to 6

Spec sections 8 to 10 (checks advice, repeated failures and the guard registry, the board). They depend on Tasks 3, 4, 14, 16 and 17. Every CLI task in these stages also moves the release gates, so each stage ends with a pins task (the lessons of Stages 1 to 3: a new argparse flag is a counted surface; the CLI journey needs a fixture per command path; reviewed-binding hashes pin test files; a fake sha in a fixture trips detect-secrets).

### Review Focus for Stages 4 to 6

1. `queue checks` reads files and runs nothing: patched `subprocess`, `os.system` and `os.exec*` raise during every scan and report (Task 21).
2. `queue checks gates --apply` never removes a configured gate, never runs one, and refuses without a tty answer or `--yes` (Task 22).
3. The board is driven only through the key: no key, wrong key, a write without the page's own Origin (even with the key), and a wrong Host header are all refused; it binds 127.0.0.1 only; static files are a whitelist, so `..` and encoded traversal 404; the key is never printed or logged (Task 28).
4. One task's red, fix, red loop is one incident; a full cap of three proposals drops nothing; a rejected signature stays rejected until its incidents in the window double (Task 24).
5. A guard task never writes the registry; the runtime adds the entry after the merge, through the merge lock and the quick gates; a killed runtime commit recovers (Task 25).
6. A corrupt report, state, inspection or registry file stops the command with the restore hint and nothing is repaired (Tasks 21, 24, 25).
7. Every new command refuses cleanly with `pitwall agents: <message>` and exit 1 outside a git repository, never a traceback (Tasks 22, 26, 30).

## Stage 4: Checks advice

### Task 21: Checks scanner, report and state

**Files:** Create `src/pitwall/agents/checks.py`; Test `tests/agents/test_checks.py`
**Dependencies:** Tasks 3, 14. **Tier:** Mid.

**Interfaces:**
- `class ChecksError(ValueError)`.
- `scan_project(repo_root: Path) -> dict[str, Any]`: reads files only, under `repo_root` (a symlink resolving outside it is not read); returns `{"schemaVersion": 1, "existing": [{"key": str, "kind": "linter" | "typecheck" | "test" | "ci" | "precommit" | "lockfile", "tool": str, "source": str, "argv": list[str] | None}], "suggestions": [{"key": str, "priority": "important" | "useful" | "optional", "title": str, "why": str, "next": str}]}`. Inputs: `pyproject.toml`, `package.json`, `Makefile` targets, `.github/workflows/`, `.forgejo/workflows/`, `.pre-commit-config.yaml`, lockfiles and marker files (`ruff.toml`, `mypy.ini`, `tox.ini`, `.eslintrc*`, `tsconfig.json`).
- Suggestion keys and priorities (fixed catalogue): important `no-gates-configured`, `noop-gate` (a configured gate argv that checks nothing: `true`, `["sh", "-c", "exit 0"]`, `["exit", "0"]`, `[":"]`), `no-test-runner`, `gate-always-red` (a gate command with 3 or more red rows and no green row in `gate-runs.jsonl`); useful `no-linter`, `no-type-check`, `tests-not-in-ci`, `manifest-without-lockfile`; optional `no-precommit`, `no-ci-config`. A suggestion that no longer applies disappears.
- `build_report(env: Mapping[str, str], repo_root: Path) -> dict[str, Any]`: `scan_project` plus the queue's gate configuration and `gate-runs.jsonl`, with `dismissed: bool` on each suggestion and a top-level `hidden: bool`.
- `write_report(env, repo_root, report) -> Path | None`: writes `checks-report.json` under the queue state through `atomic_write_json`; returns `None` and writes nothing when the repository has no queue.
- `dismiss(env, repo_root, key: str) -> None`, `restore(env, repo_root, key: str) -> None`, `set_hidden(env, repo_root, hidden: bool) -> None`: state in `checks-state.json` (`{"schemaVersion": 1, "dismissed": [...], "hidden": bool}`) under the queue lock; an unknown key raises `ChecksError`; a dismissed suggestion stays away across scans.

- [ ] **Step 1: Write failing tests** — `test_scan_reads_files_and_runs_nothing` (patch `subprocess.run`, `subprocess.Popen`, `os.system` to raise); `test_detects_pyproject_ruff_mypy_pytest`; `test_detects_package_json_scripts_and_lockfile`; `test_makefile_targets_found`; `test_workflow_files_github_and_forgejo`; `test_precommit_config_found`; `test_each_catalogue_suggestion_fires_and_clears` (parametrized over every key); `test_noop_gate_variants`; `test_gate_always_red_needs_three_reds_and_no_green`; `test_report_written_only_with_a_queue`; `test_dismiss_restore_persist_and_dismissed_stays_away`; `test_unknown_key_raises`; `test_corrupt_state_stops_with_restore_hint_and_repairs_nothing`; `test_symlink_leaving_repo_is_not_read`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 22: `queue checks` commands

**Files:** Modify `src/pitwall/agents/queue_cli.py`, `src/pitwall/agents/checks.py`; Test `tests/agents/test_queue_checks_cli.py`
**Dependencies:** Tasks 16, 21. **Tier:** Mid.

**Interfaces:**
- `queue checks` prints the report (existing checks, open suggestions with priority and next step; "the files say this is set up", never "this works"); `--json` prints the report document. With no queue it prints and writes nothing; with one it also writes `checks-report.json`.
- `queue checks show <key>` prints what the suggestion's investigation and plan would cover. `queue checks plan <key>` adds one `proposed` read-mode task with `source: "checks"`, a title naming the suggestion and an inline `prompt` that asks for an investigation and a plan document as its output, then prints the task id; it starts only after `queue approve`. With no queue it exits 1 saying a queue must be created first. `queue checks dismiss <key>` / `restore <key>`; `queue checks off` / `on`.
- `propose_gates(report: Mapping[str, Any], configured: Mapping[str, Any]) -> dict[str, Any]` in `checks.py` returns `{"quick": [argv, ...], "full": [argv, ...], "added": [...]}`: linters and type checkers into `quick`, the test runner added to `full`, built only from `existing` entries that carry an `argv`; every already configured command is kept in place.
- `queue checks gates` prints the proposal; `--apply` writes it into the queue config through `QueueStore.set_config("gates", ...)` after the maintainer approves: it asks on a tty and refuses with exit 1 and a message naming `--yes` when stdin is not a tty and `--yes` is absent. It never removes a configured gate and never runs a command.
- `queue show` prints one line `checks: <n> important suggestion(s) open` while an important suggestion is open and not dismissed, unless `queue checks off`.

- [ ] **Step 1: Write failing tests** — `test_checks_prints_report_and_writes_only_with_a_queue`; `test_show_describes_one_suggestion`; `test_plan_adds_one_proposed_read_task_with_source_checks`; `test_plan_without_a_queue_exits_1`; `test_dismissed_card_does_not_return`; `test_off_hides_marker_and_report_but_touches_no_gate`; `test_gates_proposal_keeps_configured_commands`; `test_apply_asks_and_refuses_non_tty_without_yes`; `test_apply_with_yes_writes_gates_and_runs_nothing`; `test_red_marker_shows_while_important_open`; `test_commands_refuse_cleanly_outside_a_git_repo` (one line, exit 1, no traceback).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 23: Stage 4 documentation and release pins

**Files:** Modify `docs/agents/queue.md`, `CHANGELOG.md`, `tests/release/cli_fixtures.json`, `tests/release/test_cli_all_commands_journey.py` (`EXPECTED_CLI_SURFACES` only), `scripts/release/run-user-journeys.sh` (the count in the J36 label only), `release_acceptance/denominator.json`, `release_acceptance/surface-test-map.json` (only if a new MCP surface exists; none is expected), `release_acceptance/reviewed-bindings.json`, `.secrets.baseline` (only if the scan reports a finding in a new fixture or test)
**Dependencies:** Task 22. **Tier:** Small.

- [ ] **Step 1:** Document `queue checks` in `docs/agents/queue.md` (reads files and runs nothing, the report, acting on it, the gates proposal and its approval, the marker and `off`) and add a changelog entry.
- [ ] **Step 2:** Add one `cli_fixtures.json` entry per new command path (`pitwall|agents queue checks`, `... checks show`, `plan`, `dismiss`, `restore`, `gates`, `off`, `on`): run each exactly as the J36 harness does (a non-git temp directory, HOME and XDG under it), assert the real exit code and a short `stderr_contains` (`not a git repository` for commands that need the repository). Set `EXPECTED_CLI_SURFACES` and the label count to the new total printed by `test_every_argument_surface_is_registered_and_documented`.
- [ ] **Step 3:** Move `release_acceptance/denominator.json` (`cli_arguments:cli` and `total`, with a dated reason note) by the same delta; run `uv run --frozen python -m tools.release_acceptance.bind_surfaces` to bind the new surfaces and refresh the hashes of the edited test files; run `uv run --frozen python -m tools.release_acceptance.review_records` and expect `review records are current`.
- [ ] **Step 4:** Run, one suite at a time: `uv run pytest tests/release_acceptance -q -p no:randomly --no-cov | tail -3`; the J36 journey (`PITWALL_JOURNEY_HARNESS=1 uv run --frozen pytest -q -m release tests/release/test_cli_all_commands_journey.py -p no:randomly --no-cov | tail -4`, which uses the shared test database); `uv run python tools/security/check_secrets.py | tail -1`; whole-tree ruff, format check and `mypy --strict src/`. Expect every command to pass. **Step 5:** controller commits.

## Stage 5: Repeated failures and the guard registry

### Task 24: Inspection scan

**Files:** Create `src/pitwall/agents/inspection.py`; Modify `src/pitwall/agents/gates.py` (one field); Test `tests/agents/test_inspection.py`, `tests/agents/test_gates.py`
**Dependencies:** Tasks 3, 4, 14, 17. **Tier:** Mid.

**Interfaces:**
- `gates.py`: each `gate-runs.jsonl` row gains `"pathCounts": {top_level_path: files_changed}` beside the existing `paths` (the spec's "area" needs counts, which the existing rows do not carry). Rows written before this change lack the key; readers treat it as `{}`. Existing keys and their meaning do not change.
- `@dataclass(frozen=True) class Incident: signature: str; task_id: str; command: str; area: str | None; at: str`.
- `incidents(rows: Iterable[Mapping[str, Any]], *, now: str, window_days: int) -> list[Incident]`: red rows only, one incident per (signature, task) however many fix rounds it took; `area` is the top-level path with the highest `pathCounts` value (ties break alphabetically; `None` when the row has no counts).
- `scan(env: Mapping[str, str], repo_root: Path, *, now: str | None = None, force: bool = False) -> list[str]`: returns the ids of tasks it added. Reads `config.inspection` with defaults `{"mode": "on", "minRepeats": 2, "windowDays": 30, "classMinRepeats": 2, "classWindowDays": 90, "classProjectRepeats": 3, "maxProposed": 3, "registryPath": ".pitwall/guards.json"}`; `mode: "off"` returns `[]`. A signature with `minRepeats` incidents inside `windowDays`, or a (command, area) pair due by the class rule (2 incidents in 90 days, or 3 across the project), becomes one `proposed` task with `source: "inspection"`, a title naming the signature (redacted text only), and an inline `prompt` that asks for the cheapest guard that works (a gate test written red first, an instruction line in the file the brief names, or nothing), tells the executor to write `guard-report.json` in its task directory (`{"kind": "gate" | "instruction" | "nothing", "explanation": "<one sentence>", "gateArgv": [...] | null, "test": "<test id>" | null}`) naming the gate command that runs its new test, and forbids it from editing the registry file. At most `maxProposed` inspection tasks are `proposed` at once; a due signature beyond the cap waits for the next scan and nothing is dropped. A scan changes nothing in `queue.json` except adding those tasks.
- State `inspection.json` under the queue directory: `{"schemaVersion": 1, "snoozed": {task_id: until}, "rejected": {signature: incident_count_at_rejection}, "lastScan": str}`, rebuilt from the log on each scan. A cancelled inspection task rejects its signature until its incidents in the window reach double the recorded count. `snooze(env, repo_root, task_id: str, days: int = 14) -> None` holds a proposed task and proposes it again when the window expires and it still repeats. A scan run from `queue run` happens at most hourly (`lastScan`); `force=True` ignores that.

- [ ] **Step 1: Write failing tests** — `test_path_counts_recorded_and_old_rows_read_as_empty` (gates); `test_one_task_red_fix_red_counts_once`; `test_two_tasks_same_signature_propose_one_task`; `test_below_min_repeats_proposes_nothing`; `test_window_excludes_old_incidents`; `test_class_and_area_due_at_two_in_ninety_days`; `test_class_due_at_three_across_the_project`; `test_cap_of_three_drops_nothing_and_next_scan_adds_the_rest`; `test_cancelled_proposal_stays_rejected_until_incidents_double`; `test_snooze_holds_then_reproposes_if_still_repeating`; `test_mode_off_scans_nothing`; `test_scan_changes_only_added_tasks`; `test_hourly_limit_and_force`; `test_secret_in_error_is_never_in_title_or_prompt`; `test_corrupt_inspection_state_stops_with_restore_hint`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 25: Guard registry

**Files:** Create `src/pitwall/agents/guards.py`; Test `tests/agents/test_guards.py`
**Dependencies:** Tasks 8, 9, 24. **Tier:** Critical (merge path).

**Interfaces:**
- `class GuardsError(ValueError)`.
- Registry file at `config.inspection.registryPath` (default `.pitwall/guards.json`), tracked: `{"schemaVersion": 1, "guards": [{"id": str, "title": str, "explanation": str, "kind": "gate" | "instruction" | "nothing", "guards": {"signature": str | None, "class": str | None, "area": str | None}, "gate": {"argv": list[str], "test": str} | None, "taskId": str, "date": str, "state": "active" | "retired"}]}`. `explanation` is one sentence (at most 300 characters, no newline); it never holds a log excerpt.
- `read_registry(repo_root: Path, relative_path: str) -> dict[str, Any]`: validates on read; a corrupt file raises `GuardsError` with the restore hint; a missing file is an empty registry.
- `guard_measures(entry: Mapping[str, Any], rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]` returns `{"caughtSinceBuilt": int, "runsSinceBuilt": int, "lastRed": str | None}` for a gate guard (red rows after its date whose failing command and test match its `gate`); computed when shown and never written back.
- `did_not_hold(entries: Sequence[Mapping[str, Any]], found: Sequence[Incident]) -> list[dict[str, Any]]`: an entry with only a signature is matched by signature, one with a class and area by class and area, counting only incidents after the entry's date.
- `record_guard(env, repo_root, task_id: str) -> None` and `retire_guard(env, repo_root, guard_id: str) -> None`: a runtime commit with `source: "runtime"` through the merge path of Tasks 8 and 9 (read `merge.py`: take the merge lock, `ensure_integration`, write the registry in the integration worktree, commit, run the `quick` gates on the new tip, record the result); it lands with the rest on `queue land`. `record_guard` reads the task's validated `guard-report.json` and its `taskId`, builds the entry (signature, class, area from the inspection state), and is idempotent for a task already recorded. `retire_guard` sets `state: "retired"` and never deletes.

- [ ] **Step 1: Write failing tests** — `test_registry_round_trip_and_missing_file_is_empty`; `test_explanation_must_be_one_sentence_without_excerpt`; `test_measures_computed_and_never_written`; `test_caught_counts_only_matching_red_rows_after_merge`; `test_did_not_hold_by_signature_and_by_class_and_area`; `test_incidents_before_the_guard_date_do_not_count`; `test_record_takes_merge_lock_and_runs_quick_gates`; `test_record_is_idempotent`; `test_retire_keeps_the_entry`; `test_corrupt_registry_stops_with_restore_hint_and_repairs_nothing`; `test_runtime_commit_lands_with_queue_land`; `test_killed_runtime_commit_recovers_without_a_second_commit` (kills a real process after the commit and before the gate).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 26: Inspection and guards wiring

**Files:** Modify `src/pitwall/agents/queue_runner.py`, `src/pitwall/agents/queue_cli.py`, `src/pitwall/agents/decisions.py`, `src/pitwall/agents/checks.py`; Test `tests/agents/test_inspection_wiring.py`
**Dependencies:** Tasks 22, 24, 25. **Tier:** Critical.

**Interfaces:**
- `queue inspection` runs `scan(..., force=True)` and lists the open repeated failures and the proposals; `queue inspection snooze <task_id> [--days 14]`. `queue guards` lists the registry with its measures; `queue guards retire <guard_id>`. `queue approve` and `queue cancel` already act on inspection proposals; cancel registers the rejection.
- The runner calls `scan(..., force=False)` during its cycles (at most hourly). When a task with `source: "inspection"` merges, the runtime reads its `guard-report.json` (validate on read; a missing or invalid file parks the task with a decision saying so, never trusting executor text) and calls `record_guard`. For `kind: "gate"`: if a configured gate already runs the guard's `gateArgv` the guard is enforced when it merges; if none does, the task parks as `gate_command_needed` with the decision "add this gate command", and answering yes adds that argv to the `quick` gates through `QueueStore.set_config` (never removes a gate); approving the proposal never covers a configuration change.
- `build_report` (Task 21) gains two things: open repeated failures, and one `important` item per guard that did not hold (`key: "guard-did-not-hold:<guard_id>"`), which stops nothing.

- [ ] **Step 1: Write failing tests** — `test_runner_scans_at_most_hourly_and_adds_proposed_tasks`; `test_inspection_command_lists_and_forces_a_scan`; `test_merged_inspection_task_adds_a_registry_entry_after_the_merge`; `test_guard_task_that_wrote_the_registry_is_not_trusted` (the runtime entry comes from the validated report, not the worktree file); `test_missing_guard_report_parks_with_a_decision`; `test_unenforced_gate_guard_parks_gate_command_needed_and_yes_adds_the_gate`; `test_approving_the_proposal_does_not_change_gates`; `test_guard_did_not_hold_is_an_important_report_item_and_stops_nothing`; `test_guards_retire_command`; `test_commands_refuse_cleanly_outside_a_git_repo`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 27: Stage 5 documentation and release pins

**Files:** as Task 23 (documentation section "Repeated failures and guards" in `docs/agents/queue.md`; `CHANGELOG.md`; the J36 fixtures for `queue inspection`, `queue inspection snooze`, `queue guards`, `queue guards retire`; the surface count, label, denominator, reviewed-binding hashes and secrets baseline)
**Dependencies:** Task 26. **Tier:** Small.

- [ ] **Steps 1 to 5 as Task 23**, for the new commands and documentation. Also run `uv run pytest tests/agents -q -p no:randomly --no-cov -n 6 | tail -3` once and expect no failures.

## Stage 6: The board

### Task 28: Board server and API

**Files:** Create `src/pitwall/agents/board.py`; Modify `src/pitwall/agents/resources.py` (one accessor); Test `tests/agents/test_board.py`
**Dependencies:** Tasks 17, 18, 22, 26. **Tier:** Critical (security).

**Interfaces:**
- `create_server(routes: Routes, *, port: int = 0, assets: Callable[[str], bytes] | None = None) -> BoardServer` over `http.server.ThreadingHTTPServer`, bound to `127.0.0.1` only, with the endpoints supplied by `board_api.board_routes(env, repo_root)`; `BoardServer.key` (a `secrets.token_urlsafe(32)` made at creation), `.address` (`http://127.0.0.1:<port>/`, no key), `.serve_forever()`, `.shutdown()`. No framework and no import of anything outside the standard library and `pitwall.agents`; `board.py` is imported only when the command runs.
- Static files are served from a whitelist (`index.html`, `board.css`, `board.js`) through `resources.board_asset(name: str) -> bytes`, which raises `ResourceError` for any other name; no filesystem path is built from the request. Static files need no key.
- Every `/api/` request needs the key in the `X-Board-Key` header (constant-time compare) and a `Host` header equal to `127.0.0.1:<port>`; a `POST` also needs `Origin` equal to `http://127.0.0.1:<port>`; a write without the right Origin is refused even with the key. Request bodies are capped at 64 KiB and must be JSON objects.
- Read endpoints, all returning JSON built by the same functions the commands use: `GET /api/queue` (tasks with state, route, round, dependencies), `/api/decisions` (from `decisions.open_decisions`), `/api/checks` (the report, guards with measures, open repeated failures, did-not-hold items), `/api/since` (`since_report(..., mark=False)`). Write endpoints: `POST /api/answer {"taskId", "choice"}` (`decisions.answer`), `/api/approve {"taskId"}`, `/api/cancel {"taskId"}`, `/api/checks/dismiss {"key"}`, `/api/checks/restore {"key"}`, `/api/inspection/snooze {"taskId", "days"}`. Each calls the same function and lock as its command, adds no engine, and returns `{"error": "<message>"}` with a 4xx status on `QueueError`, `ChecksError`, `GuardsError`, `WorkspaceError` or invalid input, never a traceback. No cost endpoint.
- The server logs nothing that contains the key, and its default request logging is off.

- [ ] **Step 1: Write failing tests** — `test_binds_loopback_only`; `test_api_without_key_or_with_wrong_key_is_403`; `test_post_without_origin_is_refused_even_with_the_key`; `test_post_with_a_foreign_origin_is_refused`; `test_wrong_host_header_is_refused`; `test_static_whitelist_only_and_traversal_404s` (plain, `%2e%2e`, absolute, backslash); `test_body_over_64_kib_is_413`; `test_non_object_json_is_400`; `test_answer_through_the_board_equals_the_command` (queue state identical); `test_approve_and_cancel_through_the_board`; `test_read_after_write_reflects_the_change`; `test_errors_are_json_never_a_traceback`; `test_key_is_never_in_stdout_stderr_or_log_output`; `test_board_module_not_imported_by_shim_or_startup_paths` (extend the existing import-weight tests' module list).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits.

### Task 29: Board page

**Files:** Create `src/pitwall/agents/resources/board/index.html`, `src/pitwall/agents/resources/board/board.css`, `src/pitwall/agents/resources/board/board.js`; Modify the package data configuration so the three files ship in the wheel and sdist; Test `tests/agents/test_board_assets.py`
**Dependencies:** Task 28. **Tier:** Mid.

**Interfaces:** one static page with five views: **Board** (cards in columns ready, running, delivered and gated, merged, parked and held; each card shows route, round and dependencies), **Graph** (the dependency graph drawn as inline SVG from `/api/queue`, no library), **Decisions** (the ranked decisions with evidence, recommendation and Answer buttons posting to `/api/answer`), **Checks** (report and suggestions with dismiss, restore and plan buttons; guards with measures; open repeated failures with approve, cancel and snooze buttons; guard-did-not-hold items), **Since you left** (the `since` report as text). No cost views. The page reads its key from `location.hash`, removes it from the address bar with `history.replaceState`, sends it as `X-Board-Key`, polls every 3 seconds, and loads nothing from another origin (no CDN, no font, no analytics). Server data is written with `textContent`, never `innerHTML`.

- [ ] **Step 1: Write failing tests** — `test_assets_ship_in_the_package` (read each file through `importlib.resources`); `test_page_has_the_five_views`; `test_no_external_urls_in_assets` (no `http://` or `https://` other than inside comments naming the spec); `test_no_innerhtml_eval_or_document_write_in_js`; `test_js_sends_the_key_header_and_clears_the_fragment`; `test_no_cost_view`; `test_pyproject_includes_the_board_assets` (the packaging configuration lists the directory).
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS. **Step 5:** controller commits; the controller then opens the page in a real browser against a seeded queue and checks every view and button (executors cannot see the page).

### Task 30: `queue board` command, documentation and release pins

**Files:** Modify `src/pitwall/agents/queue_cli.py`, `docs/agents/queue.md`, `docs/agents/architecture.md` (the stdlib-only wording and the new modules), `CHANGELOG.md`, and the Task 23 pin files; Test `tests/agents/test_queue_board_cli.py`
**Dependencies:** Tasks 28, 29. **Tier:** Small.

**Interfaces:** `queue board [--port N] [--no-browser] [--print-key]` starts the server in the foreground (no daemon), opens the default browser at `http://127.0.0.1:<port>/#key=<key>` through `webbrowser`, prints the address without the key, exits 0 on Ctrl-C. With `--no-browser`, or when no browser can be opened, it says so and prints the key only when `--print-key` is given. Outside a git repository it refuses cleanly (exit 1, one `pitwall agents:` line).

- [ ] **Step 1: Write failing tests** — `test_board_prints_address_without_the_key`; `test_no_browser_says_so_and_print_key_is_opt_in`; `test_board_stops_cleanly_on_interrupt_with_exit_0`; `test_board_refuses_outside_a_git_repo`; `test_board_needs_no_daemon_and_leaves_no_background_process`.
- [ ] **Step 2:** run → FAIL. **Step 3: Implement.** **Step 4:** PASS.
- [ ] **Step 5:** Documentation: `queue.md` section "The board" (what it is, the five views, the key and Origin rule, loopback only, "not for exposure beyond the machine", no cost views); amend `architecture.md` where it says `pitwall.agents` serves no HTTP; changelog entry. Then the Task 23 steps 2 to 4 for `queue board`. **Step 6:** controller commits.

### Task 31: Stages 4 to 6 full gate

**Files:** none (verification only; fixes route back to an executor as new tasks)
**Dependencies:** Tasks 23, 27, 30. **Tier:** Small.

- [ ] **Step 1:** Run every command in `.github/workflows/ci.yml` locally, one suite at a time with `-n` capped at 8: whole-tree ruff and format check, the lint job, `mypy --strict src/`, `mypy tools/agents`, the Python policy guard, detect-secrets, markdown links (internal and external), semgrep, pip-audit, the docker builds, `make test-fast | tail -40`, the integration suite, then the journey runner once from a port-shifted copy outside the repository tree (port 18080 may be taken on the workstation).
- [ ] **Step 2:** Expect every command to exit 0 and the matrix to report `0 unbound, 0 failing`. Fix any failure through a task before continuing; do not note it as a gap.
- [ ] **Step 3:** Rewrite commit identity to the public convention, verify DCO and the tree hash, push to the same branch so the existing pull request carries Stages 4 to 6, and update its description.

## Self-Review (run when writing, recorded)

- Spec coverage: 5.0 base pinning (Task 15); 5.1 (Task 5); 5.2 (Tasks 1 to 4); 5.3 (Tasks 6, 11); 5.4 (Tasks 8, 9); 5.5 (Task 9); 5.6 (Task 7); 5.7 (Tasks 10, 12); 6.1 to 6.4 (Tasks 14 to 16); 7.1 to 7.3 (Tasks 17, 18); 7.4 (Task 19); section 11 boundaries and docs (Tasks 13, 20, tests in 3, 4, 7); 8.1 and 8.2 (Tasks 21 to 23); 9.1 to 9.4 (Tasks 24 to 27, with the `pathCounts` row field added in Task 24 because the spec's "area" needs file counts the Stage 1 rows do not carry); 10.1 to 10.3 (Tasks 28 to 30); the Stage 4 to 6 verification (Task 31).
- Type consistency: `GateConfig`, `EvidenceStore`, `GateRunLog`, `run_gates` and `merge_task` signatures are used with the same names in Tasks 8, 9, 11 and 17; the runner `task` copy keys `adopt` and `fixOutput` are defined in Task 11 and consumed in Task 6's flag.
- Known interaction to watch: Task 9 changes Task 8's behavior (`base_red`); Task 8's tests are updated in Task 9's diff.
- Stages 4 to 6 interfaces: `Incident`, `scan`, `incidents` (Task 24) are consumed by Tasks 25, 26 and 28; `build_report` (Task 21) is extended in Task 26 and read by Task 28; the `guard-report.json` contract is defined in Task 24's brief and validated in Tasks 25 and 26.
