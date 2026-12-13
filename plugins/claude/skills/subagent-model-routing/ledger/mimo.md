# MiMo (V2.6 current; V2.5 retires 2026-10-21) — capability card (seed example)

> Seed example — maintain via `/pitwall:distill` and your own ledger.

- **Tier:** Not yet ranked *(seed)*
- **Excels at:** omnimodal (text/image/video/audio) at 15B active parameters; 1M context; cheap high-volume Go tiers (30,100 requests per 5 hours on MiMo-V2.5, which retires 2026-10-21)
- **Struggles with:** no first-party prompting guide (thinking can be switched off with `thinking.type` on Xiaomi's hosted API)
- **Operational caveats:** Xiaomi 311B/15B MoE (Pro: 1.02T/42B, text-only), native FP8, MIT license. Self-host: vLLM recipe pins TP=4 for V2.5 (TP=8 broken) and 8x B200 for Pro; subscription routes for new work are `opencode-go/mimo-v2.6-flash` / `opencode-go/mimo-v2.6-pro`; `opencode-go/mimo-v2.5` / `opencode-go/mimo-v2.5-pro` retire on 2026-10-21, after which requests fail. The architecture and self-host details here are documented for V2.5. Card sampling: temperature=1.0, top_p=0.95.
- **Evidence:** seed default — replace with your own observations via `/pitwall:distill`; observations accumulate in `~/.local/state/pitwall/agents/ledger/observations.jsonl`
- **Last distilled:** 2026-09-07 (seed)

<!-- MODEL-FACTS:mimo START (generated from docs/agents/model-facts/families/mimo; edit facts.json, not this block) -->
- **Models:** `mimo-v2.6-pro`, `mimo-v2.6-flash`, `mimo-v2.6-pro-ultraspeed`
- **Context:** 1,048,576 tokens, output 131,072.
- **Sampling:** temperature 1.0, top_p 0.95; custom values are ignored.
- **Reasoning:** pass the whole assistant message, reasoning included, back on every turn (`mimo-v2.6-pro`, `mimo-v2.6-flash`, `mimo-v2.6-pro-ultraspeed`).
- **Stated by vendor:** When deep thinking is enabled, preserve reasoning_content in assistant messages with tool calls across turns. The MiMo API can reject incomplete tool history with HTTP 400.
- **Stated by vendor:** Xiaomi retired the V2.5 text API IDs on October 21, 2026. Use V2.6 Flash or Pro for text generation. Pro UltraSpeed requires contacting Xiaomi.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/mimo/FACTS.md`.
<!-- MODEL-FACTS:mimo END -->
