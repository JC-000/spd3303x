"""MCP server for the Siglent SPD3303X (stdio transport).

The supply is opened per tool call and released afterwards, so the CLI and the
front panel keep working between calls.

Limits from the environment are this project's cap. A setpoint or switch-on
above the cap is put to the user through MCP elicitation, a prompt the client
shows the user and Claude cannot answer. An approval raises the cap only as far
as the request needed, and lasts until CH1 and CH2 have been on and are all off
again (or until spd_all_off). A client that cannot elicit gets a refusal.
"""

from __future__ import annotations

import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from .supply import SPD3303X, Limits, LimitError, SupplyError, connect, summarize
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
        "setpoints before switching on, not after. This project's cap is in spd_status "
        "under 'cap'. A request above it makes the server ask the user directly for "
        "approval; if they decline, do not look for a way around it, tell them what was "
        "refused. Approvals show under 'overrides' and end once the outputs are all off. "
        "Limits "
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

# Approved raises above the cap (Limits field -> value), and whether an output
# has been seen on since they were granted. Guarded by _lock.
_overrides: dict = {}
_live = False


def _effective_limits() -> Limits:
    return Limits.from_env().raised(_overrides)


def _expire_overrides(psu: SPD3303X) -> None:
    """Approvals last until the load has been powered and is off again."""
    global _live
    if not _overrides:
        return
    try:
        st = psu.status()
    except Exception:
        return
    if st.any_output_on:
        _live = True
    elif _live:
        _overrides.clear()
        _live = False


def _clear_overrides() -> None:
    global _live
    _overrides.clear()
    _live = False

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SAFE_CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
POWERS_LOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


@contextmanager
def supply(limits: Limits | None = None):
    """Open the supply with the effective limits (cap plus approvals), or the
    given ones. A LimitError that an approval could resolve passes through
    for _with_approval; every other error becomes a ToolError."""
    # A timeout, so that a call stuck on the hardware cannot block spd_all_off forever.
    if not _lock.acquire(timeout=20):
        raise ToolError("the supply is busy with another tool call; try again")
    try:
        base = limits or Limits.from_env()  # parse first: a bad setting must not leave it locked
        with connect(limits=base) as psu:
            _expire_overrides(psu)
            if limits is None:
                psu.limits = _effective_limits()
            try:
                yield psu
            finally:
                _expire_overrides(psu)
    except LimitError as e:
        if e.raises:
            raise
        raise ToolError(str(e)) from e
    # ToolError is the only exception whose message the SDK passes to the client.
    except (SupplyError, TransportError) as e:
        raise ToolError(str(e)) from e
    finally:
        _lock.release()


class Approval(BaseModel):
    allow: bool = Field(description="Allow going above this project's cap")


def _run(action: Callable[[SPD3303X], dict]) -> dict:
    with supply() as psu:
        return action(psu)


async def _with_approval(ctx: Context, request: str, action: Callable[[SPD3303X], dict]) -> dict:
    """Run `action`; if it is over the cap, ask the user (not Claude) to allow
    it, and on approval raise the cap as far as needed and run it again."""
    for _ in range(4):
        try:
            return await anyio.to_thread.run_sync(_run, action)
        except LimitError as e:
            cap = Limits.from_env()
            message = (f"spd3303x: {request}\n\n{e}. That is above this project's cap "
                       f"(CH1 {cap.ch1_volts:g} V / {cap.ch1_amps:g} A, CH2 {cap.ch2_volts:g} V / "
                       f"{cap.ch2_amps:g} A). Allow it? The approval lasts until all outputs are off.")
            try:
                answer = await ctx.elicit(message, Approval)
            except Exception as err:
                raise ToolError(f"{e}: above this project's cap, and the client could not ask the "
                                f"user to approve it ({err}), so it is refused") from err
            if answer.action != "accept" or not answer.data.allow:
                raise ToolError(f"{e}: above this project's cap, and the user did not approve it")
            with _lock:
                for key, value in e.raises.items():
                    current = _overrides.get(key, False if key == "ch3_enabled" else 0.0)
                    _overrides[key] = (current or value) if key == "ch3_enabled" else max(current, value)
    raise ToolError("still above the cap after approval; nothing more was changed")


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
        out = psu.snapshot()
        out["cap"] = Limits.from_env().to_dict()
        out["overrides"] = dict(_overrides) if _overrides else None
        return out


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
async def spd_set(channel: Literal[1, 2], ctx: Context, volts: float | None = None,
                  amps: float | None = None) -> dict:
    """Set the voltage and/or current-limit setpoint of CH1 or CH2; omitted ones
    are left alone. Both are checked against the limits before either is sent,
    and each is read back. Above this project's cap the user is asked directly
    to approve. If the output is already on this changes what the load gets
    immediately (a lowered current limit is applied first). In series or
    parallel mode set CH1 only: CH2 follows, and CH1 must then satisfy both
    channels' limits. Returns the channel's setpoints and output state."""
    if volts is None and amps is None:
        raise ToolError("give volts and/or amps")
    parts = [f"{volts:g} V" if volts is not None else "", f"{amps:g} A current limit" if amps is not None else ""]

    def action(psu: SPD3303X) -> dict:
        v, a = psu.set_channel(channel, volts, amps)
        return {"channel": f"CH{channel}", "set_volts": v, "set_amps": a,
                "output": psu.status().channel(channel).output}

    return await _with_approval(ctx, f"set CH{channel} to {' and '.join(p for p in parts if p)}", action)


@mcp.tool(annotations=POWERS_LOAD)
async def spd_output(channel: Literal[1, 2, 3], on: bool, ctx: Context) -> dict:
    """Switch an output on or off. Before switching CH1/CH2 on, the live
    setpoints are checked against the limits (the front panel may have changed
    them); above this project's cap the user is asked directly to approve. The
    new state is confirmed from the supply's status register for CH1 and CH2,
    and a switch-on that cannot be confirmed is switched off again. CH3 has no
    remote status, so it is sent unconfirmed. In series or parallel mode CH1
    switches both channels and CH2 is refused."""
    def action(psu: SPD3303X) -> dict:
        return psu.output(channel, on)

    if not on:
        return await anyio.to_thread.run_sync(_run, action)
    return await _with_approval(ctx, f"switch CH{channel} on", action)


@mcp.tool(annotations=SAFE_CHANGE)
def spd_all_off() -> dict:
    """Switch CH1, CH2 and CH3 off, and confirm CH1 and CH2 read off."""
    with supply(Limits()) as psu:  # turning off needs no limits; never let a bad setting block it
        result = psu.all_off()
    _clear_overrides()
    if result is not None:
        result["overrides"] = "cleared"
    return result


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
