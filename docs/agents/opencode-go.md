# OpenCode Go subscription models

[OpenCode Go](https://opencode.ai/docs/go/) is a subscription inside OpenCode that serves a curated list of open and proprietary coding models through the `opencode-go` provider. This page documents how those models route through Agent Routing, which IDs belong to each family, and how to check plan limits. The plan's model list and usage math are owned by Anomaly and change over time; the authoritative live list is `https://opencode.ai/zen/go/v1/models`.

## Connecting

1. Subscribe at [opencode.ai/auth](https://opencode.ai/auth) and copy the Go API key.
2. Run `/connect` in the OpenCode TUI, select **OpenCode Go**, and paste the key.
3. Models appear under the `opencode-go` provider as `opencode-go/<model-id>` (for example `opencode-go/kimi-k3.1-pro`).

## Routing

`opencode-shim` is the dispatch path. The registry claims the `opencode-go/*` route families for GLM, MiniMax, Kimi, DeepSeek, Qwen, GPT, Grok, Muse, LongCat, MiMo, and Tencent Hy, so bare specs resolve to the opencode harness and pick up the right reference wiring:

```bash
opencode-shim.sh opencode-go/kimi-k3.1-pro prompt.md
route-shim.sh opencode-go/hy4 prompt.md
route-shim.sh go-burst prompt.md   # a profile in pitwall.toml with model = "opencode-go/mimo-v2.6-flash"
```

Model-specific prompting follows the family's canonical reference (`prompting/` collection and the bundled `references/model-prompting.md` sections, including the new LongCat, MiMo, and Tencent Hy cards).

## Model table

These examples were checked against the [public Go model list](https://opencode.ai/zen/go/v1/models) on December 13, 2026. The table covers selected text and coding routes. Availability and context can differ from a vendor API or downloadable checkpoint. Check `opencode models` for your account.

| Family | Go model IDs |
|---|---|
| [Grok](../prompting/xai-grok-prompting-reference.md) | `opencode-go/grok-4.7` |
| [GPT](../prompting/openai-codex-gpt-prompting-reference.md) | `opencode-go/gpt-6-luna` |
| [GLM](../prompting/glm-zhipu-prompting-reference.md) | `opencode-go/glm-5.4`, `opencode-go/glm-5.3`, `opencode-go/glm-5.3-flash` |
| [Kimi](../prompting/kimi-moonshot-prompting-reference.md) | `opencode-go/kimi-k3.1-pro`, `opencode-go/kimi-k3` |
| [LongCat](../prompting/meituan-longcat-prompting-reference.md) | `opencode-go/longcat-2.5` |
| [MiMo](../prompting/xiaomi-mimo-prompting-reference.md) | `opencode-go/mimo-v2.6-pro`, `opencode-go/mimo-v2.6-flash` |
| [MiniMax](../prompting/minimax-prompting-reference.md) | `opencode-go/minimax-m4`, `opencode-go/minimax-m3.1-flash`, `opencode-go/minimax-m3` |
| [Muse](../prompting/meta-muse-code-prompting-reference.md) | `opencode-go/muse-ember-1.1-free`, `opencode-go/muse-spark-1.3-contributor`, `opencode-go/muse-spark-1.2-contributor` |
| [Qwen](../prompting/qwen-alibaba-prompting-reference.md) | `opencode-go/qwen4-max`, `opencode-go/qwen3.8-max`, `opencode-go/qwen3.8-flash`, `opencode-go/qwen3.7-plus` |
| [DeepSeek](../prompting/deepseek-prompting-reference.md) | `opencode-go/deepseek-v4.1-flash`, `opencode-go/deepseek-v4-pro` |
| [Tencent Hy](../prompting/tencent-hy-prompting-reference.md) | `opencode-go/hy4`, `opencode-go/hy4-flash` |

For profiles using the former Hy4 or LongCat 2.5 previews, replace the old ID explicitly. Review plan costs before switching from a free preview. The [host facts](model-facts/hosts/opencode-go/FACTS.md) record endpoint limits separately from the model families.

## Tier facts that change routing decisions

Check [current Go usage limits](https://opencode.ai/docs/go/) before parallel dispatches. Model allowances differ and enabling balance fallback can incur additional costs. Keep confidential work off Contributor tiers, which may allow training on inputs and outputs.

## Pairing caveats

- The GLM-5.3 served by the `zai-coding-plan` provider and the open-weight `zai-org/GLM-5.3` are documented separately; treat checkpoint identity as unverified unless Z.ai states equivalence.
- `Qwen/Qwen3.8-Flash-Next` is the open-weight Flash release; its pairing with the Go `qwen3.8-flash` id is a documented presumption, not a vendor statement.
- Session affinity matters: OpenCode sends `x-opencode-session` automatically; when proxying other clients at the Go endpoints, preserve a stable session header or accept worse prompt-cache hit rates.

## Where the deployability evidence lives

[Model dossiers](../models/README.md) cover the checkpoints for which Pitwall has serving evidence. A Go route or open-weight picker entry alone makes no claim about tested hardware, provider images or deployment costs.
