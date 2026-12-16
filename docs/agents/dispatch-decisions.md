# Decide whether to use a dispatch

For a new run, use its dispatch UUID to inspect the recorded decision.

```sh
pitwall agents runs show "$id" --decision
```

A zero exit describes the wrapper. It cannot tell you whether the child
answered, changed a file or stopped on request. The wrapper records
`completion.json` after flushing its output. Missing completion proof on an
otherwise successful new run leaves it `awaiting-review`. If your capture
lacks the final sentinel, reconcile the run before using output or retrying.
Older records may establish only `recorded`. Check the [decision reader](../../src/pitwall/agents/result.py)
and [wrapper fixtures](../../tests/agents/test_response_dispatch.py).

For an answer, `usable` means the output passed the response checks without
an independent verifier. `verified` adds evidence for the configured checks.
Read what they checked. A passing command cannot establish facts it never
tested. Keep a `verification-failed` or `needs-verification` result out of
downstream work. The [workflow scheduler](../../src/pitwall/agents/scheduler.py)
records the checks and validates accepted artifacts again on resume.

## Four offline examples

These cases use disposable repositories and fake harnesses. The workflow
fragments are task definitions. The fixture supplies the route and prompt.
Running a real workflow can contact a provider.

### Verified answer

```json
{"mode": "read", "verify": [["/bin/true"]]}
```

The child prints `answer`. The verifier exits zero, so the decision is
`verified` and the dependent task can run. Here `/bin/true` exercises only
the control flow. Replace it with a check relevant to the claim. An empty
answer fails even with this command. Without the command the same valid
answer is `usable`. See the [answer fixture](../../tests/agents/test_task_acceptance.py).

### Verified silent change

```json
{"mode": "write", "workspace": "isolated", "expect": "change", "verify": [["/bin/sh", "-c", "test -s proof"]]}
```

The child writes `yes` to a new file named `proof` and prints nothing.
The captured change and passing size check establish `verified`. An empty
patch or missing check cannot establish this outcome. Inspect the diff
before integration. See the [silent change fixture](../../tests/agents/test_task_acceptance.py).

### Refused unsafe handoff

```sh
route-shim.sh cheap-read prompt.md --routing-workspace=shared
```

The [group fixture](../../tests/agents/test_route_groups.py) configures
`cheap-read` with members `a` then `b`. Member `a` reports quota exhaustion
and exits 1. Only `a` runs. The [group resolver](../../src/pitwall/agents/profiles_resolve.py)
cannot establish safe replay in a shared workspace, even for a read task.
Check for side effects before deciding what to do next. A read label does
not restrict file access.

### Stopped run

```sh
pitwall agents runs stop "$id" --grace 30
pitwall agents runs show "$id" --decision
```

The [steering fixture](../../tests/agents/test_channel_steer_integration.py)
has the child acknowledge the stop, print `stopping` and exit zero. The
[dispatcher](../../src/pitwall/agents/dispatch.py) preserves the stop.
The decision is `stopped`. Keep the run for inspection if termination or
external effects remain uncertain.

## Choosing the next route

- [Group order](routes.md#route-groups) comes from configured members.
  A recorded cooldown moves a resting account or endpoint later in the group order.
  Direct dispatch reports the cooldown and continues through preflight.
  A skip and a failed attempt are different events. Inspect the group's
  selected artifact, never the last line printed by a member. See the
  [cooldown checks](../../tests/agents/test_dispatch_rests.py).
- [Provider evidence](provider-responses.md) distinguishes the requested
  model from the reported model. No observation means `unknown`. Use
  `--routing-strict-identity` when a match is required. A reported name is
  self-reported evidence. Capability cards and rankings are recommendations.
  Review observations and distill them manually. Dispatches do not retrain
  the rankings or reorder a configured group.
- Check [host enforcement](host-enforcement.md) before relying on hooks.
  [Host tests](../../tests/agents/test_host_enforcement.py) exercise the
  shipped controls and separate registration from a local handshake. Only
  an actual ask, reply and terminal response demonstrate delivery for a
  given setup.
