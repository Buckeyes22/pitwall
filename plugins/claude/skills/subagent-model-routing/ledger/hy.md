# Tencent Hy (Hy3 / Hy4-preview) — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.

- **Tier:** Not yet ranked *(seed)*
- **Excels at:** production-grade tool-call stability across coding scaffolds; an explicit `reasoning_effort` dial; cheap Go tiers (Hy3: 4,300 requests per 5 hours)
- **Struggles with:** no first-party English prompting guide; Hy4-preview may be superseded by a final Hy4
- **Operational caveats:** Use `opencode-go/hy4` or `opencode-go/hy4-flash`. TokenHub retired the Hy4 preview on December 7. For self-hosting, review the Tencent Hy license for each checkpoint.
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-09-07 (seed)

<!-- MODEL-FACTS:hy START (generated from docs/agents/model-facts/families/hy; edit facts.json, not this block) -->
- **Models:** `hy4`, `hy4-flash`, `hy3`
- **Context:** `hy4`, `hy4-flash`: 1,048,576 tokens, output 65,536; `hy3`: 262,144 tokens, output 131,072.
- **Effort:** `hy4`, `hy4-flash`: no_think, high (default high); `hy3`: no_think, low, high (default no_think).
- **Effort on other values:** other values are rejected.
- **Sampling:** temperature 0.9, top_p 1, top_k -1.
- **Shown by artifact (`hy4-preview`):** Hy4 preview can reason longer than a task needs and tends to over-verify its own work. Expect slow, verbose answers; bound scope and effort for routine edits.
- **Shown by artifact (`hy4`, `hy4-flash`):** The Hy4 chat template keeps earlier reasoning only when tools are present, unless preserved_thinking is set; send reasoning back in tool loops.
- **Shown by artifact (`hy4-flash`, `hy4`):** Tencent positions Hy4 flash for everyday work such as search, documents, slides and simple front ends, and Hy4 for long-horizon software engineering.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/hy/FACTS.md`.
<!-- MODEL-FACTS:hy END -->
