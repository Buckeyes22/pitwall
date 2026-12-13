# LongCat-2.0 — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.

- **Tier:** Not yet ranked *(seed)*
- **Excels at:** long-context work at very low token cost; unlimited-usage Go tier (11,400 requests per 5 hours); thinking on/off control
- **Struggles with:** no first-party English prompting guide; tool arguments must be dicts, not OpenAI-style strings
- **Operational caveats:** Use `opencode-go/longcat-2.5`. The released weights have a 524,288-token context. The vendor API supports 1M. Check the actual endpoint limit.
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-09-07 (seed)

<!-- MODEL-FACTS:longcat START (generated from docs/agents/model-facts/families/longcat; edit facts.json, not this block) -->
- **Models:** `longcat-2.5`, `longcat-2.0`, `longcat-2.5-preview`
- **Context:** `longcat-2.5`: 524,288 tokens, output 262,144; `longcat-2.0`: 262,144 tokens, output 131,072; `longcat-2.5-preview`: 1,000,000 tokens, output 131,072.
- **Sampling:** `longcat-2.5`: temperature 1.0, top_p 0.95; custom values are ignored.
- **Stated by vendor (`longcat-2.5`, `longcat-2.5-preview`, `longcat-2.0`):** LongCat-2.5 and its preview accept image input as well as text; LongCat-2.0 is text only. The API now serves only LongCat-2.5.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/longcat/FACTS.md`.
<!-- MODEL-FACTS:longcat END -->
