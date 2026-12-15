# Deferred findings

Open rows do not block closure. Record a finding once. Reconsider it at the indicated planning boundary, never automatically during current implementation.

| ID | Source | Finding | Next consideration | Status |
|---|---|---|---|---|
| F01 | R24 | The audit counted 180 changed source hashes. Refresh the count and review by affected route in a separate maintenance cycle. | Model maintenance | Open |
| F02 | R15 | GitHub reported 13 existing dependency alerts on the base branch during push. Triage exposure and fixes separately, starting with the critical alert. | Dependency security maintenance | Open |
| F03 | R24 | The installed OpenCode CLI rejects `--variant`, so every OpenCode route profile that pins an effort exits 1 with a usage error before any model call. Direct OpenCode shims without effort still work. Refresh the OpenCode effort rendering with fixtures in a harness maintenance cycle. | Harness maintenance | Closed in Release 4 by D31 (E23): Pitwall passes the effort as `provider/model#variant` when the installed OpenCode documents that form |

For a new row, add one sentence about impact and a proposed destination. If an individual item later proves necessary for a frozen gate, reference its admission in the [decision log](decisions.md). A necessary fix to one source does not admit the entire review. R16–R23 already have assigned releases and need no duplicate entries here.
