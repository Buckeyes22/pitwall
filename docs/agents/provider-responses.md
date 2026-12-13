# Provider response evidence

A child can exit successfully after returning an error, an unfinished turn or no answer.
Pitwall checks the terminal response separately from the exit code and token counts. For
example, the Qwen fixture reports success and zero token usage while returning a bracketed
API error. That run retains the diagnostic and records `provider-error` with no answer digest.

## Offline adapter matrix

[Response tests](../../tests/agents/test_response.py) cover all fifteen adapters. The JSON
and usage-file rows use the [existing usage fixtures](../../tests/agents/fixtures/harness_usage/)
plus synthetic controls. Text rows use synthetic controls. These are offline parser tests.
They establish neither current vendor availability nor a live account or host handshake.
The channel column indicates whether Pitwall can register the child MCP channel.

| Harness | Terminal evidence | Model evidence when present | Usage | Channel |
| --- | --- | --- | --- | --- |
| agy | JSON response and status | model | JSON | Yes |
| claude | Last result in array | model or single modelUsage key | JSON | Yes |
| cline | Text | Unknown | Unknown | Yes |
| codex | Agent message and turn.completed | Stream metadata | JSONL | Yes |
| dsh | Text | Unknown | Unknown | No |
| goose | Text | Unknown | Unknown | Yes |
| grok | JSON text and stop reason | model or single modelUsage key | JSON | Yes |
| hermes | Text and optional completion report | Report provider and model | Usage file | Yes |
| kimi | Text | Unknown | Unknown | Yes |
| mcode | Successful exec result and output | Model providerId and modelId | JSON | Yes |
| muse | Text | Unknown | Unknown | Yes |
| opencode | Text part and step_finish | Event or finish part | JSONL | Yes |
| pi | Assistant text and agent_end | Assistant provider and model | JSONL | No |
| qwen | Last result in array, checked for API errors | model | JSON | Yes |
| zcode | Text | Unknown | Unknown | Yes |

Claude Code, Codex and Copilot CLI can host the [orchestrator channel](orchestrator-channel.md).
Copilot CLI is a host only. A configured entry still requires a successful local tool-list
handshake before managed dispatch.

## Reading a result

- A nonblank plain answer is supported across the matrix. A warning may precede a valid
  response. An error after partial text takes precedence. Protocols without structured
  output have no independent positive completion or model signal.
- A structured response needs a recognized terminal record and a matching rendered
  answer. A truncated stream cannot pass. A completed quiet turn can supply `empty`
  for a file-change task pending separate proof. It cannot satisfy an answer request.
- The private run directory retains raw structured output in `harness-output.jsonl`,
  rendered output or diagnostic fallback in `stdout.log`, and the optional Hermes
  report in `harness-usage.json`. See [run records](run-records.md). A fallback copy
  of an unparsed envelope has no answer digest.
- Identity comes from provider output. An absent observation remains `unknown`.
  A strict request requires `match`. The observed ID is preserved even when a known
  Claude alias resolves to it. Provider prefixes and snapshot suffixes remain significant.
  MiniMax's requested variant selects behavior within a model. It is excluded from model
  ID comparison. See [response inspection](../../src/pitwall/agents/response.py).
