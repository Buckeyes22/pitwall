# Muse Spark, Ember and Spark Open — capability card (seed)

> Seed card — maintain via `/pitwall:distill` and local ledger evidence.

- **Tier:** Unranked pending local evidence
- **Excels at:** (not yet benchmarked)
- **Struggles with:** (not yet benchmarked)
- **Operational caveats:** Muse Code defaults in Pitwall to `muse-wonder-1.0`. Select `muse-ember-1.1` or `muse-ember-1.0` explicitly for bounded work. Spark 1.3 Standard and both Ember models accept `max`. Muse Code handles `ultra` locally. Spark Open requires a separate endpoint.
- **OpenCode Go:** `opencode-go/muse-ember-1.1-free` has host-specific limits. Contributor requests to `opencode-go/muse-spark-1.3-contributor` may be used for training. Check the host policy before sending sensitive material.
- **Evidence:** first-party Meta Muse Code documentation; replace seed observations with local evidence via `/pitwall:distill`
- **Runtime reference:** [../references/model-prompting.md#muse-code](../references/model-prompting.md#muse-code)
- **Last distilled:** 2026-08-26 (seed)

<!-- MODEL-FACTS:muse-spark START (generated from docs/agents/model-facts/families/muse-spark; edit facts.json, not this block) -->
- **Models:** `muse-spark-1.2`, `muse-spark-1.3`, `muse-ember-1.1`, `muse-ember-1.0`, `muse-spark-open-816b-a42b`
- **Context:** `muse-spark-1.2`, `muse-spark-1.3`, `muse-spark-open-816b-a42b`: 1,048,576 tokens; `muse-ember-1.1`, `muse-ember-1.0`: 1,048,576 tokens, output 524,288.
- **Effort:** `muse-spark-1.2`, `muse-spark-1.3`: minimal, low, medium, high, xhigh; `muse-ember-1.1`, `muse-ember-1.0`: minimal, low, medium, high, xhigh, max (default max), cannot be disabled; `muse-spark-open-816b-a42b`: low, medium, high, xhigh (default xhigh).
- **Effort on other values:** `muse-spark-1.2`, `muse-spark-1.3`, `muse-ember-1.1`, `muse-ember-1.0`: other values are rejected.
- **Sampling:** `muse-spark-open-816b-a42b`: temperature 1.0, top_p 1.0.
- **Stated by harness (`muse-spark-1.3`):** Muse Code defaults to muse-spark-1.2; pass --model muse-spark-1.3 to reach the current model. Its max effort works on both tiers there.
- **Stated by vendor (`muse-ember-1.1`, `muse-ember-1.0`):** Use Ember 1.1 for bounded subagent tasks, tool calls and routing. Both Ember versions use Standard mode on Model API and are available through Muse Code.
- **Shown by artifact (`muse-spark-open-816b-a42b`):** For Spark Open use high or xhigh for coding, temperature 1.0 and top_p 1.0. Disable top_k. The default effort is xhigh.
- **Facts checked:** 2026-12-13. Sources: `docs/agents/model-facts/families/muse-spark/FACTS.md`.
<!-- MODEL-FACTS:muse-spark END -->
