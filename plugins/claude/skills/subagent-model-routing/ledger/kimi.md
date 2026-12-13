# Kimi K3 — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.

- **Tier:** Mid-tier (between GLM-5.3 Opus peer and MiniMax-M3.1-Flash-Preview Sonnet peer) *(seed ranking)*
- **Excels at:** mid-tier authoring, burst parallelism
- **Struggles with:** 1-3 sustained concurrency (502s)
- **Operational caveats:** Choose `kimi-code/k3.1-pro` or `kimi-code/k3.1-pro-highspeed` for new Kimi Code profiles. The plan retires K3 on December 18, 2026. The CLI owns effort selection.
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-07-07 (seed)

<!-- MODEL-FACTS:kimi START (generated from docs/agents/model-facts/families/kimi; edit facts.json, not this block) -->
- **Models:** `kimi-k3.1-pro`, `kimi-k3`, `kimi-k2.7-code`, `kimi-k2.6`, `kimi-k3.1-pro-highspeed`
- **Context:** `kimi-k3.1-pro`: 1,048,576 tokens, output 1,048,576; `kimi-k3`, `kimi-k3.1-pro-highspeed`: 1,048,576 tokens; `kimi-k2.7-code`, `kimi-k2.6`: 262,144 tokens.
- **Effort:** `kimi-k3.1-pro`, `kimi-k3`, `kimi-k3.1-pro-highspeed`: low, high, max (default max), cannot be disabled.
- **Sampling:** `kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`: custom values are ignored; `kimi-k2.7-code`: temperature 1.0, top_p 0.95.
- **Reasoning:** pass the whole assistant message, reasoning included, back on every turn (`kimi-k3.1-pro`, `kimi-k3`, `kimi-k2.7-code`, `kimi-k3.1-pro-highspeed`).
- **Stated by vendor (`kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`):** The direct API uses kimi-k3.1-pro-highspeed for faster generation with K3.1 Pro capabilities.
- **Stated by harness (`kimi-k3.1-pro`, `kimi-k3.1-pro-highspeed`, `kimi-k3`):** Kimi Code retires k3 and k3-256k on December 18, 2026 at 20:00 UTC+8. Choose k3.1-pro or k3.1-pro-highspeed on a qualifying plan and check the local alias. Kimi Code defaults to high effort, while the direct API defaults to max.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/kimi/FACTS.md`.
<!-- MODEL-FACTS:kimi END -->
