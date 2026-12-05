# MCP server

`spd3303x-mcp` is a stdio [MCP](https://modelcontextprotocol.io) server. It
opens the supply for each tool call and releases it afterwards, so the CLI and
the front panel keep working between calls. Limits and connection come from the
environment; see [safety.md](safety.md) and the README's "Connecting" section.

## Install

Claude Code, available in every project:

```sh
claude mcp add spd3303x -s user \
  -e SPD3303X_SERIAL=<serial from `spd3303x devices`> \
  -e SPD3303X_MAX_VOLTS=12 -e SPD3303X_MAX_AMPS=1 \
  -- /path/to/spd3303x/.venv/bin/spd3303x-mcp
```

Use `SPD3303X_HOST=<address>` instead of `SPD3303X_SERIAL` to connect over LAN.
Restart Claude Code (or run `/mcp`) to load the server.

Claude Desktop (`claude_desktop_config.json`), then quit and reopen the app:

```json
{
  "mcpServers": {
    "spd3303x": {
      "command": "/path/to/spd3303x/.venv/bin/spd3303x-mcp",
      "env": { "SPD3303X_MAX_VOLTS": "12", "SPD3303X_MAX_AMPS": "1" }
    }
  }
}
```

A malformed or misspelled `SPD3303X_*` setting stops the server at startup. The
error goes to stderr, which the client shows as a failed server.

## Tools

| Tool | Arguments | Does | Annotation |
|---|---|---|---|
| `spd_identify` | none | Manufacturer, model, serial, firmware, and the connection (USB or LAN) | read-only |
| `spd_status` | none | Tracking mode; for CH1/CH2: output, CV/CC while on, setpoints, live V/A/W; CH3 note; limits in force | read-only |
| `spd_measure` | `channel` 1-2, `count` 1-600, `interval_s` 0-60, `include_readings` | Mean/min/max/stdev of volts, amps and watts. Blocks for at most 300 s and releases the supply between spaced readings | read-only |
| `spd_lan_status` | none | IP, mask, gateway, DHCP | read-only |
| `spd_set` | `channel` 1-2, `volts`, `amps` | Changes setpoints: validates both first, applies a lowered current first, reads back | destructive |
| `spd_output` | `channel` 1-3, `on` | Switches an output, after checking the limits; confirms it from the status register; sends OFF again if the switch-on cannot be confirmed | destructive |
| `spd_tracking` | `mode` | Independent / series / parallel; refused while CH1 or CH2 is on | destructive |
| `spd_save` | `slot` 1-5 | Stores the setpoints in memory, overwriting the slot | destructive |
| `spd_recall` | `slot` 1-5 | Loads setpoints and mode; refused while an output is on; warns about limits | destructive |
| `spd_all_off` | none | Switches CH1, CH2 and CH3 off; confirms CH1 and CH2 | not destructive |
| `spd_errors` | none | Drains the SCPI error queue | not destructive |

Tools that can power the load or overwrite stored settings carry
`destructiveHint`, so clients ask before running them unless you have allowed
them.

## How the server tells Claude to behave

The server's instructions tell Claude to:
- call `spd_status` before changing anything;
- confirm with the user what is wired to an output, and the voltage and current
  limit, before switching it on;
- set the current limit no higher than the load needs, and change setpoints
  before switching on, not after;
- treat milliamp-level current limits and readings as approximate;
- call `spd_all_off` when finished, or if anything looks wrong.

## Example session

1. `spd_status`: both outputs off, independent mode, limits 12 V / 1 A.
2. The user says a 5 V board, drawing about 150 mA, is on CH1.
3. `spd_set(channel=1, volts=5, amps=0.2)`, then `spd_output(channel=1, on=true)`.
4. `spd_measure(channel=1, count=10, interval_s=0.5)`: 5.00 V, 0.15 A, CV.
5. `spd_all_off()` when done.
