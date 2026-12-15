# OpenCode

`pitwall mcp install opencode` registers a `pitwall` MCP server launched over stdio. It
forwards four environment variables by reference, using OpenCode's own `{env:VAR}` syntax:
`RUNPOD_API_KEY`, `DATABASE_URL`, `REDIS_URL`, and `PITWALL_CONFIG_FILE`.

## User scope

User scope writes `$XDG_CONFIG_HOME/opencode/opencode.json`, or
`~/.config/opencode/opencode.json` when `XDG_CONFIG_HOME` is not set. Install:

```bash
uv run pitwall mcp install opencode --scope user
```

This adds the following entry to `opencode.json` under `mcp.pitwall`:

<!-- pitwall-mcp-install: opencode user -->
```json
{
  "mcp": {
    "pitwall": {
      "type": "local",
      "command": [
        "/path/to/pitwall",
        "mcp",
        "serve",
        "broker"
      ],
      "enabled": true,
      "environment": {
        "RUNPOD_API_KEY": "{env:RUNPOD_API_KEY}",
        "DATABASE_URL": "{env:DATABASE_URL}",
        "REDIS_URL": "{env:REDIS_URL}",
        "PITWALL_CONFIG_FILE": "{env:PITWALL_CONFIG_FILE}"
      }
    }
  }
}
```

Any other servers already in `opencode.json` are kept; the file is rewritten with 2-space
indentation. A backup of the previous file is written next to it as
`opencode.json.bak.<UTC timestamp>` before any change. On a fresh file, the
`$schema` field is set to `https://opencode.ai/config.json`.

Verify:

```bash
opencode mcp list
```

With the three registry variables exported, `opencode mcp list` shows `pitwall` as
`connected` (verified live 2026-09-11).

Uninstall:

```bash
uv run pitwall mcp uninstall opencode --scope user
```

This removes the `pitwall` and `pitwall-channel` entries from `opencode.json` and leaves every
other entry untouched. Install registers both: the broker server `pitwall` and a second stdio
server, `pitwall-channel` (`pitwall mcp serve channel`), at the same scope; see the
[orchestrator channel](orchestrator-channel.md#tier-1-the-mcp-server).

## Project scope

Project scope writes `<project-root>/opencode.json`. Install:

```bash
uv run pitwall mcp install opencode --scope project --project-root /path/to/project
```

This adds the same entry shown above to that file:

<!-- pitwall-mcp-install: opencode project -->
```json
{
  "mcp": {
    "pitwall": {
      "type": "local",
      "command": [
        "/path/to/pitwall",
        "mcp",
        "serve",
        "broker"
      ],
      "enabled": true,
      "environment": {
        "RUNPOD_API_KEY": "{env:RUNPOD_API_KEY}",
        "DATABASE_URL": "{env:DATABASE_URL}",
        "REDIS_URL": "{env:REDIS_URL}",
        "PITWALL_CONFIG_FILE": "{env:PITWALL_CONFIG_FILE}"
      }
    }
  }
}
```

Verify, run from this project:

```bash
opencode mcp list
```

Uninstall:

```bash
uv run pitwall mcp uninstall opencode --scope project --project-root /path/to/project
```

## If a foreign `pitwall` entry already exists

If `opencode.json` already has a `pitwall` server that this command did not write, install
refuses to touch it and exits with an error naming the file. Rerun with `--force` to
replace it.

## Private server per dispatch

`opencode run` attaches to the user's background service (`opencode serve --service`)
unless it is told otherwise, and a session there outlives the client that started it.
Ending the `opencode run` process of a dispatch that Pitwall stopped, timed out or killed
therefore left the model session running inside the service, still editing the workspace
after the run had been recorded as finished.

Every Pitwall dispatch now passes `--standalone` (`opencode-shim.sh`, `route-shim.sh` on an
opencode route, queue and workflow tasks) whenever the installed opencode lists the flag in
`opencode run --help`; v2.4.3 does (checked 2026-12-14). The run then gets a private server
that ends with its client, so a stop, timeout or kill ends the session. This holds for
restricted and unrestricted runs alike. Pitwall dispatches never fall back to the
background service: where the flag exists, a dispatch attaches to any other server only
through a flag the caller passed. The same single `run --help` probe supplies the
unrestricted permission flag, the run record's `arguments` list `--standalone`, and an
older opencode whose help does not list the flag gets the unchanged arguments.

To use a server of your own, name it with `--server URL` or `--attach`. Pitwall then adds
nothing and passes your flags through as given. An explicit `--standalone` is passed once.

```bash
opencode-shim.sh provider/model prompt.md                               # private server
opencode-shim.sh provider/model prompt.md --server http://127.0.0.1:4096 # your server
```
