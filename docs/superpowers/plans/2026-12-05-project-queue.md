# Project Queue Implementation Plan (Stages 1 to 3)

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking. In this repository the maintainer's routing rule overrides who implements: every implementation task is dispatched to a non-Claude executor through Pitwall, and the controller (Claude) reviews the diff and commits. Executors never commit.

**Goal:** Give Pitwall's agent routing a delivery half: commit-bound gate evidence, fix rounds, a serial gated merge onto an integration branch, a persistent per-repository queue, parked tasks with ranked decisions, an away summary, and a local push verdict.

**Architecture:** New stdlib-only modules under `src/pitwall/agents/` reuse `RunStore`, `RepositoryLock`, `atomic_write_json`, the mailbox, and `_execute_task`. Stage 1 adds delivery, gates, evidence and merge to workflow tasks. Stage 2 adds a queue that feeds the same scheduler path. Stage 3 adds parking, decisions, `since` and `push-check`. No daemon, no database, no new dependency.

**Tech Stack:** Python 3.14.7, stdlib only (argparse, subprocess, fcntl, json, hashlib), pytest with the existing `tests/agents/` fixtures, git CLI.

**Spec:** `docs/superpowers/specs/2026-12-05-project-queue-design.md` (sections 5 to 7 and 11 to 13; sections 8 to 10 are Stages 4 to 6, added to this plan later as continuation tasks).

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

Create in `src/pitwall/agents/`: `gate_config.py`, `failure_signature.py`, `evidence.py`, `gates.py`, `delivery.py`, `git_guard.py`, `merge.py`, `landing.py`, `queue_store.py`, `queue_runner.py`, `queue_cli.py`, `decisions.py`, `since.py`, `push_check.py`. Modify: `workspace.py`, `dispatch.py`, `workflow.py`, `scheduler.py`, `cli.py`, `mcp_tools.py`. Tests in `tests/agents/` named `test_<module>.py`. Docs: create `docs/agents/queue.md`; modify `docs/agents/workflows.md`, `worktree-dispatch.md`, `architecture.md`, `CHANGELOG.md`.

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

## Continuation (added when each stage is approved for planning)

Stages 4 to 6 (spec sections 8 to 10: checks advice, repeated failures and guard registry, the board) extend this plan as further tasks; they depend on Tasks 3, 4, 14 and 17 and add no tasks here until planned in detail.

## Self-Review (run when writing, recorded)

- Spec coverage: 5.0 base pinning (Task 15); 5.1 (Task 5); 5.2 (Tasks 1 to 4); 5.3 (Tasks 6, 11); 5.4 (Tasks 8, 9); 5.5 (Task 9); 5.6 (Task 7); 5.7 (Tasks 10, 12); 6.1 to 6.4 (Tasks 14 to 16); 7.1 to 7.3 (Tasks 17, 18); 7.4 (Task 19); section 11 boundaries and docs (Tasks 13, 20, tests in 3, 4, 7).
- Type consistency: `GateConfig`, `EvidenceStore`, `GateRunLog`, `run_gates` and `merge_task` signatures are used with the same names in Tasks 8, 9, 11 and 17; the runner `task` copy keys `adopt` and `fixOutput` are defined in Task 11 and consumed in Task 6's flag.
- Known interaction to watch: Task 9 changes Task 8's behavior (`base_red`); Task 8's tests are updated in Task 9's diff.
