# MCP server

`spd3303x-mcp` is a stdio [MCP](https://modelcontextprotocol.io) server. It
opens the supply for each tool call and releases it afterwards, so the CLI and
the front panel keep working between calls. Limits and connection come from the
environment; see [safety.md](safety.md) and the README's "Connecting" section.

## Install

Claude Code: one global install with a low default cap, used by every project
that has no cap of its own:

```sh
claude mcp add spd3303x -s user \
  -e SPD3303X_SERIAL=<serial from `spd3303x devices`> \
  -e SPD3303X_MAX_VOLTS=5 -e SPD3303X_MAX_AMPS=0.5 \
  -- "$(command -v spd3303x-mcp)"
```

`command -v spd3303x-mcp` finds the server after `uv tool install` (see the
README). From a clone, use `/path/to/spd3303x/.venv/bin/spd3303x-mcp`.
Use `SPD3303X_HOST=<address>` instead of `SPD3303X_SERIAL` to connect over LAN.
Restart Claude Code (or run `/mcp`) to load the server. Do the same in every
open session after an update; see [Updating](../README.md#updating).

### Caps per project

In a project that needs a different cap, add a server with the **same name** at
local scope. Run this from the project's directory. Claude Code uses a local
server ahead of a user one with the same name, and keeps local settings in
your own config, not in the project's repo:

```sh
cd ~/projects/car-radio
claude mcp add spd3303x -s local \
  -e SPD3303X_SERIAL=<serial> \
  -e SPD3303X_MAX_VOLTS=14.4 -e SPD3303X_MAX_AMPS=3 \
  -- "$(command -v spd3303x-mcp)"
```

Add `-e SPD3303X_MAX_OCP=3.3` (or per channel, `SPD3303X_CH1_MAX_OCP`) to
require over-current protection at or below that before any switch-on.

The local entry replaces the user-scope one; their `-e` settings are not
combined. So give it every `SPD3303X_*` setting the project needs, including the
serial or host, an OCP requirement and `SPD3303X_CH3_ENABLED=0`. To change a
local entry that already exists, remove it first with
`claude mcp remove spd3303x -s local`, then add it again.

Anything above the cap needs your approval at the time, through a prompt your
client shows (MCP elicitation, on protocol 2025-11-25 and 2026-07-28); see
[safety.md](safety.md#caps-per-project-and-approving-more). With a client that
cannot show it, the request is refused, and running the command above yourself,
then reconnecting with `/mcp`, is the way to raise the cap. `claude mcp list`,
run from the project's directory, shows which server applies. Expect a warning
about the name collision: the two entries differ on purpose.

Claude Desktop (`claude_desktop_config.json`, with the full path that
`command -v spd3303x-mcp` prints), then quit and reopen the app:

```json
{
  "mcpServers": {
    "spd3303x": {
      "command": "/Users/you/.local/bin/spd3303x-mcp",
      "env": { "SPD3303X_MAX_VOLTS": "5", "SPD3303X_MAX_AMPS": "0.5" }
    }
  }
}
```

A malformed or misspelled `SPD3303X_*` setting stops the server at startup. The
error goes to stderr, which the client shows as a failed server.

## Tools

| Tool | Arguments | Does | Annotation |
|---|---|---|---|
| `spd_identify` | none | Manufacturer, model, serial, firmware and hardware version, and the connection (USB or LAN) | read-only |
| `spd_firmware_check` | none | Compares the firmware with Siglent's download page; reads the web, installs nothing ([firmware.md](firmware.md)) | read-only, open-world |
| `spd_status` | none | Tracking mode, selected channel; for CH1/CH2: output, CV/CC while on, setpoints, live V/A/W, OCP setting, timer state, waveform display; `ocp_message` after an OCP trip; CH3 note; `cap`, approved `overrides` and the effective `limits` | read-only |
| `spd_measure` | `channel` 1-2, `count` 1-600, `interval_s` 0-60, `include_readings` | Mean/min/max/stdev of volts, amps and watts. Blocks for at most 300 s and releases the supply between spaced readings | read-only |
| `spd_lan_status` | none | IP, mask, gateway, DHCP | read-only |
| `spd_timer_get` | `channel` 1-2 | The five timer steps (volts, amps, seconds) and whether the timer is off, running or paused | read-only |
| `spd_ocp` | `channel` 1-2, `amps` 0.001-3.5 | Sets over-current protection, read back; 3.5 A turns it off. Above a required level while the output is on, asks you (in parallel mode CH1's must meet both channels' requirements) | not destructive |
| `spd_timer_set` | `channel`, `step` 1-5, `volts`, `amps`, `seconds` 0-10000 | Stores one timer step, checked against the cap (above it asks you, for this store only) and read back | destructive |
| `spd_timer` | `channel` 1-2, `on` | Starts the program (switches the output on; every step checked, above the cap asks you) or stops it | destructive |
| `spd_display` | `channel` 1-2, `waveform`, `select` | The supply's own waveform graph on/off; which channel the knob acts on | not destructive |
| `spd_lan_config` | `dhcp`, `ip`, `mask`, `gateway` | Changes LAN settings; over USB only | destructive |
| `spd_set` | `channel` 1-2, `volts`, `amps` | Changes setpoints: validates both first (above the cap it asks you), applies a lowered current first, reads back. Per channel: in series mode the output gets twice `volts` | destructive |
| `spd_output` | `channel` 1-3, `on`, `expect_volts`, `expect_amps` | Switches an output, after checking the limits (above the cap it asks you) and, if given, that the live setpoints are the expected ones; confirms it from the status register; sends OFF again if the switch-on cannot be confirmed; reports the setpoints in force | destructive |
| `spd_ramp` | `channel` 1-2, `volts`, `amps`, `seconds` 1-60, `abort_amps`, `steps` | Soft start: switches on at 0 V and raises the voltage in steps, measuring each; stops and switches off on `abort_amps`, a sustained current limit or an OCP trip; returns the step log. Refused while "Over current protect!" shows; stops if more than 10 s behind | destructive |
| `spd_tracking` | `mode` | Independent / series / parallel; refused while CH1 or CH2 is on or a timer is paused; ends any approvals | destructive |
| `spd_save` | `slot` 1-5 | Stores setpoints, OCP, timer steps and the mode in memory, overwriting the slot | destructive |
| `spd_recall` | `slot` 1-5 | Loads setpoints, OCP, timer steps and the mode; refused while an output is on; warns about limits; a mode change ends approvals | destructive |
| `spd_all_off` | none | Switches CH1, CH2 and CH3 off; stops timer programs; confirms CH1 and CH2; ends any approvals and cancels open prompts | not destructive |
| `spd_errors` | none | Drains the SCPI error queue | not destructive |

Tools that can power the load or overwrite stored settings carry
`destructiveHint`, so clients ask before running them unless you have allowed
them.

## How the server tells Claude to behave

The server's instructions tell Claude to:
- call `spd_status` before changing anything;
- confirm with the user what is wired to an output, and the voltage and current
  limit, before switching it on, and pass those values as `expect_volts` /
  `expect_amps` so the switch-on is refused if the supply is set differently;
- if the user declines an approval prompt, report what was refused and not
  look for a way around it, and not use the CLI or the driver from a shell to
  change setpoints or switch outputs (the CLI also refuses that under Claude
  Code; see [safety.md](safety.md#caps-per-project-and-approving-more));
- set the current limit no higher than the load needs, and change setpoints
  before switching on, not after;
- treat milliamp-level current limits and readings as approximate;
- suggest over-current protection for fragile loads, and after a trip ask the
  user to press one front-panel arrow key to clear the message;
- use `spd_ramp` for the first power-up of old or unknown equipment, or loads
  with large capacitors;
- treat starting a timer program like switching the output on, and remember
  that switching an output off only pauses its program;
- call `spd_all_off` when finished, or if anything looks wrong.

## Example session

The project's cap is 12 V / 1 A, and the user has said a 5 V board drawing about
150 mA is on CH1.

1. `spd_status`: both outputs off, independent mode.
2. `spd_set(channel=1, volts=5, amps=0.2)`, then
   `spd_output(channel=1, on=true, expect_volts=5, expect_amps=0.2)`.
3. `spd_measure(channel=1, count=10, interval_s=0.5)`: 5.00 V, 0.15 A, CV.
4. The board needs 13.8 V for a second test. `spd_set(channel=1, volts=13.8)`
   makes Claude Code ask the user: "CH1 voltage 13.8 V is above the limit of
   12 V … Allow it?" The user allows it, and the setpoint is applied.
5. `spd_all_off()` when done. The approval ends, and the cap is 12 V again.

### First power-up of unknown equipment

Based on a real first power-up: a car tape deck with no service manual, on CH1.
The project's cap is 14.4 V / 3 A. The user has said how the deck is wired.

1. `spd_status`: outputs off, independent mode. Note the setpoints and OCP
   setting, to put back afterwards.
2. `spd_ocp(channel=1, amps=0.4)`: a cutoff in the supply itself, above any
   current limit used below.
3. `spd_ramp(channel=1, volts=13.2, amps=0.05, seconds=33)`: 0.4 V per second
   with a 50 mA limit. A short or a reversed part would hold the channel in
   current limit and stop the ramp. The deck drew 2 mA at 13.2 V: standby.
4. The user inserts a tape and the voltage collapses. The motor needs more than
   50 mA, so the supply holds the current and lets the voltage fall. That is
   the limit working, not a fault in the supply.
5. The user asks for more: `spd_set(channel=1, amps=0.3)`, still below the OCP
   setting. The deck runs. To go above 0.4 A, raise OCP first, or it trips.
6. `spd_all_off()`, then put back the setpoints and OCP setting from step 1.

The ramp only watches the current while the voltage rises. Afterwards the
current limit and OCP protect the load, so raise them in small steps.
