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

from .firmware import FirmwareCheckError, compare, fetch_page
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
        "setpoints before switching on, not after, and when switching CH1/CH2 on pass "
        "expect_volts and expect_amps (the values set or confirmed with the user), so the "
        "server refuses if the live setpoints differ. This project's cap is in spd_status "
        "under 'cap'. A request above it makes the server ask the user directly for "
        "approval; if they decline, do not look for a way around it, tell them what was "
        "refused. Approvals show under 'overrides' and end once the outputs are all off, or "
        "when the tracking mode changes. Do not run the spd3303x CLI or this driver from a shell "
        "to change setpoints or switch outputs: that goes around the cap. "
        "Limits "
        "bound setpoints, not the current that flows: at a few mA the supply's current limit "
        "runs up to ~2 mA above its setting and its current reading has 1 mA steps, so for "
        "milliamp-sensitive loads ask the user to confirm with a meter. "
        "In series mode CH2 follows CH1 and the output is across CH1- and CH2+ (the two "
        "outermost terminals; the supply links CH1+ to CH2- inside, no jumper), at twice "
        "the CH1 voltage, at most 60 V; in parallel mode the current doubles, CH2's terminals are live "
        "too, and CH1's current reading includes up to ~20 mA that never reaches the load. "
        "Over-current protection (spd_ocp) is a cutoff in the supply itself that switches "
        "the output off when the current reaches its setting, even if this computer or "
        "the connection fails; for fragile loads suggest setting it a little above the "
        "expected draw. After a trip the supply shows 'Over current protect!' until the "
        "user presses a front-panel arrow key, and every command takes ~2 s meanwhile; "
        "spd_status then reports 'ocp_message' when it can tell (it can miss it). Ask the "
        "user to press one arrow key once. A project can require OCP: then outputs only "
        "switch on with OCP armed at or below its level ('cap' in spd_status). "
        "For a first power-up of old or unknown equipment, or loads with large "
        "capacitors, use spd_ramp (soft start) instead of spd_output: it raises the "
        "voltage in steps and stops if the current runs away. "
        "A timer program (spd_timer_set, spd_timer) steps a channel through up to five "
        "voltage/current/duration steps and switches the output on by itself: treat "
        "starting it like switching the output on. Switching an output off only pauses its "
        "timer, and switching it on again resumes the program; spd_all_off stops timers. "
        "When finished, or if "
        "anything looks wrong (unexpected CC, current near the limit, a reading that does "
        "not match), switch the outputs off with spd_all_off."
    ),
)

_lock = threading.Lock()

# Approved raises above the cap (Limits field -> value), the tracking mode
# they were worked out in, and whether an output has been seen on since they
# were granted. Guarded by _lock.
_overrides: dict = {}
_overrides_mode: str | None = None
_live = False


def _effective_limits() -> Limits:
    return Limits.from_env().raised(_overrides)


def _grant(raises: dict, tracking: str | None) -> None:
    """Add an approval, worked out in tracking mode `tracking`. Approvals from
    another mode are dropped first: in series mode a CH1 voltage approval
    means twice that across the output, in independent mode it does not.
    Called in a worker thread: it waits for _lock."""
    global _overrides_mode
    with _lock:
        if tracking != _overrides_mode:
            _clear_overrides()
        _overrides_mode = tracking
        for key, value in raises.items():
            current = _overrides.get(key, False if key == "ch3_enabled" else 0.0)
            _overrides[key] = (current or value) if key == "ch3_enabled" else max(current, value)


def _expire_overrides(psu: SPD3303X) -> None:
    """Approvals last until the load has been powered and is off again. A call
    that switched something on counts as powered, even if the output is off
    again by the time it returns (an OCP trip, a short timer program)."""
    global _live
    if not _overrides:
        return
    if psu.energized:
        _live = True
    try:
        st = psu.status()
    except Exception:
        return
    if str(st.tracking) != _overrides_mode:
        # the mode changed (front panel, the CLI, a failed spd_tracking): the
        # approvals were worked out for the old one
        _clear_overrides()
    elif st.any_output_on:
        _live = True
    elif _live:
        _clear_overrides()


def _clear_overrides() -> None:
    global _live, _overrides_mode
    _overrides.clear()
    _overrides_mode = None
    _live = False

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SAFE_CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
POWERS_LOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)


@contextmanager
def supply(limits: Limits | None = None, once: dict | None = None, wait_s: float = 20):
    """Open the supply with the effective limits (cap plus approvals), or the
    given ones. `once` raises the limits for this call only. A LimitError that
    an approval could resolve passes through for _with_approval; every other
    error becomes a ToolError."""
    # A timeout, so that a call stuck on the hardware cannot block the server forever.
    if not _lock.acquire(timeout=wait_s):
        raise ToolError("the supply is busy with another tool call; try again")
    try:
        base = limits or Limits.from_env()  # parse first: a bad setting must not leave it locked
        with connect(limits=base, lock_timeout=max(10.0, wait_s)) as psu:
            _expire_overrides(psu)
            if limits is None:
                psu.limits = _effective_limits().raised(once or {})
            try:
                yield psu
            except LimitError as e:
                if psu.last_tracking is None:  # refused before any status read (CH3)
                    try:
                        psu.status()
                    except Exception:
                        pass
                e.tracking = psu.last_tracking
                raise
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


def _run(action: Callable[[SPD3303X], dict], once: dict | None = None) -> dict:
    with supply(once=once) as psu:
        return action(psu)


async def _with_approval(ctx: Context, request: str, action: Callable[[SPD3303X], dict],
                         lasting: bool = True) -> dict:
    """Run `action`; if it is over the cap, ask the user (not Claude) to allow
    it, and on approval raise the cap as far as needed and run it again.
    lasting=False approves this one call only (storing a timer step powers
    nothing: starting the program asks again)."""
    once: dict = {}
    for _ in range(4):
        try:
            return await anyio.to_thread.run_sync(_run, action, once)
        except LimitError as e:
            cap = Limits.from_env()
            how_long = ("The approval lasts until the outputs have been switched on and are all off "
                        "again." if lasting else "This only stores it: starting the program will ask "
                        "again.")
            need = "".join(f", CH{c} OCP at or below {v:g} A" for c, v in ((1, cap.ch1_ocp), (2, cap.ch2_ocp))
                           if v is not None)
            message = (f"spd3303x: {request}\n\n{e}. That is outside this project's cap "
                       f"(CH1 {cap.ch1_volts:g} V / {cap.ch1_amps:g} A, CH2 {cap.ch2_volts:g} V / "
                       f"{cap.ch2_amps:g} A{need}). Allow it? {how_long}")
            try:
                answer = await ctx.elicit(message, Approval)
            except Exception as err:
                raise ToolError(f"{e}: above this project's cap, and the client could not ask the "
                                f"user to approve it ({err}), so it is refused") from err
            if answer.action != "accept" or not answer.data.allow:
                raise ToolError(f"{e}: above this project's cap, and the user did not approve it")
            if lasting:
                await anyio.to_thread.run_sync(_grant, e.raises, e.tracking)  # not on the event loop
            else:
                for key, value in e.raises.items():
                    once[key] = (once.get(key) or value) if key == "ch3_enabled" else max(once.get(key, 0.0), value)
    raise ToolError("still above the cap after approval; nothing more was changed")


@mcp.tool(annotations=READ_ONLY)
def spd_identify() -> dict:
    """Identify the supply: manufacturer, model, serial number, firmware and
    hardware version, and whether it is reached over USB or LAN."""
    with supply() as psu:
        return psu.idn()


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True,
                                      openWorldHint=True))
def spd_firmware_check() -> dict:
    """Compare the supply's firmware with the newest build on Siglent's download
    page (reads a web page; installs nothing). Reports 'up to date' or
    'update available' with the release and its download link. Updating is
    done by the user with Siglent's EasyPower software, directly over USB:
    never attempt it from here."""
    with supply() as psu:
        ident = psu.idn()
    field = " ".join(x for x in (ident["firmware"], ident["hardware"]) if x)
    try:
        return compare(ident["model"], field, fetch_page())
    except FirmwareCheckError as e:
        raise ToolError(str(e)) from None


@mcp.tool(annotations=READ_ONLY)
def spd_status() -> dict:
    """Tracking mode (independent/series/parallel), the selected channel, and
    for CH1 and CH2: output on/off, CV or CC while on, voltage and current
    setpoints, live voltage, current and power, OCP setting, timer state
    (off/running/paused), waveform display, and 'ocp_message' when the
    screen shows 'Over current protect!' (an output was cut by over-current
    protection; the user clears it with an arrow key). Also this project's
    'cap', approved 'overrides' and the effective 'limits'."""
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
    channels' limits. Values are per channel: in series mode the output gets
    twice `volts`, in parallel mode up to twice `amps`. Returns the channel's
    setpoints and output state."""
    if volts is None and amps is None:
        raise ToolError("give volts and/or amps")
    parts = [f"{volts:g} V" if volts is not None else "", f"{amps:g} A current limit" if amps is not None else ""]

    def action(psu: SPD3303X) -> dict:
        v, a = psu.set_channel(channel, volts, amps)
        return {"channel": f"CH{channel}", "set_volts": v, "set_amps": a,
                "output": psu.status().channel(channel).output}

    return await _with_approval(ctx, f"set CH{channel} to {' and '.join(p for p in parts if p)}", action)


@mcp.tool(annotations=POWERS_LOAD)
async def spd_output(channel: Literal[1, 2, 3], on: bool, ctx: Context,
                     expect_volts: float | None = None, expect_amps: float | None = None) -> dict:
    """Switch an output on or off. When switching CH1 or CH2 on, pass
    expect_volts and expect_amps: the setpoints you set or the user confirmed.
    The switch-on is refused (or undone) unless the live setpoints match them,
    so a front-panel change or a failed set cannot slip through. The reply
    shows the setpoints in force (or, if reading them back failed after a
    confirmed switch, a warning that says the output is on). Before switching CH1/CH2 on, the live
    setpoints are checked against the limits (the front panel may have changed
    them); above this project's cap the user is asked directly to approve. The
    new state is confirmed from the supply's status register for CH1 and CH2,
    and a switch-on that cannot be confirmed is switched off again. CH3 has no
    remote status, so it is sent unconfirmed. In series or parallel mode CH1
    switches both channels and CH2 is refused. If the channel has a paused
    timer program, switching on resumes it, so its steps are checked too."""
    def action(psu: SPD3303X) -> dict:
        return psu.output(channel, on, expect_volts, expect_amps)

    if not on:
        return await anyio.to_thread.run_sync(_run, action)
    return await _with_approval(ctx, f"switch CH{channel} on", action)


# spd_all_off waits 90 s for the lock: a ramp must end well before that.
RAMP_MAX_S = 60


@mcp.tool(annotations=POWERS_LOAD)
async def spd_ramp(channel: Literal[1, 2], volts: float, amps: float, seconds: float, ctx: Context,
                   abort_amps: float | None = None, steps: int | None = None) -> dict:
    """Soft start: switch CH1 or CH2 on at 0 V with current limit `amps`, then
    raise the voltage to `volts` in equal steps over `seconds` (1-60; about
    one step a second unless `steps` is given), measuring at each step. Use it
    for the first power-up of old or unknown equipment, or loads with large
    capacitors: a fault shows as current at a low voltage, and there is no
    switch-on surge to trip over-current protection. It stops and switches the
    output off if the current exceeds `abort_amps`, if the channel sits in its
    current limit at two steps in a row, or if the output goes off (an OCP
    trip). On success the output is left on at `volts`. The output must be off
    first. Checked like spd_set plus spd_output (above this project's cap the
    user is asked directly). The reply has the step log (set and measured
    volts, amps, CV/CC). In series or parallel mode ramp CH1; `volts` and
    `amps` are per channel (series: the output gets twice `volts`). Refused
    while 'Over current protect!' is on the screen; stops if the supply falls
    more than 10 s behind (it answers slowly)."""
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > RAMP_MAX_S:
        raise ToolError(f"seconds must be at most {RAMP_MAX_S} here; split a longer ramp, or use the CLI")

    def action(psu: SPD3303X) -> dict:
        return psu.ramp(channel, volts, amps, seconds, steps=steps, abort_amps=abort_amps,
                        max_seconds=RAMP_MAX_S)

    return await _with_approval(ctx, f"soft-start CH{channel} to {volts:g} V, {amps:g} A limit, over "
                                     f"{seconds:g} s", action)


@mcp.tool(annotations=SAFE_CHANGE)
def spd_all_off() -> dict:
    """Switch CH1, CH2 and CH3 off, stop any timer program (which would
    otherwise resume at the next switch-on), and confirm CH1 and CH2 read off.
    Ends any approvals above the cap."""
    try:
        # turning off needs no limits, so a bad setting cannot block it; wait
        # longer than other calls for one in progress (a LAN reconnect) to end
        with supply(Limits(), wait_s=90) as psu:
            result = psu.all_off()
    finally:
        _clear_overrides()
    if result is not None:
        result["overrides"] = "cleared"
    return result


@mcp.tool(annotations=POWERS_LOAD)
def spd_tracking(mode: Literal["independent", "series", "parallel"]) -> dict:
    """Set the channel coupling. Series: CH2 follows CH1 and the output is
    across CH1- and CH2+ (the outermost terminals; the supply links CH1+ to
    CH2- inside, so no jumper) at up to 60 V. Parallel: the channels share the
    load at up to 6.4 A, output on CH1, and CH2's terminals are live too. Never
    choose parallel mode with a wire from CH1- to CH2+ (series wiring on
    supplies without the internal link): in parallel mode it shorts CH2. Refused while CH1 or CH2 is on."""
    with supply() as psu:
        result = psu.set_tracking(mode).to_dict()
    # an approval was worked out for the old mode (series doubles CH1's volts)
    _clear_overrides()
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_save(slot: Literal[1, 2, 3, 4, 5]) -> dict:
    """Store both channels' setpoints, OCP settings, timer steps and the
    tracking mode in memory slot 1-5, overwriting it (not output states)."""
    with supply() as psu:
        psu.save(slot)
        return {"saved": slot}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_recall(slot: Literal[1, 2, 3, 4, 5]) -> dict:
    """Load memory slot 1-5: both channels' setpoints, OCP settings, timer
    steps and the tracking mode, replacing the current ones (an empty slot
    changes nothing). Refused while CH1 or CH2 is on; if the recall switches an
    output on anyway, everything is switched off again. Returns the recalled
    setpoints, OCP and mode, and warns if they break the limits. A change of
    tracking mode ends any approvals, as spd_tracking does."""
    with supply() as psu:
        result = psu.recall(slot)
    if result.get("tracking_changed"):
        _clear_overrides()  # as spd_tracking does
        result["overrides"] = "cleared (the tracking mode changed)"
    return result


@mcp.tool(annotations=SAFE_CHANGE)
async def spd_ocp(channel: Literal[1, 2], amps: float, ctx: Context) -> dict:
    """Set CH1's or CH2's over-current protection: the supply switches the
    output off itself when the current reaches `amps` (0.001-3.5 A; 3.5 A, the
    default, is above the 3.2 A maximum and never trips). Independent of this
    computer, so it protects the load even if the connection fails. Set it
    above the current the load normally draws, including its inrush. A trip
    leaves 'Over current protect!' on the display until the user presses a
    front-panel arrow key. Read the setting from spd_status. In parallel mode
    CH1's setting guards the combined output and CH2's is ignored, so CH1's
    must meet both channels' requirements. If this
    project requires OCP (spd_status 'cap', ch1_ocp/ch2_ocp), outputs only
    switch on with it at or below that, and raising it above while the output
    is on asks the user. The setting survives a power cycle: set it back to
    3.5 A when finished if that is how it was found."""
    def action(psu: SPD3303X) -> dict:
        return {"channel": f"CH{channel}", "ocp_amps": psu.set_ocp(channel, amps),
                "output": psu.status().channel(channel).output}

    return await _with_approval(ctx, f"set CH{channel} over-current protection to {amps:g} A "
                                     "while the output is on", action)


@mcp.tool(annotations=READ_ONLY)
def spd_timer_get(channel: Literal[1, 2]) -> dict:
    """The five steps of CH1's or CH2's timer program (volts, amps, seconds),
    and whether the timer is off, running or paused."""
    with supply() as psu:
        cs = psu.status().channel(channel)
        state = ("running" if cs.output else "paused") if cs.timer else "off"
        return {"channel": f"CH{channel}", "timer": state, "steps": psu.timer_steps(channel)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
async def spd_timer_set(channel: Literal[1, 2], step: Literal[1, 2, 3, 4, 5], volts: float, amps: float,
                        seconds: int, ctx: Context) -> dict:
    """Store one step of CH1's or CH2's timer program, overwriting it: the
    voltage and current limit to apply, and for how long (whole seconds,
    0-10000). Steps run in order when the timer starts; give unused steps 0 s.
    Checked against the limits like a setpoint (above this project's cap the
    user is asked directly). Refused while that channel's timer is on."""
    def action(psu: SPD3303X) -> dict:
        return {"channel": f"CH{channel}", **psu.set_timer_step(channel, step, volts, amps, seconds)}

    return await _with_approval(ctx, f"store CH{channel} timer step {step}: {volts:g} V, {amps:g} A "
                                     f"for {seconds} s", action, lasting=False)


@mcp.tool(annotations=POWERS_LOAD)
async def spd_timer(channel: Literal[1, 2], on: bool, ctx: Context) -> dict:
    """Start or stop CH1's or CH2's timer program. Starting switches the output
    on by itself and steps through the program, then switches it off at the
    end: confirm with the user what is wired, as for spd_output. Every step is
    checked against the limits first (above this project's cap the user is
    asked directly). Independent mode only. Stopping switches the output off."""
    def action(psu: SPD3303X) -> dict:
        return psu.timer(channel, on)

    if not on:
        return await anyio.to_thread.run_sync(_run, action)
    return await _with_approval(ctx, f"start CH{channel}'s timer program", action)


@mcp.tool(annotations=SAFE_CHANGE)
def spd_display(channel: Literal[1, 2], waveform: bool | None = None, select: bool = False) -> dict:
    """Front panel: `waveform` shows (true) or hides (false) the channel's
    live voltage/current graph on the supply's screen; `select` makes it the
    channel the knob and keys act on. Display only: no data comes back."""
    if waveform is None and not select:
        raise ToolError("give waveform and/or select")
    with supply() as psu:
        if waveform is not None:
            psu.waveform_display(channel, waveform)
        if select:
            psu.select(channel)
        st = psu.status()
        return {"selected": f"CH{psu.selected()}",
                "waveform_display": {"CH1": st.ch1.waveform_display, "CH2": st.ch2.waveform_display}}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_lan_config(dhcp: bool | None = None, ip: str | None = None, mask: str | None = None,
                   gateway: str | None = None) -> dict:
    """Change the supply's LAN settings; they take effect at once. Only when
    connected over USB (over LAN it would cut the connection). A static ip,
    mask or gateway needs dhcp=false. Anything that reaches the supply by its
    address (this server's SPD3303X_HOST, other tools) must then be updated."""
    with supply() as psu:
        return psu.set_lan(dhcp, ip, mask, gateway)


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
