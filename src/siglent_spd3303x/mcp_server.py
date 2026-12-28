"""MCP server for the Siglent SPD3303X (stdio transport).

The supply is opened per tool call and released afterwards, so the CLI and the
front panel keep working between calls.

Limits from the environment are this project's cap. A setpoint or switch-on
above the cap is put to the user through MCP elicitation, a prompt the client
shows the user and Claude cannot answer. An approval raises the cap only as far
as the request needed, and lasts until CH1 and CH2 have been on and are all off
again, the tracking mode changes, a memory recall fails after it was sent, or
spd_all_off (which also cancels any question still open). An approval for CH3 covers one
switch-on. A client that cannot elicit gets a refusal.

How the prompt travels depends on the negotiated protocol. Up to 2025-11-25 the
server sends elicitation/create while the tool call waits. From 2026-07-28 it
may not send requests: the call returns an InputRequiredResult, and the client
asks the user and makes the same call again with the answer. What was asked
rides along in request_state, which the SDK seals and checks.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import signal
import sys
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from typing import Annotated, Callable, Literal

import anyio
import anyio.from_thread
from mcp.server.elicitation import render_elicitation_schema
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError
from mcp.types import (CallToolResult, ElicitRequest, ElicitRequestFormParams, ElicitResult,
                       InputRequiredResult, TextContent, ToolAnnotations)
from mcp_types.version import is_version_at_least
from pydantic import BaseModel, BeforeValidator, Field, TypeAdapter, ValidationError, WrapValidator

from .firmware import FirmwareCheckError, compare, fetch_page
from .supply import (HW_MAX_AMPS, HW_MAX_VOLTS, OCP_OFF_AMPS, SPD3303X, TIMER_MAX_S, Limits, LimitError,
                     SupplyError, connect, summarize)
from .transport import REPLY_TIMEOUT_S, TransportError, choose_link

# How long an approval prompt can be answered, on either protocol.
APPROVAL_TTL_S = 3600
# How long a switch-off (spd_all_off, spd_output or spd_timer with on=false)
# waits for a call that holds the supply; other calls wait 20 s.
OFF_WAIT_S = 90

mcp = MCPServer(
    "spd3303x",
    request_state_security=RequestStateSecurity.ephemeral(ttl=APPROVAL_TTL_S),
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
        "refused. Approvals show under 'overrides' and end once the outputs have been on and "
        "are all off again, at spd_all_off, when the tracking mode changes, or when a "
        "spd_recall fails after it was sent. An approval for CH3 covers one switch-on. Do not run the spd3303x CLI or this driver from a shell "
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
        "user to press one arrow key once. A project can require OCP: then CH1 and CH2 only "
        "switch on with OCP armed at or below its level ('cap' in spd_status). CH3 is not "
        "covered by it. "
        "For a first power-up of old or unknown equipment, or loads with large "
        "capacitors, use spd_ramp (soft start) instead of spd_output: it raises the "
        "voltage in steps and stops if the current runs away. "
        "A timer program (spd_timer_set, spd_timer) steps a channel through up to five "
        "voltage/current/duration steps and switches the output on by itself: treat "
        "starting it like switching the output on. Switching an output off only pauses its "
        "timer, and switching it on again resumes the program; spd_all_off stops timers. "
        "A running spd_ramp is stopped by spd_all_off, and by spd_output or spd_timer with "
        "on false for its channel. spd_all_off also cancels requests still waiting for the "
        "supply that would set a setpoint or OCP, switch on, store a timer step, start a "
        "timer or soft start, recall a memory or change the tracking mode; waiting "
        "spd_save, spd_display, spd_lan_config and read-only calls still run. "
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
# Changed by spd_all_off. A question asked, or an answer to it not yet acted
# on, is dead once this has moved. Compared under _lock.
_epoch = 0
# Stopping a running soft start. spd_output and spd_timer with on=false count
# here, per channel (only on the event loop, never waiting for _lock); a ramp
# stops when a count it watches has moved, so nothing stays set afterwards. Not
# _epoch: one channel's switch-off must not cancel open approval prompts.
_off_requests = {1: 0, 2: 0}
_ramps_stopped_by_off = 0  # changed under _lock, by the ramp's check
# Worker threads for spd_all_off and the switch-offs alone, without a bound:
# calls that wait for the supply or sleep must never keep a stop from starting.
_off_limiter = anyio.CapacityLimiter(math.inf)
# Set by SIGTERM/SIGINT/SIGHUP: a running soft start stops, and _run starts nothing
# but a switch-off. Tools that do not go through _run are not held back.
_stopping = threading.Event()
_stop_seen = False  # tested before _stopping.set(), which a second signal must not re-enter
# How long the exit waits for the call that holds the supply. A soft start on a
# LAN link that has dropped, with a silent *IDN?, sends OFF only after that reply
# timeout, and before it may still be waiting one out for the step in flight;
# 2 s more covers the 0.3 s reconnect pauses and the OFF itself.
STOP_WAIT_S = 2 * REPLY_TIMEOUT_S + 2.0


def _effective_limits() -> Limits:
    return Limits.from_env().raised(_overrides)


def _cancelled() -> ToolError:
    return ToolError("this request was cancelled by spd_all_off, which ran after it was made: nothing "
                     "was approved or run for it. Make the request again if it is still wanted.")


def _in_force(tracking: str | None) -> dict:
    """The approvals that would stay beside a new one worked out in `tracking`."""
    return dict(_overrides) if tracking == _overrides_mode else {}


def _grant(raises: dict, tracking: str | None, epoch: int, in_force: dict) -> None:
    """Add an approval, worked out in tracking mode `tracking`. Approvals from
    another mode are dropped first: in series mode a CH1 voltage approval
    means twice that across the output, in independent mode it does not.
    Refused if spd_all_off has run since the question (`epoch`), or if more
    has been approved since than `in_force`, which the question counted: the
    two together would open more than either question said.
    Called in a worker thread: it waits for _lock."""
    global _overrides_mode
    with _lock:
        if epoch != _epoch:
            raise _cancelled()
        if tracking != _overrides_mode:
            _clear_overrides()
        elif any(value > in_force.get(key, 0) for key, value in _overrides.items()):
            raise ToolError("another approval was given while this prompt was open, so together they would "
                            "allow more than the prompt said: nothing was approved or run for this request, "
                            f"and {_unchanged()}. Make the request again.")
        _overrides_mode = tracking
        _merge(_overrides, raises)


def _merge(approved: dict, raises: dict) -> None:
    for key, value in raises.items():
        current = approved.get(key, False if key == "ch3_enabled" else 0.0)
        approved[key] = (current or value) if key == "ch3_enabled" else max(current, value)


def _expire_overrides(psu: SPD3303X) -> bool:
    """Approvals last until the load has been powered and is off again. A call
    that switched something on counts as powered, even if the output is off
    again by the time it returns (an OCP trip, a short timer program). False:
    there are approvals, and the status that says whether they still hold could
    not be read."""
    global _live
    if not _overrides:
        return True
    if psu.energized:
        _live = True
    try:
        st = psu.status()
    except Exception:
        return False
    if str(st.tracking) != _overrides_mode:
        # the mode changed (front panel, the CLI, a failed spd_tracking): the
        # approvals were worked out for the old one
        _clear_overrides()
    elif st.any_output_on:
        _live = True
    elif _live:
        _clear_overrides()
    return True


def _clear_overrides() -> None:
    global _live, _overrides_mode
    _overrides.clear()
    _overrides_mode = None
    _live = False


def _cancel_questions() -> None:
    global _epoch
    _epoch += 1


READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
SAFE_CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
POWERS_LOAD = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
# repeating the call can power the load again (after a trip, a stop, a timer's end)
POWERS_AGAIN = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=False)


def _no_bool(value: object) -> object:
    if isinstance(value, bool):  # pydantic would take true as 1
        raise ValueError("a number is needed here, not true or false")
    return value


# Numeric tool parameters. The ranges add to the checks in the tools and the
# driver and replace none of them.
NOT_BOOL = BeforeValidator(_no_bool)
Channel = Annotated[Literal[1, 2], NOT_BOOL]
AnyChannel = Annotated[Literal[1, 2, 3], NOT_BOOL]
Slot = Annotated[Literal[1, 2, 3, 4, 5], NOT_BOOL]
TimerStep = Annotated[Literal[1, 2, 3, 4, 5], NOT_BOOL]
Volts = Annotated[float, Field(ge=0, le=HW_MAX_VOLTS), NOT_BOOL]
Amps = Annotated[float, Field(ge=0, le=HW_MAX_AMPS), NOT_BOOL]
OcpAmps = Annotated[float, Field(ge=0.001, le=OCP_OFF_AMPS), NOT_BOOL]
AbortAmps = Annotated[float, Field(gt=0), NOT_BOOL]  # no upper bound: parallel mode reads up to twice 3.2 A
RampSeconds = Annotated[float, Field(ge=1, le=60), NOT_BOOL]
RampSteps = Annotated[int, Field(ge=2, le=200), NOT_BOOL]
TimerSeconds = Annotated[int, Field(ge=0, le=TIMER_MAX_S), NOT_BOOL]
Count = Annotated[int, Field(ge=1, le=600), NOT_BOOL]
Interval = Annotated[float, Field(ge=0, le=60), NOT_BOOL]
# spd_output's expect_*: no range in the schema, and booleans are let through, so
# that nothing in them can refuse a switch-off. The tool checks them as Volts and
# Amps when it switches on.
def _number_if_one(value: object, number: Callable[[object], float]) -> object:
    if isinstance(value, bool):
        return value
    try:
        return number(value)
    except ValidationError:
        return value  # _check_expected refuses it when switching on


Unchecked = Annotated[float, WrapValidator(_number_if_one)]


def _check_expected(expect_volts: float | None, expect_amps: float | None) -> None:
    problems = []
    for name, kind, value in (("expect_volts", Volts, expect_volts), ("expect_amps", Amps, expect_amps)):
        try:
            TypeAdapter(kind | None).validate_python(value)
        except ValidationError as e:
            problems.append(f"{name}: {e.errors()[0]['msg']}")
    if problems:
        raise ToolError("; ".join(problems))


@contextmanager
def supply(limits: Limits | None = None, once: dict | None = None, wait_s: float = 20,
           off: bool = False):
    """Open the supply with the effective limits (cap plus approvals), or the
    given ones. `once` raises the limits for this call only. A LimitError that
    an approval could resolve passes through for _with_approval; every other
    error becomes a ToolError. `off`: the call is a switch-off, so its status
    reads are allowed to a LAN unit whose identity cannot be confirmed."""
    # A timeout, so that a call stuck on the hardware cannot block the server forever.
    if not _lock.acquire(timeout=wait_s):
        raise ToolError("the supply is busy with another tool call; try again")
    try:
        base = limits or Limits.from_env()  # parse first: a bad setting must not leave it locked
        with connect(limits=base, lock_timeout=max(10.0, wait_s)) as psu, \
                (psu.transport.switching_off() if off else nullcontext()):
            known = _expire_overrides(psu)
            if limits is None:
                # approvals that may have ended do not count for this call
                psu.limits = (_effective_limits() if known else base).raised(once or {})
            try:
                yield psu
            except LimitError as e:
                if psu.last_tracking is None:  # refused before any status read (CH3)
                    try:
                        psu.status()
                    except Exception:
                        pass
                e.tracking = psu.last_tracking
                e.epoch = _epoch
                if e.raises:  # it will be put to the user
                    e.state = _present_state(psu)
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


def _present_state(psu: SPD3303X) -> dict | None:
    """What the approval prompt says about CH1 and CH2; None: not readable."""
    try:
        st = psu.status()
        state: dict = {"tracking": st.tracking}
        for c in (1, 2):
            volts, amps = psu.setpoints(c)
            state[f"ch{c}"] = {"output": st.channel(c).output, "set_volts": volts, "set_amps": amps}
    except Exception:
        return None
    return state


class Approval(BaseModel):
    # strict: only a JSON true allows, not "yes" or 1
    allow: bool = Field(strict=True, description="Allow going above this project's cap")


def _run(action: Callable[[SPD3303X], dict], once: dict | None = None, epoch: int | None = None,
         cancellable: bool = True, wait_s: float = 20) -> dict:
    """Run `action` on the supply, in a worker thread. `epoch`: _epoch when the
    request was made, or when it last asked the user something. `cancellable`:
    do not run the action if the request has been cancelled or the server is
    shutting down; False for a switch-off, which still runs."""
    with supply(once=once, wait_s=wait_s, off=not cancellable) as psu:
        if epoch is not None and epoch != _epoch:  # under _lock: no gap before the action
            raise _cancelled()
        if cancellable:
            if _stopping.is_set():
                raise ToolError("the server is shutting down: nothing was run for this request")
            anyio.from_thread.check_cancelled()
        return action(psu)


MAX_ASKS = 4  # questions one request may put to the user
# The first protocol revision that forbids server-initiated requests.
_INPUT_REQUIRED_VERSION = "2026-07-28"
_ANSWER_KEY = "approval"
# Questions returned in an InputRequiredResult and not yet answered (id -> when
# asked), so that each answer counts once. Only touched on the event loop. An
# answer is not tied to the connection that was asked: fine over stdio (one
# client per process), but revisit before serving HTTP.
_pending: dict[str, float] = {}


def _state_line(e: LimitError, channel: int, live: bool) -> str:
    """What the outputs the request is about are doing now."""
    if channel == 3:
        return "CH3's state cannot be read."
    if e.state is None:
        return "The supply's present state could not be read."
    shown = [e.state[f"ch{c}"] for c in ((channel,) if e.state["tracking"] == "independent" else (1, 2))]
    names = (channel,) if len(shown) == 1 else (1, 2)
    lines = [f"CH{c} is {'ON now' if s['output'] else 'off'}, set to {s['set_volts']:g} V with a "
             f"{s['set_amps']:g} A limit." for c, s in zip(names, shown)]
    if live and any(s["output"] for s in shown):
        lines.append("This changes what the load gets at once.")
    return " ".join(lines)


def _opens(e: LimitError, in_force: dict | None = None) -> str:
    """Everything that will be allowed once `e.raises` is approved, with the
    approvals that stay in force: the limits are per quantity, so any
    combination of them passes. Worked out the way _grant will. In series and
    parallel mode the channels make one output, so a raised setpoint limit
    states both of them and the total."""
    approved = _in_force(e.tracking) if in_force is None else dict(in_force)
    _merge(approved, e.raises)
    after = Limits.from_env().raised(approved)
    coupled = e.tracking in ("series", "parallel") and any(not key.endswith("_ocp") for key in e.raises)
    items = [f"CH{c} up to {after.volts(c):g} V and up to {after.amps(c):g} A"
             for c in (1, 2) if coupled or f"ch{c}_volts" in e.raises or f"ch{c}_amps" in e.raises]
    if coupled and e.tracking == "series":
        items.append(f"the series output (CH1- to CH2+) up to {after.series_volts():g} V")
    if coupled and e.tracking == "parallel":
        items.append(f"the combined parallel current up to {after.parallel_amps():g} A")
    combined = ", in any combination" if items else ""
    ocps = {c: after.ocp(c) for c in (1, 2) if f"ch{c}_ocp" in e.raises}
    if ocps and e.tracking == "parallel":  # CH1's setting guards the output, CH2's is ignored
        ocps = {1: after.parallel_ocp()}
    for c, ocp in ocps.items():
        if ocp is not None:
            level = "off (it never trips)" if ocp >= OCP_OFF_AMPS else f"up to {ocp:g} A"
            items.append(f"CH{c} over-current protection {level}")
    return f"Allowing it opens: {', '.join(items)}{combined}."


def _question(request: str, e: LimitError, lasting: bool, channel: int, live: bool, in_force: dict) -> str:
    cap = Limits.from_env()
    if channel == 3:
        how_long = "This allows this one switch-on of CH3: switching it on again will ask again."
    elif not lasting:
        how_long = "This only stores it: starting the program will ask again."
    else:
        how_long = (f"{_opens(e, in_force)} The approval lasts until the outputs have been switched on and are "
                    "all off again.")
    need = "".join(f", CH{c} OCP at or below {v:g} A" for c, v in ((1, cap.ch1_ocp), (2, cap.ch2_ocp))
                   if v is not None)
    return (f"spd3303x: {request}\n\n{e}. That is outside this project's cap "
            f"(CH1 {cap.ch1_volts:g} V / {cap.ch1_amps:g} A, CH2 {cap.ch2_volts:g} V / "
            f"{cap.ch2_amps:g} A{need}).\n{_state_line(e, channel, live)}\n{how_long}\n"
            f"Allow it? Answer within {APPROVAL_TTL_S // 60} minutes: a later answer does not count.")


def _not_approved(why: str) -> ToolError:
    return ToolError(f"{why}: above this project's cap, and the user did not approve it")


def _unchanged() -> str:
    """What a refusal may claim: a request never writes to the supply before its
    question, but an approval given earlier stays in force."""
    text = "nothing was changed on the supply"
    if _overrides:
        text += " (approvals already given still apply: see 'overrides' in spd_status)"
    return text


def _settings_in_the_way(raises: dict) -> str:
    """The SPD3303X_* settings that would have to be raised for `raises`; a
    volts or amps limit with the value this request needs it to be at least."""
    cap = Limits.from_env()
    needed: dict[str, float | None] = {}  # ordered, without repeats; None: an on/off setting

    def add(channel: int, what: str, value: float) -> None:
        own = f"SPD3303X_CH{channel}_MAX_{what}"  # takes precedence over the shared one
        name = own if os.environ.get(own) else f"SPD3303X_MAX_{what}"
        needed[name] = max(value, needed.get(name) or 0.0)

    for key, value in raises.items():
        if key == "ch3_enabled":
            needed["SPD3303X_CH3_ENABLED"] = None
        elif key in ("series_total", "parallel_total"):
            # the combined output is bounded by either channel's own limit
            what, limit, hw = (("VOLTS", cap.volts, HW_MAX_VOLTS) if key == "series_total"
                               else ("AMPS", cap.amps, HW_MAX_AMPS))
            for channel in (1, 2):
                if limit(channel) < min(value, hw):
                    add(channel, what, min(value, hw))
        elif getattr(cap, key) is not None and getattr(cap, key) < value:  # ch1_volts, ch2_amps, ch1_ocp, ...
            add(int(key[2]), key.rsplit("_", 1)[1].upper(), value)
    # no value for a required OCP: "at least x A" would read as advice to loosen it
    return ", ".join(name if value is None or name.endswith("_OCP") else
                     f"{name} (this request needs at least {value:g} {'V' if name.endswith('VOLTS') else 'A'})"
                     for name, value in needed.items())


def _unreadable(why: str, detail: str) -> ToolError:
    return ToolError(f"{why}: above this project's cap. The answer to the approval prompt could not "
                     f"be read ({detail}), so it is not an approval, and {_unchanged()}. The approval "
                     "form's 'allow' must be a JSON true or false. Make the request again to be asked again; if "
                     "this happens again, the client is sending something else, so stop retrying and tell the user.")


def _could_not_ask(why: str, raises: dict, error: object) -> ToolError:
    """The refusal when there is no answer to go by. Claude reads it and passes
    it on, so it says what the user can do and that Claude must not."""
    ocp = ("For the required OCP the usual remedy is to set OCP at or below the required level with "
           "spd_ocp and ask again; loosening the requirement is the user's decision. "
           if any(key.endswith("_ocp") for key in raises) else "")
    return ToolError(
        f"{why}: above this project's cap, and the client could not ask the user to approve it "
        f"({error}), so it is refused and {_unchanged()}. In the way: "
        f"{_settings_in_the_way(raises)}. {ocp}Only the user can raise this project's cap: it is set by the "
        "SPD3303X_* environment settings in this client's MCP server configuration, and only the user "
        "may change them. In Claude Code: in their own terminal, by giving this project its own local-scope spd3303x entry (claude mcp add "
        "spd3303x -s local ...) and reconnecting with /mcp. That entry replaces the user-scope one, "
        "so it must repeat every other SPD3303X_* setting the project needs (serial or host, OCP "
        "requirement, CH3 lock); an existing local entry has to be removed first (claude mcp remove "
        "spd3303x -s local). The full command is in docs/mcp-tools.md under \"Caps per project\". "
        "Claude must not run these commands or change the cap by any other route.")


async def _allow(raises: dict, tracking: str | None, lasting: bool, once: dict, epoch: int,
                 in_force: dict) -> None:
    """Apply an approval: for as long as approvals last, or for this call only."""
    if lasting:
        await anyio.to_thread.run_sync(_grant, raises, tracking, epoch, in_force)  # not on the event loop
        return
    if epoch != _epoch:  # _run checks again under _lock
        raise _cancelled()
    for key, value in raises.items():
        once[key] = (once.get(key) or value) if key == "ch3_enabled" else max(once.get(key, 0.0), value)


def _ask_by_result(ctx: Context, message: str, record: dict) -> InputRequiredResult:
    """Ask the 2026-07-28 way: hand the question to the client, which makes the
    call again with the answer. `record` is what the question was about; the
    SDK seals it and binds it to this tool and these arguments."""
    caps = ctx.client_capabilities
    form = caps.elicitation if caps is not None else None
    # A bare `elicitation: {}` means form support; url-only does not.
    if form is None or (form.form is None and form.url is not None):
        # ask anyway and the client fails the call itself, without our text
        raise _could_not_ask(record["why"], record["raises"], "the client did not declare form elicitation")
    now = time.monotonic()
    for old in [i for i, asked_at in _pending.items() if now - asked_at > APPROVAL_TTL_S]:
        del _pending[old]  # its request_state has expired
    record["id"] = secrets.token_hex(16)
    _pending[record["id"]] = now
    params = ElicitRequestFormParams(message=message, requested_schema=render_elicitation_schema(Approval))
    return InputRequiredResult(input_requests={_ANSWER_KEY: ElicitRequest(params=params)},
                               request_state=json.dumps(record))


def _read_answer(ctx: Context) -> dict:
    """On a retry: the record of the question, if the user said yes to it.
    Anything else is refused. The SDK has already rejected a request_state
    that is forged, expired, from before a restart, or for another call."""
    unusable = ToolError("this approval answer does not belong to a question the server is waiting "
                         f"on, so it is ignored and {_unchanged()}. Make the request again to be "
                         "asked again.")
    if ctx.request_state is None:  # the SDK passes answers that carry no state
        raise unusable
    try:
        record = json.loads(ctx.request_state)
        del _pending[record["id"]]
    except (ValueError, TypeError, KeyError):
        raise unusable from None
    answer = (ctx.input_responses or {}).get(_ANSWER_KEY)
    if not isinstance(answer, ElicitResult):
        raise _unreadable(record["why"], "no answer came back")
    if answer.action != "accept":
        raise _not_approved(record["why"])
    try:
        allow = Approval.model_validate(answer.content).allow
    except ValidationError:
        raise _unreadable(record["why"], "it did not match the approval form") from None
    if not allow:
        raise _not_approved(record["why"])
    return record


async def _with_approval(ctx: Context, request: str, action: Callable[[SPD3303X], dict],
                         lasting: bool = True,
                         answered: Callable[[], None] | None = None, *, channel: int,
                         live: bool = False) -> dict | InputRequiredResult:
    """Run `action`; if it is over the cap, ask the user (not Claude) to allow
    it, and on approval raise the cap as far as needed and run it again.
    lasting=False approves this one call only (storing a timer step powers
    nothing: starting the program asks again; CH3 cannot be seen to go off, so
    its approval covers one switch-on). `channel` is the one the request is
    about, `live` whether the action changes what an output already on gives.

    From protocol 2026-07-28 asking ends this call with an InputRequiredResult,
    and the answer arrives in a new call that starts here again. What it grants
    is what the question described, taken from the sealed record, never from
    the state of the supply at retry time.

    At most MAX_ASKS questions; after the last approval the action still runs
    once. If it is then still over the cap the request fails, and approvals
    already given stay, as for any other request that fails after one.

    `answered` is called on the event loop when an elicitation/create prompt
    has been answered."""
    version = ctx.protocol_version
    by_result = version is not None and is_version_at_least(version, _INPUT_REQUIRED_VERSION)
    once: dict = {}
    asked = 0
    epoch = _epoch  # now; later, _epoch when the last question was worked out
    if by_result and (ctx.request_state is not None or ctx.input_responses is not None):
        record = _read_answer(ctx)
        once, asked, epoch = record["once"], record["asks"], record["epoch"]
        await _allow(record["raises"], record["tracking"], lasting, once, epoch, record["in_force"])
    while True:
        try:
            return await anyio.to_thread.run_sync(_run, action, once, epoch)
        except LimitError as e:
            if asked >= MAX_ASKS:
                raise ToolError(f"{e}: still above the cap after {MAX_ASKS} approvals, so it is refused and "
                                f"{_unchanged()}") from e
            epoch = e.epoch
            in_force = _in_force(e.tracking)  # what the question counts
            message = _question(request, e, lasting, channel, live, in_force)
            asked += 1
            if by_result:
                return _ask_by_result(ctx, message, {"why": str(e), "raises": e.raises,
                                                     "tracking": e.tracking, "once": once, "asks": asked,
                                                     "epoch": epoch, "in_force": in_force})
            # both clocks: monotonic stops while a Mac sleeps, the wall clock can be set back
            asked_at, asked_wall = time.monotonic(), time.time()
            try:
                answer = await ctx.elicit(message, Approval)
            except ValueError as err:  # the SDK: an answer came, but not one it can read
                raise _unreadable(str(e), "it did not match the approval form") from err
            except Exception as err:
                raise _could_not_ask(str(e), e.raises, err) from err
            if answered is not None:
                answered()
            if answer.action != "accept" or not answer.data.allow:
                raise _not_approved(str(e))
            # (on 2026-07-28 the sealed state expires instead)
            if max(time.monotonic() - asked_at, time.time() - asked_wall) > APPROVAL_TTL_S:
                raise ToolError(f"{e}: above this project's cap. The answer to the approval prompt came more "
                                f"than {APPROVAL_TTL_S // 60} minutes after the question, so it does not "
                                f"count, and {_unchanged()}. Make the request again to be asked again.")
            await _allow(e.raises, e.tracking, lasting, once, epoch, in_force)


async def _explain_rejected_state(ctx, call_next):
    """The SDK refuses a request_state it cannot verify before any tool runs,
    with a bare protocol error. Say what that means for a tool call."""
    try:
        return await call_next(ctx)
    except MCPError as e:
        if ctx.method != "tools/call" or (e.data or {}) != {"reason": "invalid_request_state"}:
            raise
        unchanged = _unchanged()
        text = (f"The approval could not be used: it expired (a prompt is good for {APPROVAL_TTL_S // 60} "
                "minutes), the server restarted, or the answer was for a different request. "
                f"{unchanged[0].upper()}{unchanged[1:]}. Make the request again to be asked again.")
        return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


async def _reject_unknown_arguments(ctx, call_next):
    """The SDK drops an argument a tool does not have, so a misspelled
    expect_volts or abort_amps would silently not apply. Refuse the call."""
    if ctx.method == "tools/call":
        params = ctx.params or {}
        name, arguments = params.get("name"), params.get("arguments")
        if isinstance(arguments, Mapping):
            tool = next((t for t in await mcp.list_tools() if t.name == name), None)
            if tool is not None:
                valid = tool.input_schema.get("properties", {})
                unknown = [a for a in arguments if a not in valid]
                if unknown:
                    text = (f"{name}: unknown argument(s) {', '.join(map(repr, unknown))}, so the call is refused "
                            "and nothing was sent to the supply. Valid arguments: "
                            f"{', '.join(valid) or 'none'}.")
                    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)
    return await call_next(ctx)


mcp.middleware.insert(0, _explain_rejected_state)  # outside the SDK's request_state check
mcp.middleware.insert(0, _reject_unknown_arguments)


@mcp.tool(annotations=READ_ONLY)
def spd_identify() -> dict:
    """Identify the supply: manufacturer, model, serial number, firmware and
    hardware version, 'connection' (usb:<serial> or tcp:<host>:<port>) and
    'selected_by', how that link was chosen for this call: 'explicit host',
    'explicit usb', 'explicit lan', 'auto: usb', 'auto: lan (not on USB)',
    'auto: lan (no serial set)' or 'auto: usb (no host set)'."""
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
    'cap', approved 'overrides' and the effective 'limits', and 'link': the
    'connection' used for this call and 'selected_by', how it was chosen (see
    spd_identify). A field that could not be read is null and listed under
    'errors'."""
    with supply() as psu:
        out = psu.snapshot()
        out["cap"] = Limits.from_env().to_dict()
        out["overrides"] = dict(_overrides) if _overrides else None
        return out


def _output_state(psu: SPD3303X, channel: int) -> dict:
    try:
        st = psu.status()
        cs = st.channel(channel)
    except Exception:  # the readings are still good
        return {"output": None, "mode": None}
    state = {"output": cs.output, "mode": cs.mode if cs.output else None}
    if cs.output and st.tracking == "parallel":
        state["note"] = ("parallel mode: the CV/CC flag is not reliable here (CH2's reads CC whenever it is on, "
                         "and CH1's can read CC below its limit)")
    return state


@mcp.tool(annotations=READ_ONLY)
def spd_measure(channel: Channel, count: Count = 1, interval_s: Interval = 0.0,
                include_readings: bool = False) -> dict:
    """Read the live output of CH1 or CH2 `count` times (1-600), `interval_s`
    apart, and return mean/min/max/stdev of volts, amps and watts. Blocks for
    count * interval_s, at most 300 s; the supply is released between spaced
    readings, so other tools (such as spd_all_off) can run meanwhile.
    include_readings adds each timestamped reading. Current readings have 1 mA
    resolution and are approximate at a few mA. 'output' says whether the
    channel was on at the last reading and 'mode' CV or CC (null when off);
    both are null if the status could not be read. In parallel mode the CV/CC
    flag is not reliable, and a note says so."""
    if not 1 <= count <= 600:
        raise ToolError("count must be 1-600")
    if not 0 <= interval_s <= 60 or count * interval_s > 300:
        raise ToolError("interval_s must be 0-60 and count * interval_s at most 300 s")
    readings = []
    state: dict = {}
    if not interval_s:
        with supply() as psu:
            readings = [psu.measure(channel) for _ in range(count)]
            state = _output_state(psu, channel)
    else:
        for i in range(count):
            if i:
                time.sleep(interval_s)
            with supply() as psu:
                readings.append(psu.measure(channel))
                if i == count - 1:
                    state = _output_state(psu, channel)
    out = {"channel": f"CH{channel}", "summary": summarize(readings), **state}
    if state["output"] is False:
        out["note"] = "the output is off: these are readings of an output that is switched off"
    if include_readings:
        out["readings"] = [vars(r) for r in readings]
    return out


def _and_output(psu: SPD3303X, channel: int, result: dict) -> dict:
    """`result` of a change that was made and confirmed, with the output state.
    Failing to read that must not turn the change into an error."""
    try:
        result["output"] = psu.status().channel(channel).output
    except Exception as e:
        result["output"] = None
        result["warning"] = f"the setting was applied and confirmed, but the output state could not be read ({e})"
    return result


@mcp.tool(annotations=POWERS_LOAD)
async def spd_set(channel: Channel, ctx: Context, volts: Volts | None = None,
                  amps: Amps | None = None) -> dict | InputRequiredResult:
    """Set the voltage and/or current-limit setpoint of CH1 or CH2; omitted ones
    are left alone. Both are checked against the limits before either is sent,
    and each is read back. Above this project's cap the user is asked directly
    to approve. If the output is already on this changes what the load gets
    immediately (a lowered current limit is applied first). In series or
    parallel mode set CH1 only: CH2 follows, and CH1 must then satisfy both
    channels' limits. Values are per channel: in series mode the output gets
    twice `volts`, in parallel mode up to twice `amps`. In series mode at most
    30 V per channel (60 V across the output), which no approval can exceed.
    Returns the channel's setpoints and output state ('output' is null, with a
    warning, if it could not be read after the change)."""
    if volts is None and amps is None:
        raise ToolError("give volts and/or amps")
    parts = [f"{volts:g} V" if volts is not None else "", f"{amps:g} A current limit" if amps is not None else ""]

    def action(psu: SPD3303X) -> dict:
        v, a = psu.set_channel(channel, volts, amps)
        return _and_output(psu, channel, {"channel": f"CH{channel}", "set_volts": v, "set_amps": a})

    return await _with_approval(ctx, f"set CH{channel} to {' and '.join(p for p in parts if p)}", action,
                                channel=channel, live=True)


async def _switch_off(channel: int, action: Callable[[SPD3303X], dict]) -> dict:
    """spd_output and spd_timer with on=false: stop a soft start on the channel
    at once, then wait for the supply and switch off. It still runs after a
    cancel."""
    if channel in _off_requests:  # not CH3, which no soft start drives
        _off_requests[channel] += 1
    stopped = _ramps_stopped_by_off

    def run(psu: SPD3303X) -> dict:
        # While coupled the driver refuses CH2's own switch. If this request
        # stopped the ramp that had both channels on, it has nothing left to do.
        if channel == 2 and _ramps_stopped_by_off != stopped:
            st = psu.status()
            if st.tracking in ("series", "parallel") and not st.any_output_on:
                note = f"{st.tracking} mode: the soft start was stopped, and CH1 and CH2 read off"
                if psu.transport.identity_warning:
                    note += f"; {psu.transport.identity_warning}"
                return {"channel": "CH2", "output": False, "confirmed": True, "note": note}
        return action(psu)

    return await anyio.to_thread.run_sync(_run, run, None, None, False, OFF_WAIT_S, limiter=_off_limiter)


@mcp.tool(annotations=POWERS_AGAIN)
async def spd_output(channel: AnyChannel, on: bool, ctx: Context,
                     expect_volts: Unchecked | None = None,
                     expect_amps: Unchecked | None = None) -> dict | InputRequiredResult:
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
    timer program, switching on resumes it, so its steps are checked too.
    Passing expect_volts or expect_amps is refused while that channel has a
    timer program paused or running: stop the timer first (spd_timer off or
    spd_all_off) or leave them out. A CH3 switch-on that cannot be confirmed
    is sent OFF again, and the error says CH3 may be on. Where the project has
    CH3 disabled, each switch-on of it asks the user. Switching off CH1 or CH2
    also stops a spd_ramp running on it (in series or parallel mode, from
    either channel). Another channel's switch-off waits for a running ramp to
    end; spd_all_off does not. Switching off a channel whose timer is running
    only pauses the program, and the reply says so. Over a LAN link where the
    unit's identity cannot be confirmed, a switch-off is still sent and the
    reply says so; if another unit answers there, nothing is sent and the call
    fails. With on false, expect_volts
    and expect_amps are ignored, whatever their value, and the reply says so."""
    if not on:
        result = await _switch_off(channel, lambda psu: psu.output(channel, False))
        given = [name for name, value in (("expect_volts", expect_volts), ("expect_amps", expect_amps))
                 if value is not None]
        if given:
            ignored = f"{' and '.join(given)} ignored: they are only checked when switching on"
            result["note"] = "; ".join(filter(None, (result.get("note"), ignored)))
        return result
    _check_expected(expect_volts, expect_amps)

    def action(psu: SPD3303X) -> dict:
        return psu.output(channel, on, expect_volts, expect_amps)

    return await _with_approval(ctx, f"switch CH{channel} on", action, lasting=channel != 3,
                                channel=channel)


# spd_all_off stops a running ramp through its check, so it does not wait for
# the ramp's end. 60 s keeps one tool call from holding the supply longer than
# a client is likely to wait.
RAMP_MAX_S = 60


@mcp.tool(annotations=POWERS_AGAIN)
async def spd_ramp(channel: Channel, volts: Volts, amps: Amps, seconds: RampSeconds, ctx: Context,
                   abort_amps: AbortAmps | None = None, steps: RampSteps | None = None) -> dict | InputRequiredResult:
    """Soft start: switch CH1 or CH2 on at 0 V with current limit `amps`, then
    raise the voltage to `volts` in equal steps over `seconds` (2-60; about
    one step a second unless `steps` is given), measuring at each step. Use it
    for the first power-up of old or unknown equipment, or loads with large
    capacitors: a fault shows as current at a low voltage, and there is no
    switch-on surge to trip over-current protection. It stops and switches the
    output off if the current exceeds `abort_amps`, if the channel sits in its
    current limit at two steps in a row, or if the output goes off (an OCP
    trip). If the output cannot be confirmed off after a stop, the call is an
    error that says so. On success the output is left on at `volts`; if reading
    back fails after a completed ramp, the reply still says it is on. `steps`
    is 2 to 200. The output must be off
    first, with no paused timer program. Checked like spd_set plus spd_output (above this project's cap the
    user is asked directly). The reply has the step log (set and measured
    volts, amps, CV/CC). In series or parallel mode ramp CH1; `volts` and
    `amps` are per channel (series: the output gets twice `volts`). Refused
    while 'Over current protect!' is on the screen; stops if still running
    10 s after its planned end (the last step is not stopped for that).
    Cancelling the call, a client disconnect, a server shutdown, spd_all_off, or spd_output or spd_timer
    with on false for this channel (either channel in series or parallel mode)
    stops a running ramp and switches the output off; any reply is then an
    error. After the ramp's last check, just before it ends, a cancel,
    disconnect or shutdown is too late: the output stays on at `volts`."""
    if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) and seconds > RAMP_MAX_S:
        raise ToolError(f"seconds must be at most {RAMP_MAX_S} here; split a longer ramp, or use the CLI")
    started = _epoch  # when the request was made, so that no later spd_all_off is missed
    offs = dict(_off_requests)  # likewise, and again once a prompt is answered

    def action(psu: SPD3303X) -> dict:
        def check() -> None:
            global _ramps_stopped_by_off
            if _stopping.is_set():
                raise SupplyError("the server is shutting down")
            if _epoch != started:
                raise SupplyError("spd_all_off was called")
            # the mode the ramp's last status read showed
            for c in (channel,) if psu.last_tracking == "independent" else (1, 2):
                if _off_requests[c] != offs[c]:
                    _ramps_stopped_by_off += 1
                    raise SupplyError(f"a switch-off request for CH{c} was made")
            anyio.from_thread.check_cancelled()

        return psu.ramp(channel, volts, amps, seconds, steps=steps, abort_amps=abort_amps,
                        max_seconds=RAMP_MAX_S, check=check)

    return await _with_approval(ctx, f"soft-start CH{channel} to {volts:g} V, {amps:g} A limit, over "
                                     f"{seconds:g} s", action, answered=lambda: offs.update(_off_requests),
                                channel=channel)


def spd_all_off() -> dict:
    """Switch CH1, CH2 and CH3 off, stop any timer program (which would
    otherwise resume at the next switch-on), and confirm CH1 and CH2 read off.
    Ends any approvals above the cap, and cancels any approval prompt still
    open: a later yes to it grants and runs nothing. It stops a soft start that
    is running in this server, within about a second. Requests still waiting
    for the supply that would set a setpoint or OCP, switch on, store a timer
    step, start a timer or soft start, recall a memory or change the tracking
    mode are cancelled. Waiting spd_save, spd_display, spd_lan_config and
    read-only calls still run. Over a LAN link where the unit's identity cannot
    be confirmed (no usable reply to *IDN?), OFF is sent all the same and the
    reply says so; if another unit answers there, nothing is sent and the call
    fails. Over a LAN connection that cannot be reached it
    gives up after about 30 s (about a minute if the supply accepts connections
    but does not answer; with an approval in force about 45 s and 80 s) and
    says to use another connection or the front panel."""
    _cancel_questions()  # at once, not after waiting for the supply
    ended = False
    try:
        # turning off needs no limits, so a bad setting cannot block it; wait
        # longer than other calls for one in progress (a LAN reconnect) to end
        with supply(Limits(), wait_s=OFF_WAIT_S, off=True) as psu:
            try:
                result = psu.all_off()
            finally:
                # under _lock; again, for questions asked while this waited
                _cancel_questions()
                _clear_overrides()
                ended = True
    finally:
        if not ended:  # the supply could not be had
            _cancel_questions()  # including those asked while this waited
            _clear_overrides()
    if result is not None:
        result["overrides"] = "cleared"
    return result


# The tool is async so that the epoch moves, and a running ramp stops, without
# waiting for a worker thread; the rest runs on a thread from _off_limiter.
async def _all_off_tool() -> dict:
    _cancel_questions()
    return await anyio.to_thread.run_sync(spd_all_off, limiter=_off_limiter)


_all_off_tool.__name__ = "spd_all_off"  # the SDK names the input schema after it
mcp.add_tool(_all_off_tool, name="spd_all_off", description=spd_all_off.__doc__, annotations=SAFE_CHANGE)


@mcp.tool(annotations=POWERS_LOAD)
def spd_tracking(mode: Literal["independent", "series", "parallel"]) -> dict:
    """Set the channel coupling. Series: CH2 follows CH1 and the output is
    across CH1- and CH2+ (the outermost terminals; the supply links CH1+ to
    CH2- inside, so no jumper) at up to 60 V. Parallel: the channels share the
    load at up to 6.4 A, output on CH1, and CH2's terminals are live too. Never
    choose parallel mode with a wire from CH1- to CH2+ (series wiring on
    supplies without the internal link): in parallel mode it shorts CH2.
    Refused while CH1 or CH2 is on or a timer program is paused. Ends any
    approvals above the cap."""
    epoch = _epoch
    with supply() as psu:
        if epoch != _epoch:  # as in _run
            raise _cancelled()
        approved = bool(_overrides)
        result = psu.set_tracking(mode).to_dict()
        # an approval was worked out for the old mode (series doubles CH1's volts)
        _clear_overrides()
        if approved:
            result["overrides"] = "cleared"
    return result


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_save(slot: Slot) -> dict:
    """Store both channels' setpoints, OCP settings, timer steps and the
    tracking mode in memory slot 1-5, overwriting it (not output states)."""
    with supply() as psu:
        psu.save(slot)
        return {"saved": slot, "note": "sent; the supply does not acknowledge a save, so it is unconfirmed"}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
def spd_recall(slot: Slot) -> dict:
    """Load memory slot 1-5: both channels' setpoints, OCP settings, timer
    steps and the tracking mode, replacing the current ones. Refused while CH1
    or CH2 is on or a timer program is paused. Returns the recalled setpoints,
    OCP and mode, and says when nothing changed (the slot may be empty). A
    warning says what breaks the limits: switching on will be refused, or ask
    for approval where the user can allow it, until they are corrected. If
    reading back fails after the recall was sent, CH1 and CH2 are switched off (CH3, which a
    recall does not change, is left alone); if an output reads on after the
    recall, everything is switched off, CH3 included. Approvals above the cap
    end if the recall fails after it was sent, or changes the tracking mode. A
    recall refused before anything is sent, or one that leaves the mode as it
    was, keeps them, and they apply to the recalled values as the cap does."""
    epoch = _epoch
    with supply() as psu:
        if epoch != _epoch:  # as in _run
            raise _cancelled()
        approved = bool(_overrides)
        sent = False  # True once *RCL may have reached the supply
        write = psu.write

        def watched(cmd: str) -> None:
            nonlocal sent
            sent = sent or cmd.startswith("*RCL")
            write(cmd)

        psu.write = watched
        try:
            result = psu.recall(slot)
        except BaseException:
            if sent:  # it may have changed the tracking mode before it failed
                _clear_overrides()
            raise
        # the driver has read the mode before and after
        if result.get("tracking_changed"):
            _clear_overrides()
            result["overrides"] = "cleared (the tracking mode changed)"
            _recheck_recall(psu, result, approved)
    return result


def _recheck_recall(psu: SPD3303X, result: dict, approved: bool) -> None:
    """The driver checked the recalled settings with approvals that have now
    ended: check them against the plain cap."""
    psu.limits = Limits.from_env()
    try:
        problems = psu.recall_warnings(psu.status())
    except Exception as e:
        result["note"] = "; ".join(filter(None, (result.get("note"),
                                   f"the settings could not be checked against this project's cap again ({e})")))
        return
    if not problems:
        result.pop("warning", None)
        return
    ended = "the approvals ended with this recall, and " if approved else ""
    result["warning"] = (f"the recalled settings break this project's cap ({'; '.join(problems)}); {ended}"
                         "switching on will be refused, or ask for approval where the user can allow it, "
                         "until they are corrected")


@mcp.tool(annotations=POWERS_LOAD)  # raising or disarming it takes a protection away
async def spd_ocp(channel: Channel, amps: OcpAmps, ctx: Context) -> dict | InputRequiredResult:
    """Set CH1's or CH2's over-current protection: the supply switches the
    output off itself when the current reaches `amps` (0.001-3.5 A; 3.5 A, the
    default, is above the 3.2 A maximum and never trips). Independent of this
    computer, so it protects the load even if the connection fails. Set it
    above the current the load normally draws, including its inrush. A trip
    leaves 'Over current protect!' on the display until the user presses a
    front-panel arrow key. Read the setting from spd_status. In parallel mode
    CH1's setting guards the combined output and CH2's is ignored, so CH1's
    must meet both channels' requirements. If this
    project requires OCP (spd_status 'cap', ch1_ocp/ch2_ocp), CH1 and CH2 only
    switch on with it at or below that, and raising it above while the output
    is on asks the user. The setting survives a power cycle: set it back to
    3.5 A when finished if that is how it was found."""
    def action(psu: SPD3303X) -> dict:
        return _and_output(psu, channel, {"channel": f"CH{channel}", "ocp_amps": psu.set_ocp(channel, amps)})

    return await _with_approval(ctx, f"set CH{channel} over-current protection to {amps:g} A "
                                     "while the output is on", action, channel=channel, live=True)


@mcp.tool(annotations=READ_ONLY)
def spd_timer_get(channel: Channel) -> dict:
    """The five steps of CH1's or CH2's timer program (volts, amps, seconds),
    and whether the timer is off, running or paused."""
    with supply() as psu:
        cs = psu.status().channel(channel)
        state = ("running" if cs.output else "paused") if cs.timer else "off"
        return {"channel": f"CH{channel}", "timer": state, "steps": psu.timer_steps(channel)}


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True,
                                      openWorldHint=False))
async def spd_timer_set(channel: Channel, step: TimerStep, volts: Volts, amps: Amps,
                        seconds: TimerSeconds, ctx: Context) -> dict | InputRequiredResult:
    """Store one step of CH1's or CH2's timer program, overwriting it: the
    voltage and current limit to apply, and for how long (whole seconds,
    0-10000). Steps run in order when the timer starts; give unused steps 0 s.
    Checked against the limits like a setpoint (above this project's cap the
    user is asked directly). Refused while that channel's timer is on."""
    def action(psu: SPD3303X) -> dict:
        return {"channel": f"CH{channel}", **psu.set_timer_step(channel, step, volts, amps, seconds)}

    return await _with_approval(ctx, f"store CH{channel} timer step {step}: {volts:g} V, {amps:g} A "
                                     f"for {seconds} s", action, lasting=False, channel=channel)


@mcp.tool(annotations=POWERS_AGAIN)
async def spd_timer(channel: Channel, on: bool, ctx: Context) -> dict | InputRequiredResult:
    """Start or stop CH1's or CH2's timer program. Starting switches the output
    on by itself and steps through the program, then switches it off at the
    end: confirm with the user what is wired, as for spd_output. Every step is
    checked against the limits first (above this project's cap the user is
    asked directly). Independent mode only. Stopping switches the output off,
    and stops a spd_ramp running on that channel."""
    def action(psu: SPD3303X) -> dict:
        return psu.timer(channel, on)

    if not on:
        return await _switch_off(channel, action)
    return await _with_approval(ctx, f"start CH{channel}'s timer program", action, channel=channel)


@mcp.tool(annotations=SAFE_CHANGE)
def spd_display(channel: Channel, waveform: bool | None = None, select: bool = False) -> dict:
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
    An address of 0.0.0.0 with DHCP on means no link or no DHCP lease. An error
    when the supply answers none of the queries."""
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


def _stop(signum: int, frame: object) -> None:
    """SIGTERM/SIGINT/SIGHUP. Runs on the event-loop thread, so it must not block: a
    thread waits for the call that holds the supply (a soft start sees
    _stopping and switches its output off) and then ends the process. Nothing is
    switched off here: an output that was on before stays on."""
    global _stop_seen
    if _stop_seen:
        return
    _stop_seen = True
    _stopping.set()

    def leave() -> None:
        _lock.acquire(timeout=STOP_WAIT_S)
        os._exit(128 + signum)

    threading.Thread(target=leave, daemon=True).start()


def main() -> None:
    try:
        Limits.from_env()  # refuse to start with a malformed or misspelled setting
        choose_link()  # or with a connection setting that no call could use
    except (SupplyError, TransportError) as e:
        print(f"spd3303x-mcp: {e}", file=sys.stderr)
        sys.exit(2)
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, _stop)
    anyio.run(_serve)


async def _serve() -> None:
    # The SDK reads stdin and writes the replies on threads of AnyIO's default
    # limiter, which every sync tool shares: with 40 calls asleep or waiting, a
    # stop would not even be read. So that limiter gets no bound.
    anyio.to_thread.current_default_thread_limiter().total_tokens = math.inf
    await mcp.run_stdio_async()


if __name__ == "__main__":
    main()
