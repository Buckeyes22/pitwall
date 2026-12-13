# NVIDIA Nemotron — open-weight models

- **Tier:** Unranked pending local benchmarks.
- **Operational caveats:** Choose the checkpoint ID advertised by a configured endpoint. Confirm the server context limit before allocating the prompt and output budget.
- **Evidence:** [Released artifacts](https://huggingface.co/nvidia/NVIDIA-Nemotron-3.5-Super-VL-120B-A12B-BF16) and the sources in the family facts.

<!-- MODEL-FACTS:nemotron START (generated from docs/agents/model-facts/families/nemotron; edit facts.json, not this block) -->
- **Models:** `nemotron-3.5-super-vl`, `nemotron-3.5-bolt-74b-a9b`, `nemotron-3.5-bolt-e4b`, `nemotron-3.5-bolt-e2b`, `nemotron-3.5-lightning`
- **Context:** `nemotron-3.5-super-vl`, `nemotron-3.5-lightning`: 1,048,576 tokens; `nemotron-3.5-bolt-74b-a9b`: 262,144 tokens; `nemotron-3.5-bolt-e4b`, `nemotron-3.5-bolt-e2b`: 65,536 tokens.
- **Sampling:** `nemotron-3.5-super-vl`, `nemotron-3.5-bolt-74b-a9b`, `nemotron-3.5-lightning`: temperature 1.0, top_p 0.95; `nemotron-3.5-bolt-e4b`, `nemotron-3.5-bolt-e2b`: temperature 1.0, top_p 0.95, top_k 64.
- **Shown by artifact (`nemotron-3.5-super-vl`):** Set enable_thinking explicitly when switching checkpoints. This template defaults to on.
- **Shown by artifact (`nemotron-3.5-bolt-74b-a9b`):** Set enable_thinking explicitly when switching checkpoints. This template defaults to on.
- **Shown by artifact (`nemotron-3.5-bolt-e4b`):** Set enable_thinking explicitly when switching checkpoints. This template defaults to off.
- **Shown by artifact (`nemotron-3.5-bolt-e2b`):** Set enable_thinking explicitly when switching checkpoints. This template defaults to off.
- **Shown by artifact (`nemotron-3.5-lightning`):** Set enable_thinking explicitly when switching checkpoints. This template defaults to on.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/nemotron/FACTS.md`.
<!-- MODEL-FACTS:nemotron END -->
