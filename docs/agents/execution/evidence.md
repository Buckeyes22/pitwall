# Release 1 evidence

## B00 · Historical baseline

The December audit covered public main at `fdbb3a4c63600f08da66a079a533c96707041879` and the October build labeled `2b29c467`. The [baseline CI run](https://github.com/Buckeyes22/pitwall/actions/runs/49082837320) passed. The audit's 202 focused tests and 132 subtests passed. Separate synthetic probes found the behaviors below. These observations predate remediation. They close no package and make no claim about real provider failure rates.

| Case | Baseline observation | Required control or contrast | Package |
|---|---|---|---|
| B01 | 14 of 15 fake harnesses returned success with no answer. | OpenCode refused. Check all 15 and preserve valid silent writes with proof. | R06 |
| B02 | Empty stdout unlocked the next workflow task. | A failing verifier stopped it. A no-op verifier must not manufacture an answer. | R07 |
| B03 | A read-labeled attempt wrote a marker, failed and exposed the marker to the replacement. | The shared write control stopped. Clean isolated replay must remain possible. | R04 |
| B04 | A quoted rate-limit diagnostic caused failover and a rest on the next invocation. | Neutral text caused no rest. A real provider limit still needs one. | R03 |
| B05 | A reported model mismatch was stored as the requested model. | Distinguish match, mismatch and no report. | R06 |
| B06 | Ledger append failure still produced a receipt with no warning. | Repair twice, retain one logical event and do not dispatch again. | R09 |
| B07 | Groups broke a plain route on the old CLI. Both builds printed the same version. | Removing the table restored the old parser. Check upgrade and rollback. | R02, R13 |
| B08 | The existing stop contract can classify a cooperative zero exit as succeeded. | Distinguish stop acknowledgment, process cleanup and completed work. | R08 |

## Evidence entry format

Use a heading such as `## E01 · R01` for each proof or blocker. For each ID record owner, date, base and candidate commits, worktree, target, exclusions, fixture and positive control, exact command, before and after verdicts, test counts, review disposition, unresolved gate, next action and proof link. Use public-safe references. Keep logs and machine paths local. Record pre-existing failures separately. For deployment include the target build identity, sanitized smoke results and rollback proof.

For R24 coverage, attach the 15-adapter matrix to R06, host enforcement matrix to R11 and release-specific regression summary to R15. Cite existing results once. For each release checklist item, provide a link or an evidence ID before marking it complete.
