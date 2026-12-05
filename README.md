# spd3303x

Python driver, command-line tool and [MCP](https://modelcontextprotocol.io) server
for the **Siglent SPD3303X / SPD3303X-E** programmable bench power supply, over
**USB** (USBTMC, no VISA install needed) or its **LAN** port (raw SCPI on port 5025).
Use it to script the supply, or let Claude read and drive it directly.

- Talks USBTMC directly through libusb (bundled via `libusb-package`), so it works
  on macOS without NI-VISA or Homebrew. The MCP servers we found for this supply
  are LAN-only.
- Validates every setpoint before sending it and reads it back afterwards,
  because the supply never acknowledges commands and silently ignores
  out-of-range values.
- Confirms every CH1/CH2 output change from the status register, and re-checks
  the live setpoints (which the front panel can change) before switching an
  output on.
- Optional software voltage/current limits per channel, enforced on setpoints,
  on output-on, and on combined series/parallel output.
- Takes an exclusive cross-process lock, so the CLI and the MCP server can share
  one supply without interleaving commands.

Not affiliated with or endorsed by Siglent.

## Requirements

- A Siglent SPD3303X (tested: firmware 1.01.01.03.12R2 V6.3). The SPD3303X-E and
  SPD3303C use the same command set but have not been tried.
- Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pip).
- macOS, where it is tested. Linux should work for USB if your user can access
  the device (a udev rule for `f4ec:1430`).

## Install

```sh
git clone https://github.com/JC-000/spd3303x.git
cd spd3303x
uv sync --all-extras        # or: pip install -e '.[mcp]'
uv run spd3303x devices     # SPD3000  serial SPD3X...  bus 0 address 7
uv run spd3303x idn
```

The `mcp` extra is only needed for the MCP server.

## Connecting

Order of precedence: `--host` / `--serial` on the command line, then
`$SPD3303X_HOST` (LAN, `addr` or `addr:port`), then `$SPD3303X_SERIAL` (USB serial
number, from `spd3303x devices`), then the only SPD3000-series supply on USB.
`spd3303x devices` lists supplies without opening them.

## Limits

Unset limits default to the hardware maximums (32 V, 3.2 A per channel).

| Variable | Effect |
|---|---|
| `SPD3303X_MAX_VOLTS`, `SPD3303X_MAX_AMPS` | Limit both CH1 and CH2 |
| `SPD3303X_CH1_MAX_VOLTS`, `..._CH1_MAX_AMPS`, `..._CH2_...` | Per-channel limit; overrides the shared one |
| `SPD3303X_CH3_ENABLED=0` | Refuse to switch CH3 on |

A configured CH1 voltage limit also bounds the combined CH1+CH2 output in series
mode, and a CH1 current limit bounds the combined current in parallel mode.
CH3's level (2.5/3.3/5 V) is set by a front-panel switch and cannot be read
remotely, so it can only be allowed or refused as a whole.

These are host-side checks. They cannot stop someone turning the knobs.

## MCP server

Claude Code:

```sh
claude mcp add spd3303x -e SPD3303X_MAX_VOLTS=12 -- uv --directory /path/to/spd3303x run spd3303x-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "spd3303x": {
      "command": "uv",
      "args": ["--directory", "/path/to/spd3303x", "run", "spd3303x-mcp"],
      "env": { "SPD3303X_MAX_VOLTS": "12", "SPD3303X_MAX_AMPS": "1" }
    }
  }
}
```

| Tool | Does | Annotation |
|---|---|---|
| `spd_identify` | Model, serial, firmware, USB or LAN | read-only |
| `spd_status` | Tracking mode; per channel: output, CV/CC, setpoints, live V/A/W; limits | read-only |
| `spd_measure` | Repeated readings of one channel with mean/min/max/stdev | read-only |
| `spd_lan_status` | IP, mask, gateway, DHCP | read-only |
| `spd_set` | Voltage and/or current setpoint of CH1/CH2, checked and read back | destructive |
| `spd_output` | Switch CH1/CH2/CH3 on or off, confirmed (CH3 unconfirmable) | destructive |
| `spd_tracking` | Independent / series / parallel (outputs must be off) | destructive |
| `spd_save` | Store setpoints in memory 1-5 | destructive |
| `spd_recall` | Load memory 1-5 (outputs must be off; stay off) | changes settings |
| `spd_all_off` | Switch every output off | changes settings |
| `spd_errors` | Drain the SCPI error queue | changes settings |

The server opens the supply for each tool call and releases it afterwards.

## CLI

```sh
spd3303x status                    # everything, as JSON
spd3303x set 1 -v 3.3 -a 0.2       # CH1 setpoints, read back
spd3303x on 1 / off 1 / alloff
spd3303x measure 1 -n 20 -i 0.5    # statistics over 20 readings
spd3303x track series|parallel|independent
spd3303x save 2 / recall 2
spd3303x lan                       # IP / mask / gateway / DHCP
spd3303x err                       # drain the error queue
spd3303x raw 'SYST:STAT?'          # one SCPI line (CLI only, no checks)
```

## Protocol notes

Observed on an SPD3303X, firmware 1.01.01.03.12R2 V6.3:

Unless a note says otherwise, the observations below were made over USB.

- USB: VID `f4ec`, PID `1430`, product "SPD3000", one USBTMC-488 interface
  (FE/03/01), with only the bulk endpoints and no interrupt endpoint. String descriptors are padded with spaces
  and NUL bytes.
- An out-of-range setpoint (`CH1:VOLT 99`) is **silently ignored**: the previous
  value stays and nothing is logged in `SYST:ERR?`. Hence the client-side
  validation and readback.
- An unknown command logs `-113,Undefined header,...`. An unknown *query*
  (`OUTP:TRACK?`, `TIM:SET? CH1,1`) also logs `-113` but gets **no reply at all**,
  so it times out. The driver raises `NoReply` for that.
- `SYST:STAT?` bits 2-3 read `01` independent, `11` series, `10` parallel
  (`OUTP:TRACK 0/1/2`), as the programming guide says. There is no query for
  the tracking mode other than this.
- Over USB, setpoints read back correctly with no delay between commands, and
  queries run at several hundred per second. Siglent recommends 100 ms between
  commands, and others report dropped output-state changes on LAN without it
  ([EEVblog](https://www.eevblog.com/forum/testgear/spd3303x-e-scpi-interface-issues/)),
  so the driver still waits 100 ms after each write.
- `IP?` returns `0.0.0.0` with DHCP on when there is no Ethernet link or lease.
- The **LAN port only links at 10 Mb/s** (10baseT full duplex). It gets no link
  at all on switch ports that cannot run at 10 Mb/s, as many 2.5G/10G ports and
  some managed switches cannot, even when forced to 100 Mb/s. A computer's
  Ethernet port or an older 10/100 switch works. For a direct cable with no
  DHCP server, give it a link-local address over USB
  (`spd3303x raw "DHCP OFF"`, `raw "IP 169.254.100.10"`, `raw "MASK 255.255.0.0"`);
  the change applies at once, with no restart needed.
- Over **LAN** (raw socket, port 5025) the behaviour matches USB: several hundred
  queries a second, no missed output changes when toggling without a delay.
  An error-queue entry quotes the offending command *with its newline*
  (`-113,Undefined header,X\n\n`). Over USB that disappears into one message,
  but over TCP the extra empty line would be read as the next reply, so the
  TCP reader skips blank lines.
- `SYST:STAT?` bit 4 / bit 5 track the CH1 / CH2 output, and the change shows up
  within about 0.1 s of `OUTP`. Toggling CH1 twenty times with no delay between
  commands never missed a change over USB.
- Bit 0 / bit 1 flag CC on CH1 / CH2: checked on CH1 with a resistive load,
  where the flag set exactly when the load needed more than the current limit.
- **Low-current accuracy:** this was checked on CH1 over LAN, with a load measured at
  1973.4 Ω on an LCR meter, using the supply's voltage reading (good to a few mV) as
  the reference. The current reading has 1 mA resolution and read 5 mA at
  5.07 mA and 11 mA at 10.13 mA in CV. In **CC with a 5 mA limit the supply
  actually delivered 6.8 mA** (13.42 V across the load) while reporting 5.0 mA:
  the limit sat about 1.8 mA high, and the readback did not show it. CH2 with a
  2 kΩ load behaved the same (13.41 V, about 6.7 mA, read as 5.0 mA, at a 5 mA
  limit; its CV reading was about 1 mA high). At a few mA, treat the current
  limit and current reading as approximate.
- Under load in **parallel** mode, CH1 reports the combined current and CH2
  reads 0 A. In series mode each channel reads its own.
- In **series and parallel** mode, `OUTP CH1,...` switches both outputs, and
  `OUTP CH2,...` is refused with `-108,Parameter not allowed` and does nothing.
  The driver refuses CH2 in those modes and confirms both. CH2's setpoints
  follow CH1's. In parallel mode CH2 reports CC whenever it is on.
- **CH3** changes nothing in `SYST:STAT?` and has no query, so its state cannot be
  read back. `OUTP CH3,ON` / `OFF` do switch it: the front-panel CH3 indicator
  follows them.
- `*RCL 1` and `*RCL 5` log no error but left the setpoints unchanged in two
  tries; whether those slots were empty is unknown. `*SAV` has not been tried,
  since it overwrites a slot.

## Prior work

- [geissdoerfer/python-spd3303x](https://github.com/geissdoerfer/python-spd3303x):
  the established Python API (pyvisa/VXI-11, MIT).
- [4pplet/siglent-spd-mcp](https://github.com/4pplet/siglent-spd-mcp),
  [wannessels/siglent-spd-mcp](https://github.com/wannessels/siglent-spd-mcp):
  LAN-only MCP servers for the SPD series. 4pplet's safety layer (limits, readback,
  confirmed output-off) inspired the checks here.

## Tests

`uv run pytest` runs against a simulated supply; no hardware needed.

## License

MIT
