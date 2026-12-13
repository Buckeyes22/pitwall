# MiniMax — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.

- **Tier:** The historical seed ranked the preview as a Sonnet peer. M4 and production M3.1 Flash await local comparison.
- **Excels at:** Pending local benchmarks for both new models.
- **Struggles with:** The preview occasionally stalled. Validate production reliability independently.
- **Operational caveats:** MiniMax Code defaults to `minimax/MiniMax-M3.1-Flash`. Use `minimax/MiniMax-M4` for M4 with a compatible client. OpenCode Go serves `opencode-go/minimax-m4` and `opencode-go/minimax-m3.1-flash`. Check the effective client context before dispatch.
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-07-07 (seed)

<!-- MODEL-FACTS:minimax START (generated from docs/agents/model-facts/families/minimax; edit facts.json, not this block) -->
- **Models:** `minimax-m4`, `minimax-m3.1-flash`, `minimax-m3`, `minimax-m2.7`, `minimax-m3.1-flash-preview`
- **Context:** `minimax-m4`: 1,000,000 tokens; `minimax-m3.1-flash`, `minimax-m3`: 1,048,576 tokens; `minimax-m2.7`: 204,800 tokens.
- **Effort:** `minimax-m4`, `minimax-m3.1-flash`: low, medium, high, xhigh, max (default max), cannot be disabled.
- **Effort on other values:** `minimax-m4`, `minimax-m3.1-flash`: other values are rejected.
- **Sampling:** `minimax-m3.1-flash`, `minimax-m3`: temperature 1.0, top_p 0.95; `minimax-m2.7`: temperature 1.0, top_p 0.95, top_k 40.
- **Reasoning:** pass the whole assistant message, reasoning included, back on every turn (`minimax-m4`, `minimax-m3.1-flash`, `minimax-m3`, `minimax-m2.7`).
- **Stated by vendor:** In multi-turn and tool-use work, send the model's full previous reply back, thinking blocks included, or its reasoning chain breaks.
- **Stated by vendor (`minimax-m4`, `minimax-m3.1-flash`):** Disabling thinking or selecting none returns HTTP 400. Use output_config.effort with Anthropic, reasoning_effort with Chat Completions and reasoning.effort with Responses.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/minimax/FACTS.md`.
<!-- MODEL-FACTS:minimax END -->
