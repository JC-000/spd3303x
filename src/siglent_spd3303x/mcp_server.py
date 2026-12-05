"""MCP server for the Siglent SPD3303X (stdio transport).

The supply is opened per tool call and released afterwards, so the CLI and the
front panel keep working between calls.
"""

from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager
from typing import Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from .supply import Limits, SupplyError, connect, summarize
from .transport import TransportError

mcp = MCPServer(
    "spd3303x",
    instructions=(
        "Controls a Siglent SPD3303X bench DC power supply. CH1 and CH2 are programmable "
        "(0-32 V, 0-3.2 A); CH3 is a fixed 2.5/3.3/5 V output chosen by a front-panel switch, "
        "with on/off only and no remote readback. Values are volts, amps and watts. "
        "Each output is a constant-voltage source with a current limit: the voltage setpoint "
        "is what the load gets until it draws the current setpoint, then the channel goes "
        "CC and the voltage drops. Call spd_status before changing anything. Switching an "
        "output on powers whatever is wired to it: unless the user has said what is "
        "connected and asked for it, confirm the channel, voltage and current limit with "
        "them first, and set a current limit no higher than the load needs. Change "
        "setpoints before switching on, not after. Software limits configured for this "
        "server are in spd_status under 'limits'; setpoints above them are refused. They "
        "bound setpoints, not the current that flows: at a few mA the supply's current limit "
        "runs up to ~2 mA above its setting and its current reading has 1 mA steps, so for "
        "milliamp-sensitive loads ask the user to confirm with a meter. "
        "In series mode CH2 follows CH1 and the output is across CH1+ and CH2-, at twice "
        "the CH1 voltage; in parallel mode the current doubles. When finished, or if "
        "anything looks wrong (unexpected CC, current near the limit, a reading that does "
        "not match), switch the outputs off with spd_all_off."
    ),
)

_lock = threading.Lock()

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SAFE_CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
POWERS_LOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


@contextmanager
def supply(limits: Limits | None = None):
    # A timeout, so that a call stuck on the hardware cannot block spd_all_off forever.
    if not _lock.acquire(timeout=20):
        raise ToolError("the supply is busy with another tool call; try again")
    try:
        with connect(limits=limits) as psu:
            yield psu
    # ToolError is the only exception whose message the SDK passes to the client.
    except (SupplyError, TransportError) as e:
        raise ToolError(str(e)) from e
    finally:
        _lock.release()


@mcp.tool(annotations=READ_ONLY)
def spd_identify() -> dict:
    """Identify the supply: manufacturer, model, serial number, firmware, and
    whether it is reached over USB or LAN."""
    with supply() as psu:
        return psu.idn()


@mcp.tool(annotations=READ_ONLY)
def spd_status() -> dict:
    """Tracking mode (independent/series/parallel), and for CH1 and CH2: output
    on/off, CV or CC while on, voltage and current setpoints, and live voltage,
    current and power. Also the software limits in force."""
    with supply() as psu:
        return psu.snapshot()


@mcp.tool(annotations=READ_ONLY)
def spd_measure(channel: Literal[1, 2], count: int = 1, interval_s: float = 0.0,
                include_readings: bool = False) -> dict:
    """Read the live output of CH1 or CH2 `count` times (1-600), `interval_s`
    apart, and return mean/min/max/stdev of volts, amps and watts. Blocks for
    count * interval_s, at most 300 s; the supply is released between spaced
    readings, so other tools (such as spd_all_off) can run meanwhile.
    include_readings adds each timestamped reading. Current readings have 1 mA
    resolution and are approximate at a few mA."""
    if not 1 <= count <= 600:
        raise ToolError("count must be 1-600")
    if not 0 <= interval_s <= 60 or count * interval_s > 300:
        raise ToolError("interval_s must be 0-60 and count * interval_s at most 300 s")
    readings = []
    if not interval_s:
        with supply() as psu:
            readings = [psu.measure(channel) for _ in range(count)]
    else:
        for i in range(count):
            if i:
                time.sleep(interval_s)
            with supply() as psu:
                readings.append(psu.measure(channel))
    out = {"channel": f"CH{channel}", "summary": summarize(readings)}
    if include_readings:
        out["readings"] = [vars(r) for r in readings]
    return out


@mcp.tool(annotations=POWERS_LOAD)
def spd_set(channel: Literal[1, 2], volts: float | None = None, amps: float | None = None) -> dict:
    """Set the voltage and/or current-limit setpoint of CH1 or CH2; omitted ones
    are left alone. Both are checked against the limits before either is sent,
    and each is read back. If the output is already on this changes what the
    load gets immediately (a lowered current limit is applied first). In series
    or parallel mode set CH1 only: CH2 follows, and CH1 must then satisfy both
    channels' limits. Returns the channel's setpoints and output state."""
    if volts is None and amps is None:
        raise ToolError("give volts and/or amps")
    with supply() as psu:
        v, a = psu.set_channel(channel, volts, amps)
        return {"channel": f"CH{channel}", "set_volts": v, "set_amps": a,
                "output": psu.status().channel(channel).output}


@mcp.tool(annotations=POWERS_LOAD)
def spd_output(channel: Literal[1, 2, 3], on: bool) -> dict:
    """Switch an output on or off. Before switching CH1/CH2 on, the live
    setpoints are checked against the limits (the front panel may have changed
    them). The new state is confirmed from the supply's status register for CH1
    and CH2; CH3 has no remote status, so it is sent unconfirmed. In series or
    parallel mode CH1 switches both channels and CH2 is refused."""
    with supply() as psu:
        return psu.output(channel, on)


@mcp.tool(annotations=SAFE_CHANGE)
def spd_all_off() -> dict:
    """Switch CH1, CH2 and CH3 off, and confirm CH1 and CH2 read off."""
    with supply(Limits()) as psu:  # turning off needs no limits; never let a bad setting block it
        return psu.all_off()


@mcp.tool(annotations=POWERS_LOAD)
def spd_tracking(mode: Literal["independent", "series", "parallel"]) -> dict:
    """Set the channel coupling. Series: CH2 follows CH1 and the output is
    across CH1+ and CH2- at up to 64 V. Parallel: the channels share the load
    at up to 6.4 A, output on CH1. Refused while CH1 or CH2 is on."""
    with supply() as psu:
        return psu.set_tracking(mode).to_dict()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_save(slot: Literal[1, 2, 3, 4, 5]) -> dict:
    """Store the current setpoints and mode in memory slot 1-5, overwriting it."""
    with supply() as psu:
        psu.save(slot)
        return {"saved": slot}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_recall(slot: Literal[1, 2, 3, 4, 5]) -> dict:
    """Load setpoints and tracking mode from memory slot 1-5, replacing the
    current ones. Refused while CH1 or CH2 is on; if the recall switches an
    output on anyway, everything is switched off again. Returns the recalled
    setpoints and warns if they break the limits."""
    with supply() as psu:
        return psu.recall(slot)


@mcp.tool(annotations=READ_ONLY)
def spd_lan_status() -> dict:
    """The supply's LAN settings: IP address, netmask, gateway, DHCP on/off.
    An address of 0.0.0.0 with DHCP on means no link or no DHCP lease."""
    with supply() as psu:
        return psu.lan()


@mcp.tool(annotations=SAFE_CHANGE)
def spd_errors() -> dict:
    """Drain the supply's SCPI error queue (up to 20 entries)."""
    with supply() as psu:
        errors = []
        for _ in range(20):
            e = psu.error()
            if e.lstrip("+").startswith("0"):
                break
            errors.append(e)
        return {"errors": errors}


def main() -> None:
    try:
        Limits.from_env()  # refuse to start with a malformed or misspelled setting
    except SupplyError as e:
        print(f"spd3303x-mcp: {e}", file=sys.stderr)
        sys.exit(2)
    mcp.run("stdio")


if __name__ == "__main__":
    main()
