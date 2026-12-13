# Frozen routing scope and acceptance matrix

[Execution contract](README.md) · [Live ledger](progress.md) · [Decisions](decisions.md)

The 24 packages below preserve the approved technical plan. The release headings supersede the earlier A–F milestone grouping. Dependencies express technical readiness. Release boundaries also apply. Each acceptance paragraph is binding in its assigned cycle. A proposed improvement belongs in the [deferred log](deferred.md) unless it meets the admission rule.

## Outcome contract to settle before changing writers

| Evidence | Proposed representation | Acceptance rule |
|---|---|---|
| Process | exit, signal, start/end, timed out, cancelled, supervisor cleanup evidence | Exit zero alone establishes a normal process exit. |
| Response | valid, empty, incomplete, provider error, unparseable, or no response expected | For an answer task require a valid terminal answer and a nonempty selected artifact. Preserve diagnostics separately. |
| Deliverable | answer, file or patch, verified no-change, or explicit transport-only operation | Declare expected type before launch. A transport-only operation cannot satisfy an answer dependency. |
| Identity | requested selector, resolved target, provider-reported ID, evidence source, match, mismatch or unknown | Compare against explicit alias mappings. Require a match only where policy demands it. Never substitute a request for a provider observation. |
| Control | completed, paused, stopped, cancelled, timed out, or uncertain | Acknowledgment, cooperative stop and proven process termination are separate facts. A stopped task cannot unlock ordinary dependents. |
| Verification | absent, passed, failed, invalidated or unavailable, with artifact or commit digest and verifier identity | Only trusted successful checks on this exact deliverable confer verified status. A passing no-op cannot replace an expected artifact. |
| Persistence | result saved, ledger appended, deferred or failed, and evidence references | A receipt is an emission. Never claim persistence from its presence. Missing authoritative evidence prevents automatic acceptance or replay. |

Use one deterministic decision function in the current result/dispatch layer. Precedence is unresolved ownership or control state, process failure, provider error, artifact and identity policy, required verification, then success. Preserve all underlying facts even when one determines the verdict. Verification follows execution, so keep the attempt record immutable and attach later task acceptance to its dispatch ID and digest. Existing v1 success means historical transport success unless independent evidence is available. Avoid inventing historical answers or rewriting receipts.

## Release 1 · Reliability

### R01

**Capture the failures and establish a baseline** · P0 · QA · Depends on none

Port the audit probes into temporary-home fixtures using ShimSandbox and inert provider binaries. Capture current behavior separately from desired assertions. Include all 15 harnesses, direct calls, profiles, group and queue entry points, workflow resume, managed channel, and native issuer where supported. Record sample sizes and versions. Add each permanent regression with its fix so main stays green.

**Acceptance.** Reproduce the original blank, malformed, mismatch, ledger, stop, quoted-error, changed-read and old-parser cases. Confirm nonzero, real limit, verified success and shared-write controls. Prove no live CLI or credential is used.

**Excluded.** No production fixes, live harness calls or new benchmark framework.

### R02

**Make the running build identifiable** · P0 · Release · Depends on R01

Extend doctor and build metadata with executable target, package version, immutable build revision or wheel digest, schema range, registry digest, active shim target and installed host plugin revisions. Check PATH precedence, duplicate plugins, stale cached skills and capability differences without reading credential values. Show unknown when provenance is absent. Use distinct release identifiers for materially different builds.

**Acceptance.** The two same-version audit builds are distinguishable. A group configuration paired with an old parser is flagged before dispatch, with a plain-profile recovery path. Doctor works offline and does not mutate configuration.

**Excluded.** No installation changes or provider upgrades.

### R03

**Stop false provider cooldowns** · P0 · Adapters · Depends on R01

Preserve the source of each failure signal in failure classification. Prefer documented provider error events and transport status. For text-only adapters allow narrowly tested terminal diagnostics. Generic regex hits on answer text, quoted fixtures, stack traces and prompts are hints only. Separate retryability, cooldown eligibility and account scope. Record redacted reason codes and expiry provenance. Do not globally clear existing rests.

**Acceptance.** The quoted README phrase and bare numeric codes create no rest, no replacement and no suppression on the next call. A confirmed rate limit rests only the affected subject. Test concurrent successes, stale failures, malformed reset dates, shared logins and distinct account homes with a controlled clock.

**Excluded.** No ranking algorithm, broad log rewrite or blanket cooldown reset.

### R04

**Make replay safe across every retry path** · P0 · Runtime · Depends on R01

Replace the read-mode shortcut with a shared replay decision for direct groups, queued groups, workflow retries and resume. Ship a conservative first cut that declines shared-workspace replay when safety cannot be established. Distinguish prelaunch skip, known clean failure and uncertain launch. For eligible tasks require a replayable prompt, authorized destination, remaining attempt budget and no unresolved external effect. Prefer a fresh isolated checkout from the pinned base for replayable reads. A worktree alone cannot constrain access outside it. Capture before/after staged, unstaged, untracked, commit, submodule and existing dirty state. Include content changes to already dirty paths. Treat missing evidence, concurrent mutation, ignored outputs that matter and uninspectable scope as unsafe. Preserve the failed attempt, never reset someone else's edits. Side-effecting operations require an application idempotency guarantee or explicit reconciliation.

**Acceptance.** In every entry path the marker-file case launches once and preserves the edit. A verified clean isolated attempt can hand over. Inject failures before launch, after launch, after a write and before receipt persistence. No duplicate external effect, silent lost work or automatic handoff to an unapproved destination.

**Excluded.** No general sandbox project, automatic cleanup of failed work or spend optimizer.

### R05

**Introduce compatible result readers and one acceptance predicate** · P0 · Runtime · Depends on R01

Inventory strict JSON consumers, CLI and MCP serializers, run inspection, board, queue, hooks, resume and generated schemas. Current validate_result rejects extra keys and all schema versions except 1. Add v1 and v2 readers first. Keep v1 documents unchanged. Explicitly negotiate writer capability or retain a compatible v1 view with separate versioned evidence until readers are ready. Pin policy version and task expectations in the workflow digest. Preserve existing wrapper signatures, final sentinel and usage exit codes.

**Acceptance.** Golden v1 records still load. V2 round trips through every consumer. Unknown future versions refuse safely with guidance. Interrupted old workflows neither rerun accepted work nor silently promote unverified work. Missing proof triggers reconciliation without replay.

**Excluded.** No writer activation before compatibility tests and no historical rewrites.

### R06

**Validate provider outputs and identify what ran** · P0 · Adapters · Depends on R03, R05

Extend adapter parsing to surface terminal error, answer presence, completeness, tool-only turns, model identity, usage and raw diagnostic references. Keep raw fallback for inspection only. Handle provider-specific JSON, streaming events, usage files and plain text. Cover warnings followed by a valid answer and a valid partial answer followed by a terminal error. Capture alias, snapshot and provider differences separately. Never infer a model match from argv.

**Acceptance.** All 15 adapters have explicit capability and fixture rows. Zero false accepts in the blank-answer, malformed structured response and supported terminal-error corpus. Valid text still works. Legitimate quiet file changes can proceed to proof. A mismatch is visible and blocks strict identity tasks. Missing provider identity remains unknown.

**Excluded.** No new harnesses, paid provider certification or model catalog expansion.

### R07

**Enforce task expectations and dependency evidence** · P0 · Scheduler · Depends on R05, R06

Resolve an expected deliverable from explicit configuration and existing task mode. Default answer handoffs to usable, nonblank output. Require evidence for a silent write or intentional no-op. Validate paths, type, size, digest and declared completeness. Treat intentionally bounded context excerpts separately from incomplete provider answers. Recheck producer artifact identity immediately before use. Reject stale, missing and cross-attempt artifacts. Explicit strict tasks require a trusted acceptance check. Keep legacy transport behavior available only where it cannot satisfy strict dependencies.

**Acceptance.** An empty producer with no verifier or a passing no-op does not launch an answer consumer. A real answer does. A failing verifier blocks. A silent valid patch passes only its declared write checks. Test fail-fast, continue, retries, queue state translation, cancellation and resume after artifact replacement.

**Excluded.** No workflow language redesign or implicit model-based judging.

### R08

**Separate stop, pause, cleanup and completion** · P0 · Channel · Depends on R05

Persist stop request, delivery, acknowledgment, exit and cleanup confirmation independently. Define ordering for a late stop after accepted completion. Preserve pause and answer nonce behavior. Keep unconfirmed runs and linked worktrees protected from cleanup. Do not infer compliance from receipt of an instruction. Distinguish a successful stop command from a completed assignment.

**Acceptance.** A fixture saying “stopping” and exiting zero ends as stopped and does not release ordinary dependencies. Exercise escalation, late answers, duplicate stop keys, process identity changes, detached children, parent loss and restart. Preserve evidence whenever cleanup remains unknown.

**Excluded.** No new channel transports or automatic restart of uncertain work.

### R09

**Make receipts and ledger persistence honest** · P0 · Runtime · Depends on R05

Treat the private run result as the source of attempt evidence. Expose ledger append success, deferred write or failure. A durable result with a missing reporting row can complete with a visible warning. Missing required result evidence must block unattended progression. Use existing storage and an idempotent repair operation keyed by dispatch, attempt and event. Preserve the child exit separately. Protect partial writes and concurrent repair without adding a service.

**Acceptance.** Exercise full disk, permission denial, interrupted append, malformed tail, concurrent retries and crash between result and ledger writes. Emit a warning without leaking prompt data. Reconciliation twice yields one logical event and zero new model calls. No successful receipt asserts a nonexistent durable record.

**Excluded.** No database, telemetry server or automatic replay of a model call.

### R10

**Give groups a single authoritative final answer** · P0 · Runtime · Depends on R03, R04, R06, R09

Add a versioned structured group result with ordered skips, attempts, terminal reason, selected dispatch ID and artifact reference. Keep legacy multi-sentinel stdout for compatible callers. Update managed consumers to read only the selected artifact. Retain failed diagnostics separately, with bounded redacted previews. Account for all attempts, including exhausted groups and unavailable routes.

**Acceptance.** A rate failure followed by success gives one usable final answer, two auditable attempts and one selected ID. A child printing sentinel-like text cannot mask failure. Test all-skipped, final failure, missing results, cancellation and non-replayable stdin.

**Excluded.** No change to the configured member order or legacy wrapper protocol.

### R11

**Carry the decision through every public surface** · P0 · Integration · Depends on R07, R08, R09, R10

Update scheduler, queue runner, direct shims, CLI inspection, MCP replies, channel waits, hooks and board to use the same verdict. Show clearly when output is usable, verified, only recorded, stopped or awaiting review. Preserve native-host boundaries. Give each host an accurate list of enforced controls and advisory instructions. Keep supported channel registration, successful handshake and demonstrated live exchange separate.

**Acceptance.** Replay the same scenario matrix through direct, managed, workflow and queue paths. Equivalent input produces equivalent decisions. Unsupported channels explain their limitations. A missing sentinel, late stop, failed verifier or uncertain launch cannot become accepted through a different entry point.

**Excluded.** No board redesign, new host clients or assumption of live capability.

### R12

**Protect gate evidence and resumability** · P0 · Delivery · Depends on R07, R08, R09

Bind proof to task, dispatch, artifact or commit, gate configuration and policy version. Reuse existing commit-bound evidence guards. Invalidate proof on relevant changes. Test gates that leave tracked edits or unexpected generated files. Preserve operator-approved commands and separate executor assertions from independent verdicts. Model interruption around every state write, gate, merge and landing.

**Acceptance.** A moved tip, changed gate, dirty verification output or stale result cannot reuse success. Repeated recovery converges without duplicate delivery. Prior user edits, untracked files and foreign worktrees survive. Document that same-user execution is not a hostile-code sandbox.

**Excluded.** No new merge strategy or unrelated Git maintenance.

### R13

**Preflight and upgrade the installation as one unit** · P0 · Release · Depends on R02, R05

Extend existing installation and doctor flows with an offline compatibility preview. Inventory active executable, shims, three plugin hosts, cached skill copies, schemas, config and pending workflows. Stage a pinned candidate, check hashes and compatibility, snapshot only affected configuration with private permissions and switch atomically where supported. Detect managed versus user-edited files. Keep credentials out of diagnostics. Do not silently upgrade provider CLIs.

**Acceptance.** Rehearse from October and December fixtures using disposable homes. Exercise old reader/new groups, stale cache, missing plugin, broken symlink, partial install and rollback. A plain profile still runs after restoration. Detect clients needing the MiniMax Preview selector and explain the compatible options.

**Excluded.** No modification to real accounts, provider packages or other projects.

### R14

**Correct product claims and operator guidance** · P1 · Documentation · Depends on R02, R11

Align README, client guides, plugin instructions, capability cards, doctor output and examples. Fix conflicting 14 versus 15 harness counts using registry-derived checks. Explain ordering, cooldowns, optional verification, host-specific tripwires, model attribution, manual distillation and limitations of shared mode. Include a verified answer, a verified silent change, a refused unsafe handoff and a stopped run.

**Acceptance.** Run examples against fixtures. Check generated content, internal links, command help and cross-host parity. Each advertised guarantee points to an enforcement site and executable test or is labeled as a recommendation.

**Excluded.** No general documentation rewrite or historical source cleanup.

### R15

**Ship the correctness release and rehearse rollback** · P0 · Release · Depends on R11, R12, R13, R14

Package a distinct candidate from green public main. Test wheel and source installs in clean Linux and macOS environments. Exercise a plain profile, group, deliberate provider error, stop, missing ledger and failing verifier. Start with observation-only comparisons of old and new verdicts on fixtures. Never repeat a real dispatch for comparison. Enable enforcement for compatible configurations, then update the machine's runtime and host plugins together in a separately authorized rollout.

**Acceptance.** A rollback drill restores executable target, profiles and plugins without deleting new evidence. Pending v2 runs remain readable with a compatible inspection tool. Suspend incompatible work instead of launching it on v1. Verify actual PATH and host cache after restart. A false accept, duplicate launch, lost record or incompatible consumer stops expansion immediately.

**Excluded.** No unrelated workstation changes, public release campaign or paid inference.

## Release 2 · Efficiency

### R16

**Measure time to accepted work** · P1 · Performance · Depends on R09, R11

Record queue wait, CLI startup, resolution, harness runtime, channel wait, postprocessing, verification and end-to-end milliseconds using monotonic durations within processes and correlated events across processes. Preserve existing timing field meanings. Separate overlapping elapsed time from summed worker time. Track cold and warm starts and report CPU, peak memory, disk bytes and retained artifact sizes.

**Acceptance.** Use delay fixtures and a fake clock to check subsecond timing and parallel paths. Measure at least 30 alternating samples per path on an idle documented machine, compare like-for-like builds, and report median and p95. Block an unexplained repeatable increase above 10% in median or 15% in p95 on the controlled runner. Treat noisy shared-host results as diagnostic only.

**Excluded.** No service or hardware procurement.

### R17

**Bound output storage and reporting memory** · P1 · Performance · Depends on R09, R16

Seek to bounded tails, stream and hash large outputs, avoid redundant reads and copies where feasible. Preserve exact answer bytes and evidence references. Apply explicit retention classes to raw diagnostics, accepted artifacts and active recovery data. Stream ledger filters and aggregation. Use a rebuildable index only if streaming misses the measured target. Reuse rotation and cleanup helpers with dry-run byte estimates.

**Acceptance.** Compare 128-byte, 8 MiB and 64 MiB outputs and 1k, 25k and 250k ledger rows. Reproduce the audit's fixed ten-row query. Target under 5 MiB traced incremental memory for that query and less than 2x growth from 25k to 250k records. Confirm identical totals and output hashes, valid Unicode boundaries and visible truncation. Preserve active, paused, disputed and unconfirmed runs. Test under constrained disk.

**Excluded.** No general retention redesign or deletion of recovery evidence.

### R18

**Enforce per-task limits and destination policy** · P1 · Routing policy · Depends on R04, R10, R16

Add an optional task policy for allowed providers, accounts and locality, maximum attempts, aggregate elapsed time, concurrency, token allowance and authorized spend. Include retries, fix rounds, auto-answers, fallback and review work. Reserve before concurrent launch when a hard limit is enforceable. When the provider cannot guarantee a cap, identify an advisory estimate or refuse a hard-cap request. Keep private accounting and broker services outside Agent Routing. Use existing broker HTTP contracts where applicable.

**Acceptance.** A local-only task never falls back to a hosted model. A first attempt consuming the budget prevents the next. Two concurrent branches cannot each spend the last reservation. Unknown price never becomes zero. An unsupported hard bound refuses before launch. Resume preserves consumed allowances. No secrets in explanations.

**Excluded.** No new payment provider or inferred spending authority.

### R19

**Explain routing decisions before and after dispatch** · P1 · CLI and board · Depends on R02, R10, R18

Extend profile resolution with an offline explanation view. Show applicable policy, compatible candidates, skip reasons, remaining limits, account cooldown and freshness, chosen route, required verification and expected output. Add the resulting decision trace to existing run inspection and the board. Tie group, attempt, task and workflow IDs together. Keep prompts, private URLs, credentials and account identifiers redacted by default.

**Acceptance.** Offline preview launches no provider and writes no state. With a frozen snapshot it agrees with dispatch. When availability changes, the trace explains the difference. A maintainer can reconstruct an incident without reading raw logs.

**Excluded.** No separate dashboard application.

## Release 3 · Evaluation

### R20

**Record independent outcome labels** · P1 · Evaluation · Depends on R11, R12, R16

Add a versioned local feedback record bound to an accepted artifact. Capture task type, difficulty band, independent verdict, rejection reason, rework, later regression and evidence source. Distinguish machine checks, blinded review, human acceptance and self-report. Keep corrections append-only and deduplicate resumed attempts. Expose coverage and sample size. Preserve existing human-curated model cards.

**Acceptance.** A transport-only success, missing identity, silent stop or self-assessment cannot inflate a verified model score. Report unresolved and unaudited attempts explicitly. A later rollback updates the accepted-task view without rewriting history.

**Excluded.** No autonomous model promotion or retroactive quality claims.

### R21

**Establish a fixed comparison suite** · P2 · Evaluation · Depends on R18, R20

Start with deterministic local tasks for code repair, review with planted defects, extraction, constrained edits, tool use, ambiguous instructions and multi-step dependencies. Include known impossible tasks where abstention is correct. Freeze prompts, base commits, tool permissions, model versions and acceptance rubrics. Compare one fixed eligible route, current ordered groups and proposed recommendations on matched work. Separate selection from harness quality. Use held-out cases and report failures as well as wins.

**Acceptance.** Fixture replay produces repeatable scores and no provider traffic. A live comparison, if separately authorized and capped, randomizes order, records all attempts, uses blind review for subjective work and reports uncertainty. Without representative live evidence publish no savings or model superiority claims.

**Excluded.** No paid trials without cost limits and authorization.

### R22

**Recommend candidates in observation mode** · P2 · Routing policy · Depends on R19, R21

Filter hard constraints first. Among eligible candidates, show measured acceptance, known cost, time and uncertainty by task class, version and harness. Keep quota availability separate from quality. Start with a transparent comparison, conservative fallback to configured order and explicit reasons for abstention. Compute alternative choices without dispatching additional work. Flag account pressure, stale data, price uncertainty and low sample coverage.

**Acceptance.** A recommendation cannot override explicit model choice, host boundaries, privacy, hard limits or cooldown. Sparse or stale evidence leaves order unchanged. Reports compare the policy actually used with the proposed choice and never claim a hypothetical result was observed.

**Excluded.** No duplicate live dispatch or change to the selected route.

## Release 4 · Adaptive routing

### R23

**Enable optional adaptive routing only after a measurable win** · P2 · Evaluation and release · Depends on R22

Preserve ordered groups as the default. Allow an explicit opt-in per profile or task class. Roll out to a small eligible cohort with an immediate switch back to deterministic ordering. Record policy version and exact choice rationale. Freeze learning on identity drift or missing evidence. Never explore by duplicating side-effecting production work.

**Acceptance.** Use the comparison gate below. Reject promotion on any policy violation or unbounded cost. Demonstrate rollback without changing existing run ownership or pending task decisions. If evidence stays inconclusive, ship the comparison report and keep automatic selection disabled.

**Excluded.** No automatic promotion without the comparison gate.

## Continuous assurance

### R24

**Maintain a continuous routing assurance suite** · P1 · QA and maintenance · Depends on R01

Start in parallel. Add an offline release matrix for all 15 harnesses and all supported hosts. Include output fixtures, alias handling, version drift, capability, channel availability, usage parsing and unknowns. Promote sanitized real response fixtures only with provenance. Separate last observed from last reviewed vendor facts. Triage the 180 pending source hashes seen at the audit baseline by affected active routes and deprecations, re-count before work, and avoid bulk acknowledgment.

**Acceptance.** Every changed adapter gets positive, negative and missing-data tests. Every route records the strongest evidence available, from catalog entry through fixture, handshake and dated live exercise. A vendor change opens an actionable review with affected models. A stale or unreadable source cannot silently become verified.

**Excluded.** No rolling vendor backlog as a release gate.

## Comparison gate for Releases 3 and 4

These are proposed targets, not performance already achieved. Establish confidence intervals and a sample-size plan before examining live results.

| Measure | Definition and decision |
|---|---|
| False acceptance | Independent failures marked acceptable divided by audited accepted tasks. Require zero in the adversarial suite and report real-world audit coverage. Any confirmed unattended false acceptance suspends the affected policy. |
| First-attempt acceptance | Independently accepted on first model attempt divided by all eligible assigned tasks. Report unresolved, refused and abandoned separately to prevent selective exclusion. |
| Cost per accepted task | Sum all attempt and review costs, including failed tasks, divided by independently accepted tasks. No denominator means unavailable. Separate known incremental charges, subscription allocation and local compute. No cost win when missing charges could reverse it. |
| Time to acceptance | Submission through final accepted evidence, including wait, repeated work and verification. Report median, p95, timeout and noncompletion rates together. |
| Rework and regression | Human correction minutes, fix rounds, reversed acceptances and reopened work within a declared review window. |
| Replay and disclosure | Zero duplicate irreversible actions, unauthorized destinations or automatic handoffs on ambiguous failures in the release matrix. |
| Adaptive promotion | Suggested threshold for a held-out task class is a 10% improvement in cost per accepted task or median acceptance time. Use a predeclared primary measure and paired 95% interval excluding no improvement. Require acceptance-rate lower confidence bound no worse than two percentage points below baseline, no material increase in rework and p95 no more than 10% worse. If underpowered, remain advisory. |

## Release boundaries

R15 includes the release rehearsal and the authorized rollout. Track the review, merge and deployment evidence as it happens. R15 is the last package to close. Its earlier implementation checks can pass before the final release gates. There is no requirement to close R15 before merging a candidate.

For R24, apply the [finite Release 1 definition](README.md#four-finite-releases). Independent maintenance of sources has its own backlog. Performance targets and promotion rules apply only in their assigned releases.
