# 23 — Pitwall Agent Routing

Pitwall Agent Routing is `pitwall agents`, the `pitwall.agents` package: a local agentic-work router
that lives in the one `pitwall` distribution but stays outside the broker runtime. It delegates prompts
to installed agent harnesses, records private local results, supports dependency workflows and isolated
worktrees, and can consume a Pitwall-served model as an OpenAI-compatible profile. It is not a broker
service, remote coordinator, or background control plane. Terms: a **harness** is an agent CLI, an
**agent profile** is a `name@harness` binding, a **dispatch** is one harness run, and a **workflow** is
a dependency-ordered set of dispatches.

## Project and artifact boundary

Agent Routing shares the root `pyproject.toml`, `uv.lock`, version, and Apache-2.0 licence (the MIT
terms it was released under are reproduced in `NOTICE`). `pitwall.agents` never imports broker
services, repositories, or `pitwall.db`; it may import Pydantic models from `pitwall.api`. The entry
points `pitwall agents _shim`, `pitwall agents _steer-gate`, and the hook entry points import none of
`fastapi`, `uvicorn`, `asyncpg`, `redis`, `arq`, `textual`, `runpod`, `mcp`, or `prometheus_client`
(`tests/agents/test_dispatch_import_weight.py`).

The package ships canonical JSON config and schemas as package data. The resource API accepts only
named `config/*.json` and `schemas/*.json` resources and loads them with `importlib.resources`
(`pitwall.agents.resources`). `pitwall agents install` writes the harness shims (two-line wrappers
around `pitwall agents _shim`) and `route-shim.sh` under `~/.claude/scripts/`, copies the Claude Code,
Codex, and GitHub Copilot CLI plugins with one `pitwall-local` marketplace per host, and registers the
channel MCP server, recording each in an install manifest (`pitwall.agents.installation`).

## Execution modes

Recursive workflow and receiver execution share one descriptor: the running absolute interpreter with
`-m pitwall.agents` (`pitwall.agents.execution:child_execution`). Version output is the installed
distribution's metadata (`pitwall.agents.execution:distribution_version`). No checkout search or
ambient `PYTHONPATH` fallback is used.

Normal registry loading validates packaged semantics without opening extra files. Source CI and the
doctor add physical checks for shims, plugin packages, prompts, capability cards, generated assets, and
reference anchors; the doctor's installation-only mode skips harness probing
(`pitwall agents doctor --installation-only`).

The build hook stamps the checkout commit into the source distribution and wheel
(`build_hook:RevisionHook`). Installation-only doctor reports that revision when available,
the registry and parser digests, schema ranges, PATH and shim targets, and host plugin
copies. It checks the selected parser's supported sections without importing that package.
A configured groups table with a known older parser fails preflight even for a plain route
(`pitwall.agents.doctor:_check_build`). See [build diagnostics](../agents/doctor.md#which-build-will-run-a-route).

The offline upgrade starts with a staged wheel and an existing installation.
It verifies installed hashes (`pitwall.agents.installation_upgrade:_verify_wheel`),
checks the profile reader and host caches, and pins the proposed file changes.
Shared host files receive only a verified channel command substitution
(`pitwall.agents.installation_upgrade:_retarget`). Legacy plugin caches and
compatible Codex timeout overrides stay outside the upgrade's write set.
A private snapshot supports recovery. The executable symlink changes last.
The workflow check prevents switching readers with pending work. See the
[upgrade procedure](../agents/install.md#upgrade-an-existing-router-offline).

## Live process output

The process pump forwards available stdout and stderr bytes to both private run logs and
the caller before child exit, including short writes without a newline. It uses buffered
`read1(65536)` rather than waiting for a full chunk; 64 KiB is a chunk maximum, not a
retention limit (`pitwall.agents.process`). Provider-side
buffering still requires the provider to flush. The real-child regression gates each stream
on observed log and terminal delivery before allowing the child to finish, then verifies
complete large-output retention (`tests/agents/test_process.py::test_small_output_reaches_logs_and_terminal_before_child_can_continue`).

## Local trust and state

Every dispatched provider process runs with the operator's local authority subject to its own
harness policy. The unrestricted profile is the unattended default; isolated Git worktrees reduce
accidental edits to the caller's checkout but are not security containers. Workflow prompts,
verification commands, lifecycle hooks, provider output, and generated patches remain untrusted.

`pitwall agents setup inventory` runs the explicit harness-capability inventory. The inventory
examines only known config surfaces for detected harnesses and stores capability names and source
paths in private JSON and Markdown under the agents config root (`~/.config/pitwall/agents/`); it does not retain config values,
environment values, credentials, or skill/agent file contents
(`pitwall.agents.capability_inventory`). Host skills load the
Markdown snapshot before profile selection so an orchestrator can mention relevant MCP servers,
plugins, skills, agents, commands, extensions, or tools when briefing a subagent. Inventory entries
describe availability, not authorization or authenticated readiness.

The doctor keeps that distinction for account readiness. Its `details.readiness` values are
`absent`, `configured`, `signed-in`, `verified-request`, and `unknown`
(`pitwall.agents.doctor`). A documented local
configuration probe or a known non-empty credential environment variable can establish
`configured`; a successful documented status command under `--live-auth` establishes
`signed-in`; only an explicitly requested bounded Antigravity pong request establishes
`verified-request`. Opaque auth-store presence is retained only as a boolean metadata marker and
remains `unknown`, because file presence does not establish a usable credential. Default doctor
execution never submits a provider prompt. Antigravity has no local status command, so its
`--live-auth` path is an explicitly disclosed inference request; the provider CLI may perform
its own refresh as part of that request. Doctor does not initiate login or credential changes and
does not retain probe output. Failed or unavailable checks remain `unknown` and do not trigger
automatic login guidance (`docs/agents/doctor.md`).

Run and workflow roots use private directory/file modes. Prompt content is not retained unless
requested, but stdout/stderr and dependency context can still contain sensitive data. Cleanup is
operator-driven. Profile configuration stores environment-variable names, never endpoint key values.
Harness setup (`pitwall agents setup harnesses`) is a separately confirmed installer surface and never
performs login. State lives under `~/.local/state/pitwall/agents/` and config under
`~/.config/pitwall/agents/` (`pitwall.agents.paths`).

## Pitwall consumer contract

Agent Routing consumes the broker through public HTTP contracts; it is not imported by the server.
Capability and proxy access use `PITWALL_AGENTS_API_TOKEN` (`pitwall.agents.broker`); the broker's own
`PITWALL_API_TOKEN` is not read as a fallback. Subscription creation uses a separate
`PITWALL_AGENTS_SUBSCRIPTION_TOKEN`. Receiver verification prefers `PITWALL_AGENTS_WEBHOOK_SECRET`,
with `PITWALL_WEBHOOK_SECRET` only a legacy fallback, and explicit `PITWALL_WEBHOOK_SECRET_ENV`
indirection is fail-closed (`pitwall.agents.broker`).

The optional event receiver is loopback-only. Service generation writes under the user's HOME,
uses the shared execution descriptor, and does not enable the unit unless `--enable` accompanies
`--install` (`pitwall.agents.cli`). Ready, renewed,
stopped, and expiring lease events update route-side synchronization state; Pitwall remains the
authority for spend, budgets, lease lifetime, and its kill switch.

Profiles may also target the free-tier gateway. `gateway` is a valid seat in the profile schema
alongside the original six (`pitwall.personal.routes`), and the
personal serving path attaches gateway-pinned routes with `--seat gateway` while the default
remains `local` (`pitwall.personal.routes`). A
gateway seat routes `gw/…` model ids through the loopback gateway, whose `model_id_map` pins the
serving provider. The seat is a routing label only: it grants no additional broker authority, and
gateway consumption uses the same API-token contract as every other consumer route.

## Project queue and delivery

The [project queue](../agents/queue.md) shares a private store across a repository's linked
worktrees. The foreground runner re-reads the task graph and dispatches ready tasks through
the workflow scheduler. A parked task blocks its dependents until the operator resolves it
(`src/pitwall/agents/queue_store.py`, `src/pitwall/agents/queue_runner.py`).
Shared gate commands require explicit trust when syncing repository settings
(`src/pitwall/agents/queue_shared_config.py`). The optional loopback board presents the
same queue and decisions to a browser (`src/pitwall/agents/board.py`).

[Verified delivery](../agents/delivery.md) records gate evidence against the commit under
test and serializes task merges onto a dedicated integration branch
(`src/pitwall/agents/gates.py`, `src/pitwall/agents/merge.py`).
Gate reuse requires matching task, dispatch, commit, policy and command evidence
(`pitwall.agents.evidence:approves`). Gates require clean worktrees at both
boundaries (`pitwall.agents.gates:run_gates`). Resume compares the retained
delivery inputs with the executor's artifacts and the verified commit
(`pitwall.agents.scheduler:_delivery_input`). Same-user execution cannot isolate
hostile code. Only `runs land` fast-forwards the checked-out base. It checks local upstream status and
base health and gates a merge if the base advanced. It rejects tracked edits to the
integration checkout and preserves recovery metadata when Git refuses cleanup
(`src/pitwall/agents/landing.py`).
Landing never pushes.

## Subscription usage

`pitwall usage` reports one row per subscription plan and account
(`pitwall.agents.usage`). A row holds percent
used per window, the reset instant, and one of six statuses; `error`, `stale`, and `unknown` mean
no information (`pitwall.agents.usage.rows`).

Readers are read-only. Each makes one GET with the credential already on the machine, never
refreshes a token, and reports a failure as a status code plus fixed wording
(`pitwall.agents.usage.rows`). An account is a plan
plus a login directory; a profile whose `env` sets `CLAUDE_CONFIG_DIR` or `CODEX_HOME` declares a
second one (`pitwall.agents.usage.accounts`).
The last good row, the last failure, and the last attempt are kept per account under the state
directory, and the attempt is recorded before the request so a failing source is throttled too
(`pitwall.agents.usage.cache`).

The Claude Code host boundary reads the `[agents.profiles]` tables of `pitwall.toml` and lets a saved
Claude profile through when it sets `CLAUDE_CONFIG_DIR` (`plugins/claude/hooks/dag-tripwire.py`).

`pitwall usage serve [--host H] [--port N] [--interval SECONDS]` (defaults `127.0.0.1`, `8848`, `45`; see [CLI](18-cli.md)) samples on a schedule and serves the rows. It refuses an
address other than loopback without a bearer token, and an interval under 30 seconds
(`pitwall.agents.usage.serve` and
`pitwall.agents.usage.serve`). Every response carries
`Content-Length`, because the desk meter cannot read a chunked body
(`pitwall.agents.usage.serve`). `GET /usage` keeps the
payload the desk meter firmware reads: at most 7 rows, 3-character account tags, and five
statuses (`pitwall.agents.usage.serve`).

A resting account appears in this table too. It shows `limit` with
`resting until <time> UTC (<kind>)` in place of its window reading, and a dispatch to that
account refuses to start until the rest ends, as described under failure classes below.

`pitwall usage --json` also reports `pace` for each window, a renewal hint in `detail` when a
7d or 30d window renews within a day with room to spare, and `rank` and `band` for each plan.
The routing skill tells the caller to take the lowest rank.

The OpenCode Go row now reads the Zen usage endpoint, and a new DeepSeek row shows the account
balance with no windows.

## Response acceptance

A direct read defaults to an answer. Empty answers, invalid structured responses
and terminal provider errors fail with wrapper exit 77 after a zero child exit.
The original exit and the observed identity remain in the versioned outcome.
The v1 model fields describe selection. Only provider evidence can establish
a match. Use `--routing-strict-identity` to require one. For a quiet write,
`--routing-expect=change` records execution pending artifact verification.
Explicit `--routing-expect=transport` does not provide dependency evidence.
Raw diagnostics remain available for inspection. See the [run record guide](../agents/run-records.md).

## Failure classes and rests

The failure classifier reads terminal provider error events and transport statuses before
considering a complete diagnostic from a text stream. When the raw event stream is available,
the classifier skips rendered stdout. A pattern in an answer, prompt, stack trace or quoted
fixture can supply a diagnostic hint only. It cannot authorize another attempt or rest the
account (`pitwall.agents.failure:classify_run`). The v1 failure record uses short evidence
codes to identify the stream, signal and class without copying the message.

Confirmed `quota`, `rate`, `credit` and `restricted` failures rest the affected subject.
Only the first three can qualify for failover, subject to replay safety checks. The subject
is an endpoint, a login directory or a plan. The rest records its expiry source as a
provider reset, a default or a ladder step (`pitwall.agents.rests:subject_for`,
`pitwall.agents.rests:_until`). Active rests at `<state root>/rests/<subject>.json`
refuse dispatch with exit `69`. A subject lock and the latest attempt start time protect
updates from late completions. A success clears a ladder only if the rest had already
ended when that attempt started (`pitwall.agents.rests:record_success`,
`pitwall.agents.rests:record_failure`). See [run records](../agents/run-records.md)
and [subscription usage](../agents/usage.md).

The route shim and queue both apply each member's environment before checking its account
rest. This keeps the login directory and state root consistent with dispatch
(`src/pitwall/agents/profiles_resolve.py:group_member_context`,
`src/pitwall/agents/queue_runner.py:_first_free_member`).

| Class | Ladder of rest lengths when no reset is reported |
| --- | --- |
| `quota` | 15 minutes |
| `rate` | 1, 2, 5, 15, 30 minutes |
| `credit` | 30 minutes, 2 hours, 8 hours, 24 hours, 3 days, 7 days |
| `restricted` | 2 hours |

## Model facts

Codex accepts `gpt-6.3-astra` with low, medium, high, xhigh, max, ultra or persistent
(`src/pitwall/agents/resources/config/harness-registry.json`). The Codex 0.177.3
snapshot records a medium default and a 272,000-token client window. The Responses API
uses a separate persistent reasoning mode. The Qwen route family forwards the served ID
for Qwen4-35B-A3B. Its picker entry records the native context and template controls
(`src/pitwall/agents/resources/config/model-catalog.json`). A deployment can impose
a smaller context limit.

For unpinned Gemini calls the adapter and explicit doctor probe select Hydrogen
(`src/pitwall/agents/harnesses/agy.py`, `src/pitwall/agents/doctor.py`).
Antigravity defaults to medium. Profiles and workflows allow `xhigh` on Neon and
Hydrogen, with Carbon capped at high. Literal caller flags stay under CLI control
(`src/pitwall/agents/resources/config/harness-registry.json`,
`src/pitwall/agents/discovery.py`). Keep Argon selectors for saved profiles.
Google's December 15 API redirect is independent of Antigravity entitlement.

The registry records Fable 5.2 under the existing Claude alias, Kimi Code's K3.1
plan IDs and Muse Ember as explicit models. Restricted Mythos has no ordinary route
(`src/pitwall/agents/resources/config/harness-registry.json`).
The Mistral and NVIDIA Nemotron picker entries require a configured endpoint
(`src/pitwall/agents/resources/config/model-catalog.json`).

A documentation index with zero raw matches is reported as an unreadable watch.
Hugging Face discovery compares organization-qualified repositories so an earlier
API listing cannot hide a subsequent weight release. The same check applies to
baseline acknowledgements (`tools/agents/model_sources.py`).

Family sheets separate endpoint routes from open checkpoints. A checkpoint can have
a different window from the hosted model, or no registered route at all
(`tools/agents/sync_model_facts.py`).

The Codex facts register GPT-6.2 Astra/Sol and GPT-6.1 Terra. Model-level API efforts and
route-level Codex efforts are separate: 6.2 routes accept `low` through `max` plus the
client's `ultra` delegation setting, and reject `none`/`minimal`. Terra's API supports `none`,
while its Codex route follows the catalog's `low` through `ultra` choices.
The Codex adapter declares the same harness effort list for workflow support
(`src/pitwall/agents/harnesses/codex.py:CodexAdapter.effort_values`).
Sanitized Codex 0.169.0 catalog evidence is stored in
`docs/agents/model-facts/families/codex/runtime-models.json`; its client windows and defaults
are distinguished from API limits. Earlier model entries remain for saved profiles; the
Codex default still comes from the operator's configuration. GPT-6 Cyber is recorded without
a registered route because its model page requires Daybreak Red approval
(`docs/agents/model-facts/families/codex/facts.json`, model `gpt-6-cyber`;
`src/pitwall/agents/resources/config/harness-registry.json`, `harnesses.codex`).

`docs/agents/model-facts/` records what vendors, harnesses, hosts, and released model
files state about each model family, with a source for every claim. Each unit lists its sources
with an observed and a reviewed hash; a source is pending when they differ, and a page type that
is not published is recorded with what was searched
(`tools/agents/validate_model_facts.py`).

`tools/agents/model_sources.py` fetches sources with no credential and hashes normalised text, so page
chrome does not read as a change (`tools/agents/model_sources.py`). `check`
reports pending, unreachable, new, retiring, and stale items and changes no file unless given
`--write` (`tools/agents/model_sources.py`). Only `review` records that a source
was read (`tools/agents/model_sources.py`). Five facts are extracted from
Hugging Face files without judgement (`tools/agents/model_sources.py`).

`tools/agents/sync_model_facts.py` places text and never writes it. It fills the blocks between
`MODEL-FACTS` markers and refuses a missing, doubled, or crossed marker
(`tools/agents/sync_model_facts.py`). In the registry it changes only a model's
`displayName`, `effortValues`, and `provenance` and a family's context, sampling, licence, model
card, and provenance; it removes nothing and never changes a default
(`tools/agents/sync_model_facts.py`). The validator stops a default that names a
model retiring within 30 days (`tools/agents/validate_model_facts.py`) and
rejects guidance that repeats twelve words of its cached source
(`tools/agents/validate_model_facts.py`).

## Pi endpoint configuration ownership

Pi route sync updates a selected model by exact ID, preserving other models, provider extras,
and model metadata such as reasoning, image input, sampling and compatibility settings.
The managed fields are provider `baseUrl`, `api`, an explicitly supplied `apiKeyEnv` reference,
and the selected model's context/output limits. Missing route limits retain the documented
32,768/4,096 defaults; they are configuration defaults, not measured server capabilities
(`pitwall.agents.harnesses.pi`).

Conflicting endpoints or effective provider/model API types fail planning rather than silently
retargeting an existing profile. Duplicate selected model IDs also require repair. Sync status
compares managed token limits as well as endpoint/API/auth references
(`pitwall.agents.harnesses.pi`).

Omitting `apiKeyEnv` preserves an existing Pi-owned authentication source and does not manufacture
a credential. Intentionally keyless endpoints need an explicit Pi-supported dummy/auth source
chosen by the operator. Structural sync status is neither credential verification nor a live
model test. Use `PI_CODING_AGENT_DIR` for an isolated profile; existing plan/diff/backup handling
and all-endpoint destination sync remain unchanged.

The legacy Pi shim still runs a one-shot print-mode process without a persisted Pi conversation.
An interactive Pi session has separate ownership and must not reinterpret replay receipts as
native session resume.

## CI and release

Agent Routing runs in the same CI and release as the rest of Pitwall: `tests/agents/`, the
`tools/agents/` validators, and the plugin checks are jobs in `ci.yml`, and the release is the one
`v*` tag (see the root `RELEASING.md`). Repository-wide Markdown, text, secret, DCO, and workflow
policies cover `src/pitwall/agents/`, `plugins/`, and `docs/agents/`. The earlier `agent-routing/v*`
tags are historical snapshots of the standalone component.

## Detailed documentation

- [Agent Routing landing page](../agent-routing/README.md)
- [Migrating from standalone Agent Routing](../operator/agents-migration.md)
- [Agent Routing README](../agents/routing-readme.md)
- [Agent Routing security model](../agents/SECURITY.md)
- [Agent profiles](../agents/routes.md)
- [Subscription usage](../agents/usage.md)
- [Workflows](../agents/workflows.md)
- [Pitwall handoff](../agents/pitwall.md)

Hermes one-shot dispatch sets `TERMINAL_CWD` to the prepared dispatch workspace, including an isolated worktree. This overrides an inherited terminal directory for the child process only; it does not change the user's Hermes configuration. Without this setting, Hermes one-shot tools can resolve relative files against the home directory instead of the task workspace.

The Grok doctor help contract invokes `grok --no-auto-update --help` to verify the supported hidden flag through parser acceptance; output must still include `--output-format`. Help/version checks remain local and do not establish authenticated inference (`src/pitwall/agents/doctor.py` in the Agent Routing component).

## ZCode account route

`pitwall.agents.harnesses.zcode:ZCodeAdapter` dispatches a headless ZCode prompt
using its saved model/account. The registry labels this `zcode-default`; no model,
effort or endpoint override is exposed. The adapter supplies explicit yolo/build
modes and the dispatch workspace, and redacts prompt text from receipt arguments.
ZCode authentication remains owned by ZCode. Missing binaries use the manual
installer disposition (`pitwall.agents.setup:install_selected`); installed binaries
remain available without an installer download. See [ZCode](../agents/zcode.md).

The Claude tripwires recognize both `zcode-shim` and `pitwall:zcode-shim`
(`plugins/claude/hooks/dag_tripwire_shims.py:SHIM_TYPES`,
`plugins/claude/hooks/ledger-tripwire.py:SHIM_TYPES`). Distillation keeps saved-model
observations in the harness card rather than assigning them to a GLM model family.
The release acceptance denominator adds the provider, shim and adapter surfaces,
bound to the hermetic registry and journey tests (`release_acceptance/surface-test-map.json`).

## MiniMax Code route

`pitwall.agents.harnesses.mcode:MCodeAdapter` dispatches to MiniMax Code with one explicitly
registered `minimax/...` model, stdin prompt delivery, the prepared workspace, and `smart` or
`full` permission mode. JSON output records the answer and token usage. Production M3.1 Flash is
the fallback (`src/pitwall/agents/harnesses/mcode.py`). M4, M3.1 Flash and its
legacy preview support effort selection. A smart-mode
`HOST_CAPABILITY_UNAVAILABLE` refusal is reported as exit `77`. User-scope channel registration is
stored in `~/.minimax/mcp.json` under `mcpServers`. See [MiniMax Code](../agents/mcode.md).

### Project-control recovery

The opt-in `project_control` MCP operation (`PITWALL_AGENTS_PROJECT_CONTROL=1`) is implemented in
`src/pitwall/agents/project_control.py` and documented in `docs/agents/architecture.md`. It uses a
per-controller kernel lock and persistent ownership epochs to fence dispatch and mailbox-answer
admission. Caller keys correlate lost replies with deterministic native dispatch IDs. An incomplete
reservation is unknown, not an invitation to relaunch. This is a single-host trusted-orchestrator
interface and does not claim distributed locking or infer task completion from process exit.

Hermetic coverage in `tests/agents/test_project_control.py` includes duplicate/conflicting keys,
lost response lookup, interrupted reservation, ownership replacement during launch, stale owners
using new keys, binding/cwd mismatch, answer replay, and default/opt-in/specialist MCP visibility.

The host-authenticated path in `src/pitwall/agents/project_dispatch.py` shares that lock.
`tests/agents/test_project_issuer.py` and `tests/agents/test_project_dispatch.py` exercise the
inherited identity socket, revocation, scope binding and durable receipts with inert hosts.
`tests/agents/test_project_retirement.py` covers fencing and checkpoint replay.
`tests/agents/test_project_stop.py` distinguishes mailbox delivery from Linux descendant cleanup,
and `tests/agents/test_answer_provenance.py` checks answer authorship across retries.
