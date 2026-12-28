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
To connect over LAN, add `-e SPD3303X_HOST=<address>`. With both set, each tool
call uses USB if that supply is plugged in and the LAN otherwise; with a host
alone, only the LAN. `SPD3303X_TRANSPORT` (`auto`, the default, `usb` or `lan`)
limits the choice; see [lan.md](lan.md#usb-and-lan-together).
Restart Claude Code (or run `/mcp`) to load the server. Do the same in every
open session after an update; see [Updating](../README.md#updating).

### Caps per project

With any client, the cap is the `SPD3303X_*` environment in that client's MCP
server configuration for this server, and only you change it. With no limit set
there, the limits are the hardware maximums (32 V / 3.2 A) and nothing asks.

Anything above the cap needs your approval at the time, through a prompt your
client shows (MCP elicitation, on protocol 2025-11-25 and 2026-07-28); see
[safety.md](safety.md#caps-per-project-and-approving-more). With a client that
cannot show it, the request is refused.

A required OCP (`SPD3303X_MAX_OCP`, or per channel `SPD3303X_CH1_MAX_OCP` and
`SPD3303X_CH2_MAX_OCP`) covers CH1 and CH2 only. To lock CH3, set
`SPD3303X_CH3_ENABLED=0`.

**In Claude Code:** in a project that needs a different cap, add a server with
the **same name** at local scope. Run this from the project's directory. Claude
Code uses a local server ahead of a user one with the same name, and keeps local
settings in your own config, not in the project's repo:

```sh
cd ~/projects/car-radio
claude mcp add spd3303x -s local \
  -e SPD3303X_SERIAL=<serial> \
  -e SPD3303X_MAX_VOLTS=14.4 -e SPD3303X_MAX_AMPS=3 \
  -- "$(command -v spd3303x-mcp)"
```

Add `-e SPD3303X_MAX_OCP=1.5` (or per channel, `SPD3303X_CH1_MAX_OCP`) to
require over-current protection at or below that before CH1 or CH2 is switched
on.

The local entry replaces the user-scope one entirely; their `-e` settings are
not combined. So give it every `SPD3303X_*` setting the project needs, including
the serial and host, an OCP requirement and `SPD3303X_CH3_ENABLED=0`. To change a
local entry that already exists, remove it first with
`claude mcp remove spd3303x -s local`, then add it again. Then reconnect with
`/mcp`. `claude mcp list`, run from the project's directory, shows which server
applies. Expect a warning about the name collision: the two entries differ on
purpose.

**In Claude Desktop** (not tried) there is one configuration for everything, so
one cap, set in `claude_desktop_config.json`. Use the full path that
`command -v spd3303x-mcp` prints, then quit and reopen the app:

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

A malformed, empty or misspelled `SPD3303X_*` limit setting stops the server at
startup, and so does a `SPD3303X_TRANSPORT` other than `auto`, `usb` or `lan`,
or `lan` with no `SPD3303X_HOST`. The error goes to stderr, which the client shows as a failed server.

## Tools

| Tool | Arguments | Does | Annotation |
|---|---|---|---|
| `spd_identify` | none | Manufacturer, model, serial, firmware and hardware version, `connection` (`usb:<serial>` or `tcp:<host>:<port>`) and `selected_by`: `explicit host`, `explicit usb`, `explicit lan`, `auto: usb`, `auto: lan (not on USB)`, `auto: lan (no serial set)` or `auto: usb (no host set)` | read-only |
| `spd_firmware_check` | none | Compares the firmware with Siglent's download page; reads the web, installs nothing ([firmware.md](firmware.md)) | read-only, open-world |
| `spd_status` | none | `link` (`connection` and `selected_by`, as for `spd_identify`), tracking mode, selected channel; for CH1/CH2: output, CV/CC while on, setpoints, live V/A/W, OCP setting, timer state, waveform display; `ocp_message` after an OCP trip; CH3 note; `cap`, approved `overrides` and the effective `limits`. A value that cannot be read is null and listed under `errors`; after two unanswered reads in a row, or once the supply cannot be reached, the rest are not read. Only the status register is essential: if it cannot be read, that is an error | read-only |
| `spd_measure` | `channel` 1-2, `count` 1-600, `interval_s` 0-60, `include_readings` | Mean/min/max/stdev of volts, amps and watts, with `output` (true/false) and `mode` (CV/CC, null when off), both null if the status could not be read; a `note` when the output is off, or on in parallel mode, where the CV/CC flag is not reliable. Blocks for at most 300 s and releases the supply between spaced readings | read-only |
| `spd_lan_status` | none | IP, mask, gateway, DHCP. An error if the supply answers none of the queries | read-only |
| `spd_timer_get` | `channel` 1-2 | The five timer steps (volts, amps, seconds) and whether the timer is off, running or paused | read-only |
| `spd_ocp` | `channel` 1-2, `amps` 0.001-3.5 | Sets over-current protection, read back; 3.5 A turns it off. Above a required level while the output is on, asks you (in parallel mode CH1's must meet both channels' requirements). If only the output state cannot be read afterwards, `output` is null with a warning | destructive, idempotent |
| `spd_timer_set` | `channel`, `step` 1-5, `volts`, `amps`, `seconds` 0-10000 | Stores one timer step, checked against the cap (above it asks you, for this store only) and read back. Older entries in the error queue are reported separately, as `earlier_errors` | destructive, idempotent |
| `spd_timer` | `channel` 1-2, `on` | `on` true starts the program (switches the output on; every step checked, above the cap asks you). False stops it: timer and output OFF, read back; also stops a running `spd_ramp` on the channel | destructive, not idempotent |
| `spd_display` | `channel` 1-2, `waveform`, `select` | The supply's own waveform graph on/off; which channel the knob acts on | not destructive |
| `spd_lan_config` | `dhcp`, `ip`, `mask`, `gateway` | Changes LAN settings; over USB only. A part-way failure lists what was already applied | destructive, idempotent |
| `spd_set` | `channel` 1-2, `volts`, `amps` | Changes setpoints: validates both first (above the cap it asks you), applies a lowered current first, reads back. Per channel: in series mode the output gets twice `volts`, and at most 30 V per channel. If only the output state cannot be read afterwards, `output` is null with a warning | destructive, idempotent |
| `spd_output` | `channel` 1-3, `on`, `expect_volts`, `expect_amps` | Switches an output, after checking the limits (above the cap it asks you) and, if given, that the live setpoints are the expected ones; confirms CH1/CH2 from the status register; sends OFF again if the switch-on cannot be confirmed; reports the setpoints in force. With `on` false it also stops a running `spd_ramp` on the channel, and `expect_*` are ignored (the reply says so) | destructive, not idempotent |
| `spd_ramp` | `channel` 1-2, `volts`, `amps`, `seconds` 2-60, `abort_amps`, `steps` 2-200 | Soft start: switches on at 0 V and raises the voltage in steps, measuring each; stops and switches off on `abort_amps`, a sustained current limit or an OCP trip; returns the step log, with `warning` if in current limit at the last step and `note` if `abort_amps` could not apply. Refused while "Over current protect!" shows; stops if still running 10 s after its planned end. No progress is reported while it runs | destructive, not idempotent |
| `spd_tracking` | `mode` | Independent / series / parallel; refused while CH1 or CH2 is on or a timer is paused; ends any approvals (`overrides` reads "cleared" when there were any) | destructive, idempotent |
| `spd_save` | `slot` 1-5 | Stores setpoints, OCP, timer steps and the mode in memory, overwriting the slot. The supply does not acknowledge it, so the reply says the save is unconfirmed | destructive, idempotent |
| `spd_recall` | `slot` 1-5 | Loads setpoints, OCP, timer steps and the mode; refused while an output is on or a timer is paused; says when nothing changed; warns about limits. If it fails after it was sent, CH1 and CH2 are switched off and CH3 is left alone, and the error says whether they were confirmed off; if an output reads on after the recall, everything is switched off, CH3 included. A failure after sending, or a mode change, ends approvals | destructive, idempotent |
| `spd_all_off` | none | Switches CH1, CH2 and CH3 off; stops timer programs; confirms CH1 and CH2; ends any approvals, cancels open prompts and waiting requests, and stops a running soft start ([safety.md](safety.md#concurrency)) | not destructive |
| `spd_errors` | none | Drains the SCPI error queue | not destructive |

Tools that can power the load or overwrite stored settings carry
`destructiveHint`, so clients ask before running them unless you have allowed
them.

Numeric arguments have ranges in the tool schemas and refuse `true`/`false`.
(`expect_volts` and `expect_amps` of `spd_output` are the exception: their range
is checked only when switching on, so that they can never get in the way of a
switch-off.) A call with an argument the tool does not have is refused and
nothing is sent to the supply: `expected_volts` instead of `expect_volts`, for
example, returns an error that names it and lists the valid arguments.

The switch-offs (`spd_all_off`, and `spd_output` or `spd_timer` with `on` false)
wait up to 90 s for a busy supply, and other calls 20 s, for each of the two
locks (the server's own, then the lock file). If a switch-off fails because the
supply is busy or in use by another process, call it again.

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
- call `spd_all_off` when finished, or if anything looks wrong;
- use `spd_all_off`, or a switch-off of the ramp's channel, to stop a running
  soft start.

## Example session

The project's cap is 12 V / 1 A, and the user has said a 5 V board drawing about
150 mA is on CH1.

1. `spd_status`: both outputs off, independent mode.
2. `spd_set(channel=1, volts=5, amps=0.2)`, then
   `spd_output(channel=1, on=true, expect_volts=5, expect_amps=0.2)`.
3. `spd_measure(channel=1, count=10, interval_s=0.5)` replies, shortened:
   `{"channel": "CH1", "summary": {"count": 10, "volts": {"mean": 5.0, ...},
   "amps": {"mean": 0.15, ...}, ...}, "output": true, "mode": "CV"}`.
4. The second test is another load, at 13.8 V. First `spd_all_off()`. The user
   disconnects the 5 V board, connects the second load and says so, with the
   current it draws.
5. `spd_set(channel=1, volts=13.8)` makes Claude Code ask the user: "CH1 voltage
   13.8 V is above the limit of 12 V … Allow it?" The user allows it, and the
   setpoint is applied with the output still off. The 0.2 A limit still suits
   the second load, so only the voltage changes.
6. `spd_output(channel=1, on=true, expect_volts=13.8, expect_amps=0.2)`.
7. `spd_all_off()` when done. The approval ends, and the cap is 12 V again.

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
