# spd3303x

Python driver, command-line tool and [MCP](https://modelcontextprotocol.io) server
for the **Siglent SPD3303X** programmable bench power supply, over **USB**
(USBTMC, no VISA install needed) or its **LAN** port (SCPI on TCP 5025). Use it
to script the supply, or to let Claude read and drive it.

- **USB without VISA.** It talks USBTMC through libusb, bundled by
  `libusb-package`, so it works on macOS with nothing else installed. The
  other MCP servers for this supply that we know of are LAN-only.
- **Checked changes.** The supply never acknowledges a command and silently
  ignores out-of-range values. So every setpoint is validated before it is sent
  and read back afterwards, and every CH1/CH2 output change is confirmed from
  the status register. A switch-on that cannot be confirmed is switched off
  again.
- **Caps per project, raised only by you.** Software limits per channel also
  cover series and parallel mode, where CH2 follows CH1. Through the MCP
  server, anything above a project's cap prompts *you* for approval (MCP
  elicitation, which Claude cannot answer). An approval lasts until the
  outputs have been on and are all off again, or `spd_all_off`, among other
  things (for CH3 it covers one switch-on). Under Claude Code the CLI refuses
  commands that could go around the cap. See [docs/safety.md](docs/safety.md), including what this
  cannot enforce.
- **Firmware quirks handled**, all found on real hardware:
  - Unknown queries get no reply at all.
  - Error replies end in an extra blank line over TCP.
  - CH2 cannot be switched on its own in series or parallel mode.
  - CH3 cannot be read back.

  The details are in [docs/protocol-notes.md](docs/protocol-notes.md).
- **Everything the supply does remotely**, including over-current protection (a
  cutoff in the supply itself, which works even if the computer fails; the
  function is in Siglent's Quick Start, only its remote command is
  undocumented) and timer programs, whose steps are checked against the cap like
  any setpoint. A project can require over-current protection before CH1 or CH2
  is switched on. CH3 is not covered; lock it with `SPD3303X_CH3_ENABLED=0`.
- **Soft start** for old or unknown equipment: the voltage rises in steps
  while the current is watched, and the output switches off if it runs away.
- **USB or LAN, chosen per command** when both are configured: USB if the
  supply is plugged in, else its LAN address.
- **One lock** across USB and LAN, so the CLI and the MCP server can share the
  supply without interleaving commands.

Not affiliated with or endorsed by Siglent.

> **This software switches real power.** Its limits and checks run on the
> computer, not in the supply: they cannot stop someone turning the knobs,
> and they are no substitute for a fuse or for checking what is wired to an
> output. The supply's own over-current protection is the cutoff that works
> even if the computer fails. Read [docs/safety.md](docs/safety.md) before
> you connect anything you care about. Provided as is, without warranty
> (see [LICENSE](LICENSE)).

## Requirements

- A Siglent SPD3303X. Tested with firmware 1.01.01.03.12R2 V6.3. The
  SPD3303X-E is covered by the same programming guide but is untested here, and
  its setting resolution may differ.
- Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pip).
- macOS, where it is tested. Linux should work but has not been tried; see
  below. Windows is not supported (the lock uses `fcntl`); WSL has not been tried.

## Install

As commands on your `PATH` (`spd3303x` and `spd3303x-mcp`, in `~/.local/bin`):

```sh
uv tool install 'siglent-spd3303x[mcp] @ git+https://github.com/JC-000/spd3303x'
spd3303x devices            # lists supplies on USB without opening them
spd3303x status
```

Or from a clone, to work on it:

```sh
git clone https://github.com/JC-000/spd3303x.git
cd spd3303x
uv sync --all-extras        # or: pip install -e '.[mcp]'
uv run spd3303x status
```

The `mcp` extra is only needed for the MCP server. Without it, `spd3303x-mcp`
prints one line naming the module it could not import, says that it needs the
extra, and exits with status 1.

### Updating

```sh
uv tool upgrade siglent-spd3303x     # installed with uv tool install
git pull && uv sync --all-extras     # from a clone, in its directory
```

`uv tool upgrade` fetches the latest commit even if the version number is the
same. Switch the outputs off first (`spd3303x alloff`), then restart every open
Claude Code session, or reconnect the server with `/mcp` in each: a running MCP
server keeps the old code, including its old safety checks, until it restarts.
Your caps and other `SPD3303X_*` settings are kept in the client's
configuration, so they do not change.

### Linux

Your user needs access to the USB device `f4ec:1430`. A udev rule such as
`/etc/udev/rules.d/70-spd3303x.rules` gives it to whoever is logged in:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="f4ec", ATTR{idProduct}=="1430", TAG+="uaccess"
```

Then run `sudo udevadm control --reload` and replug the supply. The kernel's
`usbtmc` driver claims the supply too. The driver detaches it when opening the
supply, and it comes back when you replug. Reports of how this goes are welcome.

## Connecting

With nothing set, the only SPD3000-series supply on USB is used.

| Variable | Flag | Meaning |
|---|---|---|
| `SPD3303X_HOST` | `--host` | LAN address: `addr`, `addr:port` or `[v6addr]:port` |
| `SPD3303X_SERIAL` | `--serial` | The supply's serial number, from `spd3303x devices` |
| `SPD3303X_TRANSPORT` | `--transport` | `auto` (default), `usb` or `lan` |

- `usb`: USB only; `SPD3303X_HOST` is ignored.
- `lan`: LAN only, at the host, which must be set.
- `auto` with no host: USB. With a host and no serial: LAN.
- `auto` with **both a host and a serial**: USB if the supply with that serial is
  listed on USB, else LAN. The choice is made again for every command and every
  MCP tool call, so you can plug or unplug the USB cable between them.

On the command line, `--host` alone means LAN and `--serial` alone means USB,
whatever the variables say. `--host` with `--serial`, or `--transport`, follows
the rules above, with the flags in place of the variables. Two differences:
`--transport usb` with `--host` is a usage error, and `--host` with `--serial`
selects as `auto` does even if `SPD3303X_TRANSPORT=usb` is set. Over LAN, what
answers must identify as an SPD3303X (with the serial, if one is set). The LAN
address is never discovered. See [docs/lan.md](docs/lan.md#usb-and-lan-together),
also for the port's 10 Mb/s limit.

## Command line

```sh
spd3303x status                    # mode, outputs, setpoints, live readings, limits (JSON)
spd3303x set 1 -v 3.3 -a 0.2       # CH1 setpoints, checked and read back
spd3303x on 1                      # switch CH1 on
spd3303x off 1                     # switch CH1 off
spd3303x alloff                    # every output off
spd3303x ramp 1 -v 13.8 -a 1 -s 60 # soft start: 0 V to 13.8 V over 60 s, stops if the current runs away
spd3303x measure 1 -n 20 -i 0.5    # statistics over 20 readings
spd3303x track series              # CH1 and CH2 in series
spd3303x track parallel            # CH1 and CH2 in parallel
spd3303x track independent         # back to separate channels
spd3303x save 2                    # store settings in memory 2
spd3303x recall 2                  # load them again
spd3303x ocp 1 0.25                # over-current protection: CH1 cuts off at 0.25 A
spd3303x timer 1 set 1 5 0.2 10    # timer step 1: 5 V, 0.2 A for 10 s
spd3303x timer 1 show              # list the steps
spd3303x timer 1 on                # start the program, which switches CH1 on
spd3303x timer 1 off               # stop it and switch CH1 off
spd3303x display 1 --wave on       # the supply's own V/I graph; --select picks the knob's channel
spd3303x lan                       # IP / mask / gateway / DHCP
spd3303x lan --dhcp on             # change them (over USB only)
spd3303x err                       # drain the error queue
spd3303x firmware                  # compare with Siglent's download page (installs nothing)
spd3303x raw 'MEAS:VOLT? CH1'      # one SCPI line, unchecked (diagnostics only)
```

Limits come from the environment, for example
`SPD3303X_MAX_VOLTS=12 SPD3303X_MAX_AMPS=1 spd3303x set 1 -v 15` is refused, and
with `SPD3303X_MAX_OCP=1.5` CH1 and CH2 only switch on with over-current
protection armed at or below 1.5 A (CH3 is not covered). With no `SPD3303X_*`
limit set, the limits are the hardware maximums (32 V / 3.2 A) and nothing asks.
CH1 and CH2 can also have their own limits, such as `SPD3303X_CH1_MAX_VOLTS` or
`SPD3303X_CH2_MAX_AMPS`, which override the shared ones; see the
[table in docs/safety.md](docs/safety.md#limits).

`measure -i` takes 0 to 1000000 seconds. Without an interval, `measure` releases
the supply after every 100 readings, so another program can get in. With an
interval, or more than 100 readings, if the supply cannot be reopened or a
reading fails part-way, the summary of any readings already taken is printed
before the error.

## MCP server

```sh
# global default: a low cap for projects that have none
claude mcp add spd3303x -s user -e SPD3303X_MAX_VOLTS=5 -e SPD3303X_MAX_AMPS=0.5 \
  -- "$(command -v spd3303x-mcp)"
# a project's own cap, run from the project's directory
claude mcp add spd3303x -s local -e SPD3303X_MAX_VOLTS=14.4 -e SPD3303X_MAX_AMPS=3 \
  -- "$(command -v spd3303x-mcp)"
```

From a clone, the server is `/path/to/spd3303x/.venv/bin/spd3303x-mcp`. With no
`SPD3303X_*` limit set, the limits are the hardware maximums (32 V / 3.2 A) and
nothing asks. A project-local entry replaces the user-level one entirely, so it
must repeat the serial, host and every other setting.

Nineteen tools cover status, measurement, setpoints, outputs, soft start, tracking mode,
over-current protection, timer programs, memories, the front-panel display,
LAN settings, the error queue and a firmware check. Tools that can power a load are
marked destructive, and going above the cap asks you first.
[docs/mcp-tools.md](docs/mcp-tools.md) has the full reference, the Claude
Desktop setup and an example session.

## Using it from Python

```python
import time

from siglent_spd3303x import connect

with connect() as psu:                     # same precedence and limits as the CLI
    psu.set_channel(1, volts=5.0, amps=0.2)
    try:
        psu.output(1, True)                # confirmed, or switched off again
        time.sleep(1)                      # early readings can lag
        print(psu.measure(1))
    finally:
        psu.all_off()
```

`with connect()` only closes the connection: it does not switch anything off.

## Troubleshooting

- **"the supply is in use by another process (lock ...)"**: something else holds
  the lock file (`$SPD3303X_LOCK_FILE`, default `/tmp/spd3303x.lock`): another
  `spd3303x` command (a soft start holds it for the whole ramp), an MCP server
  in the middle of a tool call, or a Python program with the supply open. Let it
  finish, or stop it, and try again. The MCP server says "the supply is busy
  with another tool call" when the other call is its own.
- **A USB permission error on Linux** (or a supply whose serial number cannot be
  read): check the udev rule under [Linux](#linux).
- **`spd3303x lan` shows `0.0.0.0`**: with DHCP on, there is no Ethernet link or
  no lease. The LAN port only links at 10 Mb/s; see [docs/lan.md](docs/lan.md).
- **`spd3303x-mcp` says it cannot import a module and needs the `mcp` extra**:
  install with the extra, as under [Install](#install).

## Documentation

- [docs/safety.md](docs/safety.md): limits, caps and approvals, the checks on
  every change, and what they cannot protect against.
- [docs/mcp-tools.md](docs/mcp-tools.md): MCP setup and the tool reference.
- [docs/protocol-notes.md](docs/protocol-notes.md): how the hardware actually
  behaves, including low-current accuracy.
- [docs/lan.md](docs/lan.md): the 10 Mb/s LAN port, DHCP, and direct cabling.
- [docs/firmware.md](docs/firmware.md): checking for firmware updates, and how
  to install one safely with Siglent's software.

## Prior work

- [geissdoerfer/python-spd3303x](https://github.com/geissdoerfer/python-spd3303x):
  the established Python API (pyvisa/VXI-11, MIT).
- [4pplet/siglent-spd-mcp](https://github.com/4pplet/siglent-spd-mcp) and
  [wannessels/siglent-spd-mcp](https://github.com/wannessels/siglent-spd-mcp):
  LAN-only MCP servers for the SPD series. 4pplet's safety layer (limits,
  readback, confirmed output-off) inspired the checks here.

## Development

`uv run pytest` runs against a simulated supply and a local socket, with no
hardware needed. The tests ignore your `SPD3303X_*` environment and use a
private lock file.

Hardware behaviour in [docs/protocol-notes.md](docs/protocol-notes.md) was
measured on one SPD3303X. Results from other units, firmware versions, the
SPD3303X-E or Linux are welcome as issues: include the output of
`spd3303x idn` and what you saw.

## License

[MIT](LICENSE)
