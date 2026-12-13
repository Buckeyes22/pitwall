# Claude Fable 5 — capability card (seed example)

> System-card prior — maintain routing confidence via `/pitwall:distill` and your own ledger.

- **Route:** `claude-shim.sh <prompt-file> --model fable` from the Codex and Copilot packages; Claude-hosted work uses native `Agent` calls
- **Tier:** hardest generally available Claude seat; unranked against other providers until local ledger evidence exists
- **Excels at:** frontier-level general coding, long-context agentic work, multimodal and professional tasks; published safeguarded results exceed Opus 4.8 on several coding benchmarks
- **Struggles with:** high-risk biology and cybersecurity requests can be blocked or fall back to Opus 4.8 without notice; external testing found that it sometimes over-justified borderline multi-agent orchestration choices
- **Operational caveats:** production safeguards are part of the route, so benchmark and local behavior may combine the underlying Fable path with fallback. Use narrow authorization boundaries, confirmation gates for destructive/external actions, and deterministic verification. This repository intentionally has no Mythos route/card.
- **Evidence:** official [Claude Fable 5 & Claude Mythos 5 System Card](https://www.anthropic.com/claude-fable-5-mythos-5-system-card) (June 9, 2026) via the Fable-only runtime guidance in `../references/model-prompting.md#claude-fable-52`
- **Last distilled:** 2026-07-10 (system-card seed)

<!-- MODEL-FACTS:claude-fable-5 START (generated from docs/agents/model-facts/families/claude-fable-5; edit facts.json, not this block) -->
- **Models:** `claude-fable-5`, `claude-fable-5.1`, `claude-mythos-5.1`, `claude-fable-5.2`, `claude-mythos-5.2`
- **Context:** 1,000,000 tokens, output 128,000.
- **Effort:** low, medium, high, xhigh, max (default high), cannot be disabled.
- **Sampling:** custom values are ignored.
- **Stated by vendor (`claude-fable-5`):** On long runs, tell it to check each progress claim against a tool result from the session and to say plainly what is unverified; this nearly eliminated fabricated status reports.
- **Stated by vendor (`claude-fable-5.1`):** Start at high, the default. At medium it roughly matches Fable 5 at lower cost, and at low it often rivals Opus and Sonnet models on cost per task. Re-run sweeps, as levels are recalibrated.
- **Stated by vendor (`claude-fable-5.1`):** Thinking is always on. Disabled and budget_tokens return 400, as do forced tool use and non-default sampling parameters. Steer cost with effort.
- **Stated by vendor (`claude-fable-5.1`):** It writes fewer updates during long tool runs. Set thinking display to updates to receive them, remove lines that hold findings for the end, and ask for a standalone recap.
- **Stated by vendor (`claude-fable-5.1`):** On autonomous runs it may announce a next step instead of doing it, or ask permission for work already requested. Tell it nobody can answer and to proceed on reversible steps.
- **Stated by vendor (`claude-fable-5.1`):** At xhigh and max it may draft a long deliverable in thinking and again in the reply. Prefer high for such requests and set max_tokens for thinking plus reply.
- **Stated by vendor (`claude-fable-5.1`):** At low effort it searches less and answers from memory. Raise effort for turns needing fresh facts, or add a nudge to verify with a search tool.
- **Stated by vendor (`claude-fable-5.1`):** It tends to rewrite a whole file for a small change, costing output tokens. Ask for targeted edits and to keep changes and tests to what the task asks.
- **Stated by vendor (`claude-fable-5.1`):** Thinking blocks pass only while everything before them is unchanged, and a failed prefix check may return a 400. Keep history append-only and send changes as mid-conversation system messages.
- **Stated by vendor (`claude-mythos-5.1`):** Mythos 5.1 is the same model, specs and price as Fable 5.1 under the id claude-mythos-5-1. It is open only to organizations verified through an Anthropic program, such as the Cyber Verification Program; apply to the program that fits.
- **Stated by harness (`claude-fable-5.2`):** In Claude Code v2.1.321 and later, fable selects Fable 5.2 except in Claude apps gateway sessions, where it selects Fable 5. ANTHROPIC_DEFAULT_FABLE_MODEL overrides the alias. Fable 5.2 defaults to medium in Claude Code and high in the API.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Start at high; most of the capability gain is already there. Use medium for interactive work, xhigh only where evals show a gain, and re-run the effort sweep instead of reusing Fable 5.1 settings.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Changing the system prompt, tools or any earlier message mid-conversation now fails the prefix check with a 400. Keep history append-only; Claude Code and the Agent SDK already do.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Forced tool choice (any, or a named tool) returns a 400, as does disabling thinking. For schema-valid output keep tool_choice auto and use strict tool use or JSON outputs.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Lines asking it to answer without deliberating no longer stop thinking at medium effort and above. Remove them and lower effort for easy turns; keep max_tokens large enough for thinking plus text.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** On long tasks it may stop early with a list of what remains or an offer to continue, more often at low and medium effort. For unattended runs, tell it to work through ordinary obstacles and finish.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Telling it the code is its own makes it consolidate duplicates and fix nearby problems, with far more tokens and unrequested changes. Omit that where the user wants minimal edits, and check its PR summaries against the diff.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** It follows accumulated cautions closely and reads any rule with never as absolute. Prune stale notes and memory, and list the routine steps it may take without approval.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** Its updates between tool calls arrive as thinking blocks that are empty at the default display, so long turns look silent. Set thinking display to updates or summarized.
- **Stated by vendor (`claude-fable-5.2`, `claude-mythos-5.2`):** It plans and orchestrates other models well, and at xhigh and max it may start subagents to review its own work. Check which model subagents use, since they can dominate session cost.
- **Stated by vendor (`claude-mythos-5.2`):** Mythos 5.2 shares Fable 5.2's specs and price under the id claude-mythos-5-2, but only organizations verified through an Anthropic program, such as the Cyber Verification Program, can use it.
- **Stated by harness:** Claude Code loads CLAUDE.md and CLAUDE.local.md from the working directory and every directory above it, root first. AGENTS.md is read only when no CLAUDE.md exists.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/claude-fable-5/FACTS.md`.
<!-- MODEL-FACTS:claude-fable-5 END -->
