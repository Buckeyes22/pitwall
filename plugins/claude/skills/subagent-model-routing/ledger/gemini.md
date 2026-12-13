# Gemini — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.
> Review the reported model before attributing a result. A requested model alone
> leaves identity unconfirmed. Update recommendations manually after review.

- **Tier:** Unranked — pending benchmark *(seed ranking)*
- **Excels at:** (not yet benchmarked against the roster)
- **Struggles with:** (observations pending)
- **Operational caveats:** dispatches through Google Antigravity CLI via `agy-shim.sh`; access and model availability are tier-gated. The shim defaults to `gemini-4-hydrogen` at medium effort and always adds the dispatch workspace. Hydrogen and Neon allow `xhigh`. Check plan access with `agy models` before selecting Carbon or Neon. Authentication is interactive unless Gemini API-key configuration is supplied. In restricted headless mode, command permission can be auto-denied; the shim detects the `jetski: no output produced` diagnostic and exits `77` (EX_NOPERM) instead of the CLI's 0. Antigravity also exposes Claude and GPT-OSS slugs only through explicit `<slug>@agy`; Claude slugs are blocked on the Claude host
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-08-27 (seed)

<!-- MODEL-FACTS:gemini START (generated from docs/agents/model-facts/families/gemini; edit facts.json, not this block) -->
- **Models:** `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon` (retires 2026-12-15), `gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-3.1-pro`
- **Context:** `gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon`, `gemini-3.8-flash`, `gemini-3.1-pro`: 1,048,576 tokens, output 65,536.
- **Effort:** `gemini-4-carbon`, `gemini-4-argon`, `gemini-3.8-flash`: low, medium, high (default medium); `gemini-4-neon`, `gemini-4-hydrogen`: low, medium, high, xhigh (default high); `gemini-3.6-flash`: minimal, low, medium, high (default medium); `gemini-3.1-pro`: low, medium, high (default high).
- **Effort on other values:** `gemini-3.8-flash`: other values are rejected.
- **Stated by harness (`gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`):** Antigravity defaults to medium. Neon and Hydrogen allow xhigh via --effort xhigh or an -xhigh model suffix. Use one form per request. Carbon tops out at high.
- **Stated by vendor (`gemini-4-argon`, `gemini-4-carbon`):** From December 15, 2026, the Gemini API redirects Argon to Carbon. Check thinking budgets and timeouts because Carbon can spend more tokens on difficult tasks.
- **Stated by vendor (`gemini-4-carbon`, `gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon`):** Gemini 4 responses default to 65,536 tokens. For longer output on the Interactions API, raise max_output_tokens and use SDK automatic continuation, manual continuation or background execution.
- **Stated by vendor (`gemini-4-carbon`):** Remove explicit cache references when migrating to Carbon. Implicit caching starts at 4,096 tokens.
- **Stated by vendor (`gemini-4-carbon`):** For difficult Carbon requests, set HTTP timeouts to at least 15 minutes or use background execution. Allow at least 32,768 output tokens for reasoning and the answer.
- **Stated by vendor (`gemini-3.8-flash`):** Gemini 3.8 Flash spends more tokens on long agentic tasks by design; lower thinking_level to low for everyday work to cut cost.
- **Stated by vendor (`gemini-3.8-flash`):** Do not ask Gemini 3.8 Flash for minimal thinking; the API returns an error. Use low, medium, or high.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/gemini/FACTS.md`.
<!-- MODEL-FACTS:gemini END -->
