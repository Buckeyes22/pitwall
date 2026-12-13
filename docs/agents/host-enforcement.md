# Host enforcement and channel evidence

The host runs the routing skill. A harness runs a child. A host can load a
skill without installing its hooks or connecting a child. Check each separately.

## Which controls run

[Workflow validation](workflows.md) checks the declared `--host` against the
registry before launching an explicit provider task. The caller supplies that
value. Pitwall cannot authenticate the caller from it or control arbitrary
shell commands outside the runner.

| Host | Workflow constraint | Controls shipped with the plugin | Instructions the host must follow |
| --- | --- | --- | --- |
| Claude Code | Keep Claude native. | PreToolUse steering gate and launch guard. Stop hooks check routing boundaries and prompt for ledger notes. | Use native Agents for native work. Inspect every result and apply the requested verifier. |
| Codex | Keep Codex native. | PreToolUse steering gate only. | Keep native work in the host, choose connected launches and inspect results. No launch guard or Stop tripwire checks this. |
| GitHub Copilot CLI | All 15 external harnesses are eligible for validation. Copilot itself is host-only. | Routing skills only. | Follow the routing, steering and review instructions. The plugin supplies no tool gate, launch guard or Stop tripwire. |

With hooks active, a dispatched Claude or Codex session must acknowledge
blocking steers before ordinary tool use. The gate exempts the channel's
`ask_orchestrator`, `read_steering` and `ack_steer` tools. An unavailable
gate blocks a dispatched session. A normal session without dispatch identity
does not need the gate.

Claude's launch guard tracks routing sessions through skill activation,
prompt expansion and managed calls. It denies recognizable disconnected
launches while active. Native Agents and connected shims remain available.
Opaque wrappers can escape recognition. The Stop checks are one-time
checkpoints, with loop protection and fail-open transcript parsing.

- The DAG check looks for a foreign workflow host, native Claude routed
  through the route shim, or a Claude model passed to Antigravity in a routing turn.
- The ledger check prompts for a qualitative note after a direct shim with
  a recorded non-OK outcome when the turn lacks a ledger command. Managed
  calls do not trigger this check.

Neither hook validates a result sentinel. Treat a missing required sentinel
as incomplete evidence. A printed path or process exit alone cannot establish
acceptance. Check the recorded [provider response](provider-responses.md),
run outcome and required verification before using an answer. Preserve stops,
uncertain launches and failed checks across handoffs. For a group use only
the [selected artifact](routes.md).

## What channel checks establish

1. **Registration.** All three hosts have supported configuration formats.
   An enabled entry can advertise the channel to a direct shim. It says
   nothing about executable health or delivery. Pi and dsh lack supported
   child registrations. Managed interactive dispatch refuses them before
   launch. Use a direct shim with ask support for file-backed pause/resume.
2. **Handshake.** Managed preflight starts the registered local command in
   the child role. It checks initialization for MCP `2025-06-18`, the exact
   three child tools listed above and successful exit. It never invokes a
   tool or starts a model. A host's own server check does not test a child's
   environment forwarding.
3. **Demonstrated exchange.** Record a real child ask, the orchestrator's
   reply and the terminal response for that dispatch. Keep the harness,
   version and date with the evidence. The [channel guide](orchestrator-channel.md)
   records a Grok Build exchange on 2026-10-07. That observation applies only
   to the tested setup. [Doctor](doctor.md) skips interactive delivery and
   launch enforcement in its offline checks. Synthetic exchanges demonstrate
   protocol behavior only.
