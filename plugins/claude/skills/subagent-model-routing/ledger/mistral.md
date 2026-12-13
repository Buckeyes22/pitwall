# Mistral — open-weight models

- **Tier:** Unranked pending local benchmarks.
- **Operational caveats:** Choose the checkpoint ID advertised by a configured endpoint. Confirm the server context limit before allocating the prompt and output budget.
- **Evidence:** [Released artifacts](https://huggingface.co/mistralai/Mistral-Large-4-1T-A52B) and the sources in the family facts.

<!-- MODEL-FACTS:mistral START (generated from docs/agents/model-facts/families/mistral; edit facts.json, not this block) -->
- **Models:** `mistral-large-4`, `mistral-small-4`
- **Context:** `mistral-large-4`: 1,048,576 tokens; `mistral-small-4`: 262,144 tokens.
- **Effort:** `mistral-large-4`: low, medium, high (default high), cannot be disabled; `mistral-small-4`: none, high (default none).
- **Sampling:** `mistral-large-4`: temperature 1.0, top_p 0.95.
- **Shown by artifact (`mistral-large-4`):** Use low for quick exchanges, medium for routine tasks and high for complex agent work. Large 4 rejects none.
- **Shown by artifact (`mistral-small-4`):** Small 4 accepts none or high. Choose high for demanding tasks.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/mistral/FACTS.md`.
<!-- MODEL-FACTS:mistral END -->
