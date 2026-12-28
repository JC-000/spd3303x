"""Driver for the Siglent SPD3303X / SPD3303X-E programmable DC supply.

The supply never acknowledges a command and silently ignores an out-of-range
setpoint, so every change here is validated before it is sent and read back
(or confirmed from SYST:STAT?) afterwards. See docs/protocol-notes.md.
"""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import math
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Literal

from .firmware import split_firmware
from .transport import OFF_LINE, NoReply, NotSent, Transport, Unreachable, WrongUnit

HW_MAX_VOLTS = 32.0
HW_MAX_AMPS = 3.2
HW_MAX_SERIES_VOLTS = 60.0  # across the series output, so 30 V per channel
# BENCH X5: whether the supply itself refuses more than 30 V per channel in series mode has not been checked.
CH3_VOLTS = (2.5, 3.3, 5.0)  # selected by the front-panel switch; not readable remotely
OCP_OFF_AMPS = 3.5  # the default OCP setting, above the 3.2 A maximum: never trips
RAMP_GRACE_S = 10.0  # how far past its planned time a soft start may run before it stops
RAMP_CHECK_S = 0.2  # the longest a soft start waits between calls of its stop check
ALL_OFF_UNREACHABLE_S = 20.0  # all-off starts no command this long after entry while unreachable
TIMER_STEPS = 5
TIMER_MAX_S = 10000
# Every valid TIME:SET logs this error although the step is stored (verified).
_SPURIOUS_TIMER_ERROR = "-103,Invalid separator,TIME:SET"

Tracking = Literal["independent", "series", "parallel"]
_TRACK_CODE = {"independent": 0, "series": 1, "parallel": 2}
# SYST:STAT? bits 2-3 (verified on hardware): 01 independent, 11 series, 10 parallel
_TRACK_BITS = {0b01: "independent", 0b11: "series", 0b10: "parallel"}


ENV_VARS = frozenset({
    "SPD3303X_HOST", "SPD3303X_SERIAL", "SPD3303X_TRANSPORT", "SPD3303X_LOCK_FILE", "SPD3303X_CH3_ENABLED",
    "SPD3303X_MAX_VOLTS", "SPD3303X_MAX_AMPS",
    "SPD3303X_CH1_MAX_VOLTS", "SPD3303X_CH1_MAX_AMPS", "SPD3303X_CH2_MAX_VOLTS", "SPD3303X_CH2_MAX_AMPS",
    "SPD3303X_MAX_OCP", "SPD3303X_CH1_MAX_OCP", "SPD3303X_CH2_MAX_OCP",
})


class SupplyError(Exception):
    """The supply refused, ignored or could not confirm a request."""


class LimitError(SupplyError):
    """A request would exceed the configured or hardware limits.

    `raises` is set when only a configured limit is in the way: the Limits
    fields, and the values, that would permit the request (see Limits.raised).
    It is None for requests no limit change could allow (hardware maximum,
    negative or non-finite values)."""

    def __init__(self, message: str, raises: dict | None = None):
        super().__init__(message)
        self.raises = raises
        # The tracking mode the raises were worked out in (set by the MCP
        # server): series and parallel approvals mean something else in
        # another mode.
        self.tracking: str | None = None
        # The MCP server's all-off count when the request was refused.
        self.epoch: int | None = None
        # The outputs as they were then, for the approval prompt; None: could not be read.
        self.state: dict | None = None


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    if not raw.strip():
        raise SupplyError(f"${name} is set but empty: give a number, or remove it")
    try:
        value = float(raw)
    except ValueError as e:
        raise SupplyError(f"${name}={raw!r} is not a number") from e
    if not math.isfinite(value) or value < 0:
        raise SupplyError(f"${name}={raw!r} must be a finite number >= 0")
    return value


@dataclass
class Limits:
    """Software limits on top of the 32 V / 3.2 A hardware maximums.

    ch1/ch2 volts and amps bound the setpoints. In series or parallel mode CH2
    copies CH1, so CH1 setpoints must satisfy both channels' limits. The
    combined output uses both channels' terminals, so a volts limit below 32 V
    on either channel also bounds the combined series voltage, and an amps
    limit below 3.2 A on either channel the combined parallel current.
    series_total / parallel_total, when set (by an approval), replace those
    combined bounds. ch3_enabled=False refuses to switch CH3 on (its
    2.5/3.3/5 V level is set by a front-panel switch).

    These bound setpoints, not what flows: at a few mA the supply's real
    current limit was measured 1.8 mA above its setting."""

    ch1_volts: float = HW_MAX_VOLTS
    ch1_amps: float = HW_MAX_AMPS
    ch2_volts: float = HW_MAX_VOLTS
    ch2_amps: float = HW_MAX_AMPS
    ch3_enabled: bool = True
    # Over-current protection required before a switch-on: the channel's OCP
    # setting must be at or below this. None: no requirement.
    ch1_ocp: float | None = None
    ch2_ocp: float | None = None
    # Approved combined limits for series volts / parallel amps. None: derived
    # from the channel limits (see series_volts / parallel_amps).
    series_total: float | None = None
    parallel_total: float | None = None

    @classmethod
    def from_env(cls) -> "Limits":
        def pick(*names: str, hw: float) -> float:
            for n in names:
                v = _env_float(n)
                if v is not None:
                    return min(v, hw)
            return hw

        unknown = sorted(k for k in os.environ if k.startswith("SPD3303X_") and k not in ENV_VARS)
        if unknown:
            raise SupplyError(f"unknown setting {', '.join('$' + k for k in unknown)}; "
                              f"known: {', '.join(sorted(ENV_VARS))}")
        raw = os.environ.get("SPD3303X_CH3_ENABLED", "1").strip().lower()
        if raw in ("1", "true", "yes", "on"):
            ch3 = True
        elif raw in ("0", "false", "no", "off"):
            ch3 = False
        else:
            raise SupplyError(f"$SPD3303X_CH3_ENABLED={raw!r}: use 1/0, true/false, yes/no or on/off")
        def ocp(*names: str) -> float | None:
            for n in names:
                v = _env_float(n)
                if v is not None:
                    if not 0.001 <= v <= OCP_OFF_AMPS:
                        raise SupplyError(f"${n}={v:g}: OCP must be between 0.001 and {OCP_OFF_AMPS:g} A")
                    return v
            return None

        return cls(
            ch1_ocp=ocp("SPD3303X_CH1_MAX_OCP", "SPD3303X_MAX_OCP"),
            ch2_ocp=ocp("SPD3303X_CH2_MAX_OCP", "SPD3303X_MAX_OCP"),
            ch1_volts=pick("SPD3303X_CH1_MAX_VOLTS", "SPD3303X_MAX_VOLTS", hw=HW_MAX_VOLTS),
            ch1_amps=pick("SPD3303X_CH1_MAX_AMPS", "SPD3303X_MAX_AMPS", hw=HW_MAX_AMPS),
            ch2_volts=pick("SPD3303X_CH2_MAX_VOLTS", "SPD3303X_MAX_VOLTS", hw=HW_MAX_VOLTS),
            ch2_amps=pick("SPD3303X_CH2_MAX_AMPS", "SPD3303X_MAX_AMPS", hw=HW_MAX_AMPS),
            ch3_enabled=ch3,
        )

    def volts(self, ch: int) -> float:
        return self.ch1_volts if ch == 1 else self.ch2_volts

    def amps(self, ch: int) -> float:
        return self.ch1_amps if ch == 1 else self.ch2_amps

    def ocp(self, ch: int) -> float | None:
        return self.ch1_ocp if ch == 1 else self.ch2_ocp

    def series_volts(self) -> float:
        """Limit on CH1+CH2 in series: the lower channel limit if either is
        below the hardware maximum, unless an approval set series_total."""
        if self.series_total is not None:
            return self.series_total
        low = min(self.ch1_volts, self.ch2_volts)
        return low if low < HW_MAX_VOLTS else HW_MAX_SERIES_VOLTS

    def parallel_amps(self) -> float:
        """Limit on CH1+CH2 in parallel: the lower channel limit if either is
        below the hardware maximum (CH2's terminals carry the combined
        output too), unless an approval set parallel_total."""
        if self.parallel_total is not None:
            return self.parallel_total
        low = min(self.ch1_amps, self.ch2_amps)
        return low if low < HW_MAX_AMPS else 2 * HW_MAX_AMPS

    def parallel_ocp(self) -> float | None:
        """The OCP required of CH1 in parallel mode, where CH1's setting guards
        the combined output (CH2's is ignored) and both channels' terminals
        carry it: the stricter of the two requirements."""
        needs = [n for n in (self.ch1_ocp, self.ch2_ocp) if n is not None]
        return min(needs) if needs else None

    def to_dict(self) -> dict:
        return asdict(self)

    def raised(self, raises: dict) -> "Limits":
        """A copy with the given fields raised (never lowered), clamped to the
        hardware maximums. Used for approved overrides."""
        hw = {"ch1_volts": HW_MAX_VOLTS, "ch2_volts": HW_MAX_VOLTS, "ch1_amps": HW_MAX_AMPS, "ch2_amps": HW_MAX_AMPS}
        out = Limits(**asdict(self))
        # combined totals last: their floor is worked out from the raised channel limits
        totals = ("series_total", "parallel_total")
        for key, value in sorted(raises.items(), key=lambda kv: kv[0] in totals):
            if key == "ch3_enabled":
                out.ch3_enabled = out.ch3_enabled or bool(value)
            elif key in ("ch1_ocp", "ch2_ocp"):
                if getattr(out, key) is not None:  # no requirement stays no requirement
                    setattr(out, key, min(OCP_OFF_AMPS, max(getattr(out, key), float(value))))
            elif key == "series_total":
                out.series_total = min(HW_MAX_SERIES_VOLTS, max(out.series_volts(), float(value)))
            elif key == "parallel_total":
                out.parallel_total = min(2 * HW_MAX_AMPS, max(out.parallel_amps(), float(value)))
            elif key in hw:
                setattr(out, key, min(hw[key], max(getattr(out, key), float(value))))
            else:
                raise ValueError(f"unknown limit {key!r}")
        return out


class _Violations:
    """Collects the configured limits a request breaks, so that one LimitError
    (and one approval question) covers all of them. A hard failure, one no limit
    change could allow, is raised at once."""

    def __init__(self):
        self.messages: list[str] = []
        self.raises: dict = {}

    def check(self, fn: "Callable[[], float]") -> float | None:
        try:
            return fn()
        except LimitError as e:
            if e.raises is None:
                raise
            self.add(str(e), e.raises)
            return None

    def add(self, message: str, raises: dict) -> None:
        self.messages.append(message)
        for k, v in raises.items():
            self.raises[k] = (self.raises.get(k) or v) if k == "ch3_enabled" else max(self.raises.get(k, 0.0), v)

    def done(self) -> None:
        if self.messages:
            raise LimitError("; ".join(self.messages), self.raises)


def _setpoint_raises(ch: int, quantity: str, value: float, tracking: str) -> dict:
    """The Limits fields that would let `value` be set on `ch` (quantity is
    'volts' or 'amps'). Coupled modes copy CH1 to CH2, and the series voltage /
    parallel current total has its own bound (see Limits): raise it to twice
    the value, and no further."""
    if tracking not in ("series", "parallel"):
        return {f"ch{ch}_{quantity}": value}
    out = {f"ch1_{quantity}": value, f"ch2_{quantity}": value}
    if (tracking, quantity) == ("series", "volts"):
        out["series_total"] = 2 * value
    elif (tracking, quantity) == ("parallel", "amps"):
        out["parallel_total"] = 2 * value
    return out


@dataclass
class ChannelStatus:
    output: bool
    mode: Literal["CV", "CC"]
    timer: bool
    waveform_display: bool


@dataclass
class Status:
    raw: int
    tracking: Tracking | str
    ch1: ChannelStatus
    ch2: ChannelStatus

    @classmethod
    def decode(cls, raw: int) -> "Status":
        def bit(n: int) -> bool:
            return bool(raw >> n & 1)

        def ch(i: int) -> ChannelStatus:  # i = 0 for CH1, 1 for CH2
            return ChannelStatus(output=bit(4 + i), mode="CC" if bit(i) else "CV",
                                 timer=bit(6 + i), waveform_display=bit(8 + i))

        tracking = _TRACK_BITS.get(raw >> 2 & 0b11, f"unknown ({raw >> 2 & 0b11:02b})")
        return cls(raw, tracking, ch(0), ch(1))

    def channel(self, n: int) -> ChannelStatus:
        return self.ch1 if n == 1 else self.ch2

    @property
    def any_output_on(self) -> bool:
        return self.ch1.output or self.ch2.output

    def to_dict(self) -> dict:
        return {"raw": f"0x{self.raw:x}", "tracking": self.tracking,
                "ch1": asdict(self.ch1), "ch2": asdict(self.ch2)}


@dataclass
class Reading:
    t: float
    volts: float
    amps: float
    watts: float


def _check_value(name: str, value: float, hw_max: float, limit: float, unit: str,
                 raises: "Callable[[float], dict] | None" = None, series: bool = False) -> float:
    """Validate a setpoint and return it rounded to the supply's 1 mV / 1 mA
    grid. The rounded value is what gets sent, so that is what is checked.
    `series` (a voltage in series mode): the hardware maximum is half the
    series output's, which no approval can exceed."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise LimitError(f"{name} must be a finite number")
    v = round(value, 3)
    if v < 0:
        raise LimitError(f"{name} must be >= 0 {unit}")
    if series and v > HW_MAX_SERIES_VOLTS / 2 + 1e-9:
        raise LimitError(f"{name} {v:g} {unit} is above the {HW_MAX_SERIES_VOLTS / 2:g} V per channel the supply "
                         f"allows in series mode ({HW_MAX_SERIES_VOLTS:g} V across the output)")
    if v > hw_max + 1e-9:
        raise LimitError(f"{name} {v:g} {unit} is above the supply's {hw_max:g} {unit} maximum")
    if v > limit + 1e-9:
        raise LimitError(f"{name} {v:g} {unit} is above the limit of {limit:g} {unit}",
                         raises(v) if raises else None)
    return v


def _known_mode(st: "Status") -> None:
    """Refuse to change setpoints or switch on in a tracking mode the status
    register does not name: every check depends on knowing it."""
    if st.tracking not in _TRACK_CODE:
        raise SupplyError(f"the status register reports tracking mode {st.tracking}: refusing, since "
                          "the limit checks depend on the mode. Check the supply's front panel")


def _channel(ch: int, allowed: tuple[int, ...] = (1, 2)) -> int:
    if ch not in allowed:
        raise SupplyError(f"channel must be one of {', '.join(map(str, allowed))}, not {ch!r}")
    return ch


def _switch_off_call(method):
    """Run a switch-off inside transport.switching_off()."""
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self.transport.switching_off():
            return method(self, *args, **kwargs)
    return wrapper


def _off_when_not_on(method):
    """For methods taking (ch, on, ...): with on false it is a switch-off."""
    @functools.wraps(method)
    def wrapper(self, ch, on, *args, **kwargs):
        with contextlib.nullcontext() if on else self.transport.switching_off():
            return method(self, ch, on, *args, **kwargs)
    return wrapper


class _RampStop(Exception):
    """A soft start's stop check raised: stop, as opposed to a failure."""


@dataclass
class SPD3303X:
    transport: Transport
    limits: Limits = field(default_factory=Limits)
    settle_s: float = 0.1  # pause after each command; Siglent suggests 100 ms
    slow_write_s: float = 1.0  # a write slower than this: 'Over current protect!' is on screen
    # Set once this connection has sent anything that can power a load (OUTP
    # CHn,ON or TIME CHn,ON), whether or not the output is still on afterwards.
    energized: bool = False
    confirm_s: float = 1.5  # how long to wait for SYST:STAT? to show a change
    # The tracking mode at the last SYST:STAT? read: the mode any limit check
    # (and so any LimitError's `raises`) was worked out in.
    last_tracking: str | None = None

    def __enter__(self) -> "SPD3303X":
        return self

    def __exit__(self, *exc) -> None:
        self.transport.close()

    # ---- plumbing -------------------------------------------------------

    def write(self, cmd: str) -> None:
        """Send a command and wait until the supply has processed it. *OPC? is
        answered only after the commands before it, which normally takes
        milliseconds. While 'Over current protect!' is on screen each write
        takes ~2 s, and without this wait they pile up and a later query
        times out behind them (verified)."""
        with self.transport.switching_off() if OFF_LINE.fullmatch(cmd) else contextlib.nullcontext():
            self.transport.write(cmd)
            reply = self.transport.query("*OPC?")
        if reply.strip() != "1":
            raise SupplyError(f"*OPC? after {cmd!r} returned {reply!r}")
        time.sleep(self.settle_s)

    def query(self, cmd: str) -> str:
        return self.transport.query(cmd)

    def _try_write(self, cmd: str, problems: list[str] | None = None, attempts: int = 1) -> bool:
        """Best-effort write for clean-up paths: never raises, so the commands
        after it are still sent. Returns whether the supply confirmed it."""
        for attempt in range(attempts):
            try:
                self.write(cmd)
                return True
            except Exception as e:
                if attempt == attempts - 1 and problems is not None:
                    problems.append(f"{cmd}: {e}")
        return False

    @_switch_off_call
    def _off_and_confirm(self, ch: int, coupled: bool = False, timer: bool = False) -> tuple[str, str]:
        """Switch CH1/CH2 off on a clean-up path and say what is known: ("off" |
        "unconfirmed" | "on", text). Only "off" was read back as off. Both
        channels are checked when `coupled`, or when a status read here shows
        series, parallel or an unknown mode. `timer` stops the channel's timer
        too. Never raises an Exception.

        Time: an `Unreachable` ends the call at once, so a dead LAN costs one
        failed connection (15.3 s; 27.3 s at most). Lost replies are waited out:
        about 36 s at most (57 s with `timer`), and only a LAN link that keeps
        failing and recovering can stretch that (to about 200 s, 330 s)."""
        acked = off = gone = left = False  # left: an OFF may have left this computer
        refused: WrongUnit | None = None
        sends = 0  # rounds of OFF that were sent in full
        reading: list[str] = []  # what read on, at the last status that showed something on

        def write(cmd: str) -> bool:  # two attempts, one if the supply is unreachable
            nonlocal left
            for _ in range(2):
                try:
                    self.write(cmd)
                    left = True
                    return True
                except (Unreachable, WrongUnit):
                    raise
                except Exception:
                    left = True
            return False

        def send() -> bool:
            stopped = not timer or write(f"TIME CH{ch},OFF")
            return write(f"OUTP CH{ch},OFF") and stopped

        def read_back() -> bool:  # True: read back as off
            deadline = time.monotonic() + self.confirm_s
            while True:
                try:
                    st = self.status()
                    chans = (1, 2) if coupled or st.tracking != "independent" else (ch,)
                    on = [f"CH{c}" for c in chans if st.channel(c).output]
                    if timer and st.channel(ch).timer:
                        on.append(f"CH{ch}'s timer")
                    if on:
                        reading[:] = on
                    elif st.tracking in _TRACK_CODE:
                        return True
                except (Unreachable, WrongUnit):
                    raise
                except Exception:
                    pass  # no trustworthy status from this read
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.1)

        try:
            for _ in range(2):  # OFF again only if it read on
                acked = send() or acked
                sends += 1
                off = read_back()
                if off or not reading:
                    break
        except Unreachable:
            gone = True
        except WrongUnit as e:
            refused = e
        lost = "; the supply could not be reached" if gone else ""
        if refused:
            lost = f"; {refused}"
        warning = self.transport.identity_warning
        unsure = f"; {warning}" if warning else ""
        lost += unsure
        if off:
            return "off", f"CH{ch} has been switched off (confirmed){unsure}"
        if reading:  # a failed read does not undo "on"
            what = " and ".join(f"{name} STILL READS ON" for name in reading)
            return "on", (f"{what} after OFF was sent {'twice' if sends == 2 else 'once'}: switch "
                          f"{'it' if len(reading) == 1 else 'them'} off at the front panel{lost}")
        if refused and not left:
            return "unconfirmed", f"OFF was NOT sent to CH{ch}: check the front panel{lost}"
        if gone and not sends:
            lost += ", so OFF may not have got there"
        sent = (f"OFF was acknowledged for CH{ch}, but" if acked
                else f"OFF was sent to CH{ch} but not acknowledged, and")
        return "unconfirmed", f"{sent} its state could not be read back: check the front panel{lost}"

    def _float(self, cmd: str) -> float:
        reply = self.query(cmd)
        try:
            value = float(reply)
        except ValueError as e:
            raise SupplyError(f"{cmd} returned {reply!r}, not a number") from e
        if not math.isfinite(value):
            raise SupplyError(f"{cmd} returned {reply!r}, not a finite number")
        return value

    # ---- identity and state ---------------------------------------------

    def idn(self) -> dict:
        # 'Siglent Technologies,SPD3303X,<serial>,1.01.01.03.12R2 V6.3': the last
        # field is firmware and hardware version, separated by a space.
        parts = [p.strip() for p in self.query("*IDN?").split(",")] + ["", "", "", ""]
        maker, model, serial = parts[:3]
        firmware, hardware = split_firmware(" ".join(p for p in parts[3:] if p))
        return {"manufacturer": maker, "model": model, "serial": serial,
                "firmware": firmware, "hardware": hardware, **self.link()}

    def link(self) -> dict:
        """How the supply is reached, and how that was chosen."""
        return {"connection": self.transport.name,
                "selected_by": getattr(self.transport, "selected_by", "") or None}

    def status(self) -> Status:
        reply = self.query("SYST:STAT?")
        try:
            # BENCH X6: if the supply always answers with a 0x prefix, also reject replies without it here.
            st = Status.decode(int(reply, 16))
        except ValueError as e:
            raise SupplyError(f"SYST:STAT? returned {reply!r}") from e
        self.last_tracking = str(st.tracking)
        return st

    def error(self) -> str:
        """Pop one entry from the error queue ('+0, No error' when empty)."""
        return self.query("SYST:ERR?")

    def setpoints(self, ch: int) -> tuple[float, float]:
        _channel(ch)
        return self._float(f"CH{ch}:VOLT?"), self._float(f"CH{ch}:CURR?")

    def measure(self, ch: int) -> Reading:
        _channel(ch)
        t = time.time()
        return Reading(t, self._float(f"MEAS:VOLT? CH{ch}"), self._float(f"MEAS:CURR? CH{ch}"),
                       self._float(f"MEAS:POWE? CH{ch}"))

    def snapshot(self) -> dict:
        """Everything readable in one call: status, setpoints, live readings."""
        st = self.status()
        errors: list[str] = []
        silent, stopped = 0, None  # unanswered reads in a row; why reading stopped

        def read(name: str, fn: Callable):
            nonlocal silent, stopped
            if stopped:  # each further read would wait out the reply timeout
                errors.append(f"{name}: not read ({stopped})")
                return None
            try:
                value = fn()
            except Exception as e:
                errors.append(f"{name}: {e}")
                silent = silent + 1 if isinstance(e, NoReply) else 0
                if isinstance(e, Unreachable):
                    stopped = "the supply could not be reached"
                elif isinstance(e, NotSent):  # each further read would ask *IDN? again
                    stopped = "the unit's identity is not confirmed"
                elif silent == 2:
                    stopped = "two reads in a row went unanswered"
                return None
            silent = 0
            return value

        def number(ch: int, field_name: str, cmd: str) -> float | None:
            return read(f"CH{ch} {field_name}", lambda: self._float(cmd))

        out = {"link": self.link(), "tracking": st.tracking, "status_raw": f"0x{st.raw:x}",
               "selected": read("selected", self.selected), "channels": {}}
        for ch in (1, 2):
            cs = st.channel(ch)
            out["channels"][f"CH{ch}"] = {
                "output": cs.output, "mode": cs.mode if cs.output else None,
                "set_volts": number(ch, "set_volts", f"CH{ch}:VOLT?"),
                "set_amps": number(ch, "set_amps", f"CH{ch}:CURR?"),
                "volts": number(ch, "volts", f"MEAS:VOLT? CH{ch}"),
                "amps": number(ch, "amps", f"MEAS:CURR? CH{ch}"),
                "watts": number(ch, "watts", f"MEAS:POWE? CH{ch}"),
                "ocp_amps": read(f"CH{ch} ocp_amps", lambda: self.ocp(ch)),
                "timer": ("running" if cs.output else "paused") if cs.timer else "off",
                "waveform_display": cs.waveform_display,
            }
            if cs.timer and not cs.output:
                out["channels"][f"CH{ch}"]["timer_note"] = (
                    "paused: switching this output on resumes the timer program")
        signs = []
        if read("ocp_message", self.ocp_message_showing):
            signs.append("commands are taking ~2 s")
        signs += [f"CH{c} is off with its CC flag set" for c in (1, 2)
                  if not st.channel(c).output and st.channel(c).mode == "CC"]
        if signs:
            out["ocp_message"] = (
                f"'Over current protect!' is probably on the supply's screen ({'; '.join(signs)}): "
                "over-current protection has cut an output. Ask the user to check, and to press one "
                "front-panel arrow key once to clear it. This detection can miss the message")
        if st.tracking in ("series", "parallel"):
            out["note"] = (f"{st.tracking} mode: CH2 follows CH1's setpoints and output switch; "
                           "CH2's CV/CC flag is not meaningful")
        out["channels"]["CH3"] = {"output": None, "note": "CH3 state and level (2.5/3.3/5 V, "
                                  "front-panel switch) cannot be read remotely"}
        out["limits"] = self.limits.to_dict()
        if errors:
            out["errors"] = errors
        return out

    # ---- setpoints ------------------------------------------------------

    def _tracking_guard(self, ch: int) -> Status:
        st = self.status()
        _known_mode(st)
        if ch == 2 and st.tracking in ("series", "parallel"):
            raise SupplyError(f"the supply is in {st.tracking} mode, where CH2 follows CH1: set CH1 instead")
        return st

    def _setpoint_limits(self, ch: int, tracking: str) -> tuple[float, float]:
        """(volts, amps) limits for a setpoint on `ch`. When coupled, CH2 copies
        CH1, so a CH1 setpoint must satisfy both channels' limits, and the
        combined series voltage / parallel current is split between them."""
        if tracking not in ("series", "parallel"):
            return self.limits.volts(ch), self.limits.amps(ch)
        v = min(self.limits.ch1_volts, self.limits.ch2_volts)
        a = min(self.limits.ch1_amps, self.limits.ch2_amps)
        if tracking == "series":
            v = min(v, self.limits.series_volts() / 2)
        else:
            a = min(a, self.limits.parallel_amps() / 2)
        return v, a

    def set_channel(self, ch: int, volts: float | None = None, amps: float | None = None) -> tuple[float, float]:
        """Change CH1/CH2 setpoints. Both values are validated before anything
        is sent. When both change, a lowered current limit is applied first, so
        the output never passes through a higher voltage with the old, higher
        current limit. Each value is read back. Returns (volts, amps) setpoints."""
        _channel(ch)
        if volts is None and amps is None:
            raise SupplyError("give volts and/or amps")
        st = self._tracking_guard(ch)
        v, a = self._validated(ch, volts, amps, st)
        changes = []
        if v is not None:
            changes.append(("VOLT", "voltage", "V", v))
        if a is not None:
            changes.append(("CURR", "current", "A", a))
        # read before anything is written: afterwards only the changed values are read back
        now = dict(zip(("VOLT", "CURR"), self.setpoints(ch)))
        if len(changes) == 2 and changes[1][3] < now["CURR"]:
            changes.reverse()
        done: list[str] = []
        for cmd, word, unit, value in changes:
            applied = f" ({', '.join(done)} already applied)" if done else ""
            try:
                self.write(f"CH{ch}:{cmd} {value:.3f}")
                actual = self._float(f"CH{ch}:{cmd}?")
            except Exception as e:
                raise SupplyError(f"setting CH{ch} {word} to {value:.3f} {unit} could not be confirmed ({e}); "
                                  f"it may have been applied: read it back{applied}") from e
            if abs(actual - value) > 0.0015:
                raise SupplyError(f"CH{ch} {word} reads back {actual:.3f} {unit} after setting "
                                  f"{value:.3f} {unit}{applied}")
            done.append(f"{word} {actual:.3f} {unit}")
            now[cmd] = actual
        return now["VOLT"], now["CURR"]

    def _validated(self, ch: int, volts: float | None, amps: float | None,
                   st: Status) -> tuple[float | None, float | None]:
        """Setpoints checked against the limits (one LimitError for every cap
        they break) and rounded to the supply's grid. Sends nothing."""
        v_lim, a_lim = self._setpoint_limits(ch, st.tracking)
        over = _Violations()
        v = a = None
        if volts is not None:
            v = over.check(lambda: _check_value(f"CH{ch} voltage", volts, HW_MAX_VOLTS, v_lim, "V",
                                                lambda x: _setpoint_raises(ch, "volts", x, st.tracking),
                                                series=st.tracking == "series"))
        if amps is not None:
            a = over.check(lambda: _check_value(f"CH{ch} current", amps, HW_MAX_AMPS, a_lim, "A",
                                                lambda x: _setpoint_raises(ch, "amps", x, st.tracking)))
        if st.tracking == "series" and any(" voltage " in m for m in over.messages):
            # say what the load gets, not only the per-channel setting
            over.messages.append(f"in series mode the output (CH1- to CH2+) gets twice the CH1 "
                                 f"voltage: {2 * round(volts, 3):g} V")
        elif st.tracking == "parallel" and any(" current " in m for m in over.messages):
            over.messages.append(f"in parallel mode the combined current limit is twice the CH1 "
                                 f"setting: {2 * round(amps, 3):g} A")
        over.done()
        return v, a

    def set_voltage(self, ch: int, volts: float) -> float:
        return self.set_channel(ch, volts=volts)[0]

    def set_current(self, ch: int, amps: float) -> float:
        return self.set_channel(ch, amps=amps)[1]

    # ---- outputs --------------------------------------------------------

    def _check_live_setpoints(self, ch: int, st: Status) -> None:
        """Setpoints can be changed from the front panel at any time, so check
        what is actually set before switching an output on."""
        chans = (1, 2) if st.tracking in ("series", "parallel") else (ch,)
        sp = {c: self.setpoints(c) for c in chans}
        over = _Violations()
        for c, (v, a) in sp.items():
            over.check(lambda c=c, v=v: _check_value(f"CH{c} voltage setpoint", v, HW_MAX_VOLTS,
                                                     self.limits.volts(c), "V", lambda x: {f"ch{c}_volts": x},
                                                     series=st.tracking == "series"))
            over.check(lambda c=c, a=a: _check_value(f"CH{c} current setpoint", a, HW_MAX_AMPS,
                                                     self.limits.amps(c), "A", lambda x: {f"ch{c}_amps": x}))
        if st.tracking == "series":
            total = sp[1][0] + sp[2][0]
            if total > self.limits.series_volts() + 1e-9:
                over.add(f"series output would be {total:g} V, above the limit of "
                         f"{self.limits.series_volts():g} V", {"series_total": total})
        if st.tracking == "parallel":
            total = sp[1][1] + sp[2][1]
            if total > self.limits.parallel_amps() + 1e-9:
                over.add(f"parallel current limit would be {total:g} A, above the limit of "
                         f"{self.limits.parallel_amps():g} A", {"parallel_total": total})
        over.done()

    def _await_output(self, chans: tuple[int, ...], on: bool) -> Status:
        deadline = time.monotonic() + self.confirm_s
        while True:
            st = self.status()
            # an unnamed tracking mode is not a status to believe "off" from
            trusted = on or st.tracking in _TRACK_CODE
            if trusted and all(st.channel(c).output == on for c in chans):
                return st
            if time.monotonic() > deadline:
                if not trusted:
                    raise SupplyError(f"the status register reports tracking mode {st.tracking}, so the "
                                      "outputs cannot be confirmed off")
                names = "/".join(f"CH{c}" for c in chans)
                raise SupplyError(f"{names} output still reads {'off' if on else 'on'} "
                                  f"{self.confirm_s:g} s after switching it {'on' if on else 'off'}")
            time.sleep(0.1)

    @_off_when_not_on
    def output(self, ch: int, on: bool, expect_volts: float | None = None,
               expect_amps: float | None = None) -> dict:
        """Switch an output on or off and confirm it from SYST:STAT? (CH3 cannot
        be confirmed: it has no status bit).

        expect_volts / expect_amps: when switching CH1/CH2 on, the setpoints
        the caller means to apply. The live setpoints must match them (to the
        1 mV / 1 mA grid) before switching on and again just after, or the
        switch-on is refused (or undone). That catches a front-panel change,
        or a set that went wrong, between setting the values and switching on.
        In series or parallel mode they apply to CH1, which CH2 follows.

        Switching off, an OFF that finds the supply unreachable is not repeated
        or read back: the call fails at once. Longest the lock is then held: 31 s
        over a dead LAN (55 s if it accepts connections but does not answer),
        about the same with lost replies; only a LAN link that keeps failing and
        recovering can stretch that (to about 200 s)."""
        _channel(ch, (1, 2, 3))

        # two attempts; (acknowledged, what is known). A switch-off that was asked
        # for (`requested`) gives up at once on a supply that cannot be reached.
        def send_off(requested: bool = False) -> tuple[bool, str]:
            sent, cause, left = False, None, False  # left: it may have left this computer
            for _ in range(2):
                try:
                    self.write(f"OUTP CH{ch},OFF")
                    return True, "acknowledged"
                except Exception as e:
                    if requested and isinstance(e, Unreachable):
                        what = ("OFF was sent but not acknowledged" if sent else
                                "OFF was not acknowledged and may not have been delivered" if cause else
                                "OFF was not delivered")
                        where = "check its indicator" if ch == 3 else "check the front panel"
                        raise SupplyError(f"switching CH{ch} off failed: the supply could not be reached "
                                          f"and {what} ({e}). CH{ch} may still be on: {where}") from e
                    # these two come after the command left; others may come before
                    sent = sent or isinstance(e, (NoReply, SupplyError))
                    left = left or not isinstance(e, NotSent)
                    cause = e
            if not sent and not left:
                return False, f"not sent ({cause})"
            if not sent:
                return False, f"not acknowledged and may not have been sent ({cause})"
            # CH1/CH2's message already carries what the confirming read said; CH3 has none
            return False, "sent but not acknowledged" + (f" ({cause})" if ch == 3 else "")

        if ch == 3:
            if on and (expect_volts is not None or expect_amps is not None):
                raise SupplyError("CH3's level comes from a front-panel switch and cannot be read, "
                                  "so it cannot be checked against expected values")
            if on and not self.limits.ch3_enabled:
                raise LimitError("CH3 is disabled by SPD3303X_CH3_ENABLED=0", {"ch3_enabled": True})
            if on:
                try:
                    self.write("OUTP CH3,ON")
                except BaseException as e:  # it may have been carried out all the same
                    _, sent = send_off()
                    if not isinstance(e, Exception):
                        raise
                    if isinstance(e, NotSent):
                        raise SupplyError(f"switching CH3 on failed: ON was not sent ({e}). The OFF sent "
                                          f"after it was {sent}") from e
                    raise SupplyError(f"switching CH3 on could not be confirmed ({e}). CH3 may be on: "
                                      f"check its indicator. OFF was {sent}") from e
            else:
                acked, sent = send_off(requested=True)
                if not acked:
                    warning = self.transport.identity_warning
                    raise SupplyError(f"switching CH3 off failed: OFF was {sent}. CH3 may still be on: "
                                      "check its indicator" + (f"; {warning}" if warning else ""))
            note = "CH3 has no remote status; its level is the front-panel 2.5/3.3/5 V switch"
            if not on and self.transport.identity_warning:
                note += f"; {self.transport.identity_warning}"
            return {"channel": "CH3", "output": on, "confirmed": False, "note": note}
        st = None
        try:
            st = self.status()
        except BaseException as e:
            if on:
                raise
            # switching off: the mode is unknown, and OFF is sent all the same
            if not isinstance(e, Exception):  # Ctrl-C: still send it
                send_off()
                raise
        if on:
            _known_mode(st)
        known = st is not None and st.tracking in _TRACK_CODE
        coupled = st is not None and st.tracking in ("series", "parallel")
        if ch == 2 and coupled:
            # verified: OUTP CH2,... logs -108 and does nothing while coupled
            raise SupplyError(f"the supply is in {st.tracking} mode: CH1's output switches both "
                              "channels, CH2 cannot be switched on its own")
        sent_on = False  # OUTP ON has been written
        try:
            if on:
                before = st
                if expect_volts is not None or expect_amps is not None:
                    # BENCH X4: whether the resume moves on a step has not been re-checked.
                    for c in (1, 2) if coupled else (ch,):
                        if not st.channel(c).timer:
                            continue
                        if st.channel(c).output:
                            raise SupplyError(f"CH{c} has a running timer program, which changes the setpoints, "
                                              "so the expected values cannot hold: it was left on. Stop the "
                                              "timer first (timer off, or all off), or switch on without "
                                              "expected values")
                        raise SupplyError(f"CH{c} has a paused timer program: switching on resumes it at "
                                          "another step, so the expected values cannot hold. Stop the timer "
                                          "first (timer off, or all off), or switch on without expected values")
                self._check_expected(ch, expect_volts, expect_amps, already_on=st.channel(ch).output)
                self._switch_on_checks(ch, st)
                self.energized = True
                try:
                    # inside the try: the command may have been carried out even if
                    # its *OPC? confirmation fails, so a failure must still send OFF
                    sent_on = True  # before the write: it may be cut short
                    self.write(f"OUTP CH{ch},ON")
                    st = self._await_output((1, 2) if coupled else (ch,), on)
                    # the front panel may have changed a setpoint since the check above
                    self._check_expected(ch, expect_volts, expect_amps)
                    self._switch_on_checks(ch, st)
                except Exception as e:
                    # before OFF, which clears the CC flag; not on a failing link, where OFF must not wait
                    tripped = (None if isinstance(e, (NoReply, Unreachable))
                               else self._ocp_trip_message(ch, before))
                    state, after = self._off_and_confirm(ch, coupled)  # read back, not just sent
                    if tripped:
                        raise SupplyError(f"{tripped}; {after}") from e
                    check = ", check the front panel" if state == "off" else ""  # the other texts say it
                    raise SupplyError(f"switching CH{ch} on failed ({e}); {after}{check}") from e
            else:
                acked, sent = send_off(requested=True)
                failure = None
                try:
                    st = self._await_output((1, 2) if coupled else (ch,), False)
                    if not known and ch == 1 and st.tracking in ("series", "parallel"):
                        st = self._await_output((1, 2), False)
                except Exception as e:
                    failure = e
                if not known:
                    # still on because CH2 follows CH1?
                    if failure is not None and ch == 2 and not isinstance(failure, Unreachable):
                        try:
                            st = self.status()
                        except Exception:
                            pass
                    coupled = st is not None and st.tracking in ("series", "parallel")
                    if coupled and ch == 2:
                        raise SupplyError(f"the supply is in {st.tracking} mode, where CH1's output switches "
                                          "both channels: this OFF did nothing. Switch CH1 off") from failure
                if failure is not None:
                    if acked:
                        sent = "acknowledged by the supply"
                    warning = self.transport.identity_warning
                    raise SupplyError(f"switching CH{ch} off could not be confirmed ({failure}); OFF was "
                                      f"{sent}; its state is unknown: check the front panel"
                                      + (f"; {warning}" if warning else "")) from failure
            notes = []
            if coupled:
                notes.append(f"{st.tracking} mode: CH1 and CH2 switch together")
            elif on and st.channel(ch).timer:
                notes.append(f"CH{ch}'s paused timer program resumed")
            if not on:
                notes += [f"CH{c}'s timer program is paused, not stopped: switching the output on again "
                          "resumes it. Stop it with timer off or all off"
                          for c in ((1, 2) if coupled else (ch,)) if st.channel(c).timer]
            if not on and self.transport.identity_warning:
                notes.append(self.transport.identity_warning)
            note = {"note": "; ".join(notes)} if notes else {}
            try:
                # not asked of an unconfirmed unit: it would only be refused, after another *IDN? wait
                set_v, set_a = (None, None) if self.transport.identity_unknown else self.setpoints(ch)
                if on:
                    ocp = self.ocp(1 if coupled else ch)
                    if ocp < set_a - 1e-9:
                        note["warning"] = (f"OCP {ocp:g} A is below the {set_a:g} A current limit: at "
                                           "switch-on the supply's own output capacitance (~1 mF) and any "
                                           "in the load charge at the current limit, which can trip it. "
                                           "A soft start (ramp) avoids the surge")
            except Exception as e:
                # the switch is done and was checked; only the report failed
                set_v = set_a = None
                note["warning"] = (f"CH{ch} is {'on' if on else 'off'} (confirmed), but reading its "
                                   f"setpoints back afterwards failed: {e}")
            return {"channel": f"CH{ch}", "output": on, "confirmed": True, "set_volts": set_v,
                    "set_amps": set_a, **note, "status": st.to_dict()}
        except BaseException as e:  # Ctrl-C at any point after ON: never leave it on
            if sent_on and not isinstance(e, Exception):
                self._off_and_confirm(ch, coupled)
            raise

    def _check_expected(self, ch: int, volts: float | None, amps: float | None, *,
                        already_on: bool = False) -> None:
        """Refuse unless the live setpoints are the expected ones."""
        if volts is None and amps is None:
            return
        live_v, live_a = self.setpoints(ch)
        wrong = []
        for name, want, have, unit in (("voltage", volts, live_v, "V"), ("current limit", amps, live_a, "A")):
            if want is None:
                continue
            if not isinstance(want, (int, float)) or isinstance(want, bool) or not math.isfinite(want):
                raise SupplyError(f"expected {name} must be a finite number")
            if abs(round(want, 3) - have) > 0.0015:
                wrong.append(f"{name} is {have:.3f} {unit}, not the expected {round(want, 3):.3f} {unit}")
        if wrong and already_on:
            raise SupplyError(f"CH{ch} is already ON and {' and '.join(wrong)}: it was left on. Switch "
                              "it off, or set the setpoints again")
        if wrong:
            raise SupplyError(f"CH{ch} {' and '.join(wrong)}: refusing to switch on. The setpoints "
                              "may have been changed at the front panel; set them again")

    def _ocp_need(self, ch: int, tracking: str) -> float | None:
        """The OCP level this project requires of `ch`'s setting in this mode.
        In parallel mode CH1's setting guards the combined output and CH2's is
        ignored (verified), while both channels' terminals carry it: CH1 must
        meet the stricter requirement, and CH2's setting needs none."""
        if tracking == "parallel":
            return self.limits.parallel_ocp() if ch == 1 else None
        return self.limits.ocp(ch)

    def _ocp_raises(self, ch: int, tracking: str, amps: float) -> dict:
        """The approval that would let `ch`'s OCP be `amps` in this mode."""
        chans = (1, 2) if tracking == "parallel" and ch == 1 else (ch,)
        return {f"ch{c}_ocp": amps for c in chans if self.limits.ocp(c) is not None}

    def _ocp_requirement(self, ch: int, st: Status, over: _Violations) -> None:
        """This project may require over-current protection to be armed at or
        below a level before switching on. In parallel mode CH1's OCP guards
        the combined output (see _ocp_need); in series mode each channel's own
        requirement is checked (verified: either channel's setting trips the
        series output)."""
        chans = {"parallel": (1,), "series": (1, 2)}.get(st.tracking, (ch,))
        for c in chans:
            need = self._ocp_need(c, st.tracking)
            if need is None:
                continue
            have = self.ocp(c)
            if have < 0.001:  # BENCH X7: what an OCP of 0 A does has not been checked
                raise LimitError(f"CH{c} over-current protection reads {have:g} A. Whether 0 A trips at once or "
                                 f"never is not known for this supply, so it does not count as armed: set it "
                                 f"between 0.001 A and {need:g} A")
            if have > need + 1e-9:
                state = " (off)" if have > HW_MAX_AMPS else ""
                where = " (in parallel mode CH1's setting guards both channels' terminals)" \
                    if st.tracking == "parallel" else ""
                over.add(f"CH{c} over-current protection is {have:g} A{state}, and this project requires "
                         f"it at or below {need:g} A{where}: set it first", self._ocp_raises(c, st.tracking, have))

    def ocp_message_showing(self) -> bool:
        """Whether 'Over current protect!' is on the supply's screen. No status
        bit says so, but while it shows every write takes ~2 s, against
        milliseconds otherwise (verified), so time a write that changes
        nothing: re-selecting the selected channel."""
        selected = self.selected()
        t = time.monotonic()
        self.transport.write(f"INST CH{selected}")
        self.transport.query("*OPC?")
        return time.monotonic() - t > self.slow_write_s

    def _ocp_trip_message(self, ch: int, before: Status | None = None) -> str | None:
        """If CH1/CH2 reads off with its CC flag set, over-current protection has
        most likely just cut it (seen on hardware: status 0x5 right after a CH1
        trip; sending OFF clears the flag). In series mode either channel's OCP
        cuts the output, so both are looked at. A channel that already read
        that way `before` the switch-on says nothing: a trip cannot be told
        from an ON that was ignored."""
        def marked(st: Status, c: int) -> bool:
            return not st.channel(c).output and st.channel(c).mode == "CC"

        try:
            st = self.status()
            if st.tracking not in _TRACK_CODE:  # a stray reply, not a status
                return None
            # BENCH X9: does a series trip by CH2 read 0xc (no CC flag)? Then this
            # finds nothing, and the generic "reads off" error is given.
            chans = (1, 2) if st.tracking == "series" else (ch,)
            hits = [c for c in chans if marked(st, c) and not (before is not None and marked(before, c))]
            if not hits:
                return None
            ocp, c = min((self.ocp(c), c) for c in hits)  # of two, the lower setting trips first
        except Exception:
            return None
        cut = (f"over-current protection cut it off at {ocp:g} A" if c == ch
               else f"CH{c}'s over-current protection cut the series output off at {ocp:g} A")
        return (f"CH{ch} was switched on, but {cut}: the load drew at least that. The supply shows "
                f"'Over current protect!' until a front-panel arrow key is pressed, and answers slowly "
                f"until then")

    def _switch_on_checks(self, ch: int, st: Status) -> None:
        """Limits on switching CH1/CH2 on: the live setpoints, and when a timer
        program is paused on the channel, every step of it, because switching
        the output on resumes the program (verified)."""
        over = _Violations()
        over.check(lambda: self._check_live_setpoints(ch, st))
        self._ocp_requirement(ch, st, over)
        # in any mode: set_tracking refuses while a timer is on, but the front
        # panel may not
        for c in (1, 2) if st.tracking in ("series", "parallel") else (ch,):
            if st.channel(c).timer:
                over.check(lambda c=c: self._check_timer_steps(c, tracking=st.tracking))
        over.done()

    @_switch_off_call
    def all_off(self) -> dict:
        """Switch every output off; CH1/CH2 are confirmed, CH3 is sent blind.
        Every command is sent even if an earlier one fails, and an OFF that was
        not acknowledged is sent again once a later command gets through. Only
        over a LAN that cannot be reached does it give up: after two Unreachable
        in a row and ALL_OFF_UNREACHABLE_S no further command is started, so
        that the lock is freed for an all-off over another connection."""
        problems: dict[str, str] = {}  # by the command or read that failed
        missed: dict[str, None] = {}  # OFFs not acknowledged (yet), in order
        entered = time.monotonic()
        unreachable = 0  # Unreachables in a row, with nothing answered since
        resent = False  # an OFF got through late: the status must be read again

        def attempt(what: str) -> bool:
            if unreachable >= 2 and time.monotonic() - entered >= ALL_OFF_UNREACHABLE_S:
                problems.setdefault(what, f"{what}: not sent, the supply could not be reached")
                return False
            return True

        def send(cmd: str) -> bool:  # two attempts, one if the supply is unreachable
            nonlocal unreachable
            missed[cmd] = None
            if not attempt(cmd):
                return False
            for last in (False, True):
                try:
                    self.write(cmd)
                    unreachable = 0
                    del missed[cmd]
                    problems.pop(cmd, None)
                    return True
                except Exception as e:
                    gone = isinstance(e, Unreachable)
                    unreachable = unreachable + 1 if gone else 0  # else a connection was open
                    if not gone and not last:
                        continue
                    problems[cmd] = f"{cmd}: {e}"
                    return False

        def resend() -> None:  # the supply answers: deliver what did not get through
            nonlocal resent
            progress = True
            while progress:
                progress = False
                for cmd in tuple(missed):
                    if send(cmd):
                        progress = resent = True
                    elif unreachable:
                        return

        def off(cmd: str) -> None:
            if send(cmd):
                resend()

        def read(what: str, query: "Callable[[], Status]") -> Status | None:
            nonlocal unreachable
            if not attempt(what):
                return None
            try:
                st = query()
            except Exception as e:
                unreachable = unreachable + 1 if isinstance(e, Unreachable) else 0
                problems[what] = f"{what}: {e}"
                if isinstance(e, SupplyError):  # it answered
                    resend()
                return None
            unreachable = 0
            resend()
            return st

        def still_on(st: Status) -> bool:
            return (st.ch1.timer or st.ch2.timer or st.any_output_on
                    or st.tracking not in _TRACK_CODE)

        coupled = False  # unknown: send everything
        try:
            coupled = self.status().tracking in ("series", "parallel")
        except Unreachable:
            unreachable = 1
        except Exception:
            pass
        for ch in (1, 3) if coupled else (1, 2, 3):  # CH2 is refused (-108) while coupled
            off(f"OUTP CH{ch},OFF")  # keep going regardless
        st = read("confirming", lambda: self._await_output((1, 2), False))
        # Switching off only pauses a timer program; switching on again would
        # resume it (verified). Stop it, so that "off" means off for good.
        timers = [c for c in (1, 2) if st is None or st.channel(c).timer]
        for ch in timers:
            off(f"TIME CH{ch},OFF")
        if timers:
            st = read("confirming the timers stopped", self.status)
            if st is not None and still_on(st):
                problems["status"] = f"status still reads {st.to_dict()} after stopping the timers"
        if resent:  # what was read before the late OFFs says nothing about now
            st = read("confirming again", lambda: self._await_output((1, 2), False))
            if st is not None and not still_on(st):
                for what in ("confirming", "confirming the timers stopped", "status"):
                    problems.pop(what, None)
        if problems:
            where = never = ""
            if unreachable:
                where = (f" The supply cannot be reached over {self.transport.name}; if it is also "
                         "connected another way (USB), switch off through that, or at the front panel.")
            if missed:
                names = []
                for cmd in missed:
                    kind, _, chan = cmd.split(",")[0].partition(" ")
                    if kind == "TIME":
                        names.append(f"{chan}'s timer")
                    else:
                        names += ["CH1", "CH2"] if coupled and chan == "CH1" else [chan]
                never = f". OFF was never acknowledged for: {', '.join(names)}"
            if self.transport.identity_warning:
                where += f" Also, {self.transport.identity_warning}."
            raise SupplyError("switching everything off was attempted, but: " + "; ".join(problems.values())
                              + never + ". Check the front panel." + where)
        warning = self.transport.identity_warning
        return {"ch1": False, "ch2": False, "ch3": "sent (unconfirmable)", "status": st.to_dict(),
                **({"warning": warning} if warning else {})}

    # ---- modes and memories ---------------------------------------------

    def set_tracking(self, mode: Tracking) -> Status:
        if mode not in _TRACK_CODE:
            raise SupplyError(f"tracking must be one of {', '.join(_TRACK_CODE)}")
        st = self.status()
        _known_mode(st)
        if st.any_output_on:
            raise SupplyError("switch CH1 and CH2 off before changing the tracking mode")
        if st.ch1.timer or st.ch2.timer:
            raise SupplyError("a timer program is paused: stop it (or switch everything off) before "
                              "changing the tracking mode")
        self.write(f"OUTP:TRACK {_TRACK_CODE[mode]}")
        deadline = time.monotonic() + self.confirm_s
        while (st := self.status()).tracking != mode:
            if time.monotonic() > deadline:
                raise SupplyError(f"tracking still reads {st.tracking} after setting {mode}")
            time.sleep(0.1)
        return st

    def save(self, slot: int) -> None:
        if slot not in range(1, 6):
            raise SupplyError("memory slot must be 1-5")
        self.write(f"*SAV {slot}")

    def recall(self, slot: int) -> dict:
        """Load a memory 1-5 (refused while CH1/CH2 is on or a timer program is
        paused). Verified: a slot holds both channels' setpoints, OCP settings,
        timer steps and the tracking mode, but not output states, the waveform
        display or the selected channel; recalling an empty slot changes
        nothing. If the recall itself switches an output on, everything is
        switched off again, but only after the ~0.2 s it takes to notice. If
        anything fails or is interrupted once *RCL has been sent, CH1 and CH2
        are switched off; CH3, which a recall does not change, is left as it is."""
        if slot not in range(1, 6):
            raise SupplyError("memory slot must be 1-5")
        before = self.status()
        _known_mode(before)
        if before.any_output_on:
            raise SupplyError("switch CH1 and CH2 off before recalling a memory: it changes the setpoints")
        # BENCH X4: whether a paused program survives a recall has not been checked.
        if before.ch1.timer or before.ch2.timer:
            raise SupplyError("a timer program is paused: stop it (timer off, or switch everything off) "
                              "before recalling a memory")

        def contents() -> tuple:  # what a slot holds, besides the tracking mode
            return ([self.setpoints(c) for c in (1, 2)], [self.ocp(c) for c in (1, 2)],
                    [self.timer_steps(c) for c in (1, 2)])

        def off_ch1_ch2() -> str:  # not all_off: CH3 may be powering something
            acked = left = False  # left: CH2's OFF may have left this computer
            wrong: WrongUnit | None = None

            def off_ch2() -> None:
                nonlocal acked, left, wrong
                for _ in range(2):
                    try:
                        self.write("OUTP CH2,OFF")
                        acked = left = True
                        return
                    except WrongUnit as e:
                        wrong = e
                        return
                    except NotSent:
                        pass
                    except Exception:
                        left = True

            for _ in range(2):  # again only if one still reads on
                # The helper sends OFF to CH1 only, and reads both back.
                off_ch2()
                state, text = self._off_and_confirm(1, True)
                if state != "on":
                    break
            unsent = text.startswith("OFF was NOT sent")  # CH1's: another unit answers
            if unsent and wrong and not left:
                return (f"nothing was sent to switch off: OFF was NOT sent to CH1 or CH2, check the front "
                        f"panel; {wrong}")
            if state == "off":
                warning = self.transport.identity_warning
                text = "CH1 and CH2 have been switched off (confirmed)" + (f"; {warning}" if warning else "")
            elif state == "unconfirmed":
                text += ("; OFF for CH2 was acknowledged" if acked else
                         "; OFF for CH2 was not acknowledged and may not have got there" if left else
                         "; OFF was not sent to CH2")
            tried = "was attempted on" if unsent else "was sent to"
            return (f"as a precaution OFF {tried} CH1 and CH2 (not CH3, which a recall does not change): "
                    + text)

        held = contents()
        sent = False  # True once *RCL was acknowledged
        try:
            self.write(f"*RCL {slot}")
            sent = True
            time.sleep(0.2)
            st = self.status()
            if not st.any_output_on:
                after = contents()
                problems = self.recall_warnings(st)
        except Exception as e:
            off = off_ch1_ch2()
            what = (f"memory {slot} was recalled (*RCL was sent), but the read-back failed ({e})" if sent else
                    f"recalling memory {slot} could not be confirmed ({e}); it may have been carried out")
            raise SupplyError(f"{what}; {off}") from e
        except BaseException:  # Ctrl-C: the recall may still have switched an output on
            off_ch1_ch2()  # the interrupt is what the caller has to see
            raise
        if st.any_output_on:
            switched = f"recalling memory {slot} switched an output on"
            try:
                warning = self.all_off().get("warning")
            except Exception as e:
                raise SupplyError(f"{switched}; {e}") from e
            raise SupplyError(f"{switched}; all outputs are now off" + (f"; {warning}" if warning else ""))
        setpoints, ocps, _ = after
        sp = {f"CH{c}": dict(zip(("set_volts", "set_amps"), setpoints[c - 1])) for c in (1, 2)}
        ocp = {f"CH{c}": ocps[c - 1] for c in (1, 2)}
        note = "the recall also restored the slot's timer steps (see timer_get)"
        if st.tracking == before.tracking and after == held:
            note = f"nothing changed: memory {slot} may be empty, or it holds the settings already in force"
        result = {"slot": slot, "tracking": st.tracking, "tracking_changed": st.tracking != before.tracking,
                  **sp, "ocp_amps": ocp, "note": note}
        if problems:
            result["warning"] = ("recalled setpoints break the limits (" + "; ".join(problems)
                                 + "); switching on will be refused, or ask for approval where the user can "
                                 "allow it, until they are corrected")
        return result

    def recall_warnings(self, st: Status) -> list[str]:
        """What CH1/CH2's setpoints and OCP settings break in tracking mode
        `st.tracking`: values over a limit, OCP above a required level. Only
        queries; empty when there is nothing to warn about."""
        problems = []
        for c in (1,) if st.tracking in ("series", "parallel") else (1, 2):
            try:
                self._check_live_setpoints(c, st)
            except LimitError as e:
                problems.append(str(e))
        ocp = {c: self.ocp(c) for c in (1, 2)}
        for c in (1, 2):
            need = self._ocp_need(c, st.tracking)
            if need is not None and ocp[c] < 0.001:  # BENCH X7
                problems.append(f"CH{c} over-current protection reads {ocp[c]:g} A, which does not count as "
                                f"armed (this project requires 0.001 A to {need:g} A)")
            elif need is not None and ocp[c] > need + 1e-9:
                problems.append(f"CH{c} over-current protection is {ocp[c]:g} A, above the "
                                f"{need:g} A this project requires")
        return problems

    # ---- soft start -------------------------------------------------------

    def ramp(self, ch: int, volts: float, amps: float, seconds: float, steps: int | None = None,
             abort_amps: float | None = None, stop_on_cc: bool = True, max_seconds: float = 600,
             on_step: Callable[[dict], None] | None = None,
             check: Callable[[], None] | None = None) -> dict:
        """Soft start: switch CH1/CH2 on at 0 V with the given current limit and
        raise the voltage to `volts` in equal steps over `seconds`, measuring at
        each step. Stops, and switches the output off, if the current goes above
        `abort_amps`, if the channel sits in current limit (CC) at two steps in
        a row (stop_on_cc), or if the output goes off (an OCP trip). In parallel
        mode the CC flags are set whenever the outputs are on, so there "in
        current limit" means the combined current read 95% of twice the limit
        or more; there CH1's reading also includes up to ~20 mA that never
        reaches the load, so very small limits can stop a parallel ramp early.
        The target
        and a required OCP are checked before anything changes, so a LimitError
        means nothing was changed; switching on goes through output() with all its
        checks. Returns the step log; on
        success the output is left on at `volts` (`completed` True). A stop
        returns `completed` False and `output` False only once the output reads
        back as off; a stop that cannot be confirmed, and a failure, raise
        SupplyError. A result can carry `warning` (in current limit at the last
        step, or the setpoints could not be read back: `set_volts` and
        `set_amps` are then None) and `note` (`abort_amps` is above the current
        limit). `check` is a stop request,
        called before the first write, before each step and at least every
        RAMP_CHECK_S s of a step's wait: raising from it stops the soft start,
        with the output switched off if it was already on."""
        _channel(ch)
        st = self.status()
        _known_mode(st)
        coupled = st.tracking in ("series", "parallel")
        if ch == 2 and coupled:
            raise SupplyError(f"the supply is in {st.tracking} mode: ramp CH1, which CH2 follows")
        if st.channel(ch).output or (coupled and st.any_output_on):
            raise SupplyError(f"CH{ch} is already on: switch it off before a soft start")
        for c in (1, 2) if coupled else (ch,):  # as _switch_on_checks
            if st.channel(c).timer:
                raise SupplyError(f"CH{c} has a paused timer program: stop it before a soft start")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not 1 <= seconds <= max_seconds:
            raise SupplyError(f"seconds must be from 1 to {max_seconds:g}")
        if steps is None:
            steps = max(2, min(100, int(seconds)))
        if isinstance(steps, bool) or not isinstance(steps, int) or not 2 <= steps <= 200:
            raise SupplyError("steps must be a whole number from 2 to 200")
        if seconds / steps < 1:
            raise SupplyError("allow at least 1 s per step: each step's commands take ~0.4 s, and "
                              "readings lag a change by a few hundred ms")
        if abort_amps is not None and (isinstance(abort_amps, bool) or not isinstance(abort_amps, (int, float))
                                       or not math.isfinite(abort_amps) or abort_amps <= 0):
            raise SupplyError("abort_amps must be a positive number")
        # Every step's commands normally take well under a second; past this
        # the ramp is running slow and stops, so that the time it holds the
        # supply stays bounded.
        deadline = time.monotonic() + seconds + RAMP_GRACE_S
        # before the limit checks, so that nobody is asked to approve a ramp that
        # would then be refused; it only re-selects the selected channel
        if self.ocp_message_showing():
            raise SupplyError("the supply shows 'Over current protect!' (every command takes ~2 s until "
                              "it is cleared, too slow for a soft start): ask the user to press one "
                              "front-panel arrow key first")
        # Everything that could need an approval, before anything is changed
        over = _Violations()
        checked = over.check(lambda: self._validated(ch, volts, amps, st))
        self._ocp_requirement(ch, st, over)
        over.done()
        target, limit = checked
        if check is not None:
            try:
                check()
            except Exception as e:
                raise SupplyError(f"soft start not started: {e}; nothing was changed on the supply") from e

        def stop_check() -> None:
            if check is not None:
                try:
                    check()
                except Exception as e:
                    raise _RampStop(e) from e

        self.set_channel(ch, 0.0, limit)
        try:
            self.output(ch, True, expect_volts=0.0, expect_amps=limit)
        except LimitError as e:
            # something changed at the front panel since the check above. The
            # setpoints have been written, so this must not be put to the user
            # as a request that has changed nothing yet.
            raise SupplyError(f"soft start stopped before switching on: {e}. CH{ch} is off, with its "
                              f"setpoints now 0 V and {limit:g} A") from e
        except BaseException as e:
            # Ctrl-C while output() was reading back a confirmed switch-on
            if not isinstance(e, Exception):
                self._try_write(f"OUTP CH{ch},OFF", attempts=2)
            raise

        def switch_off() -> tuple[str, str]:
            try:
                state, text = self._off_and_confirm(ch, coupled)
                if state == "off" and coupled:  # both were read back
                    text += "; CH2 reads off too"
                return state, text
            except BaseException:  # Ctrl-C during the clean-up (it raises no Exception)
                self._try_write(f"OUTP CH{ch},OFF", attempts=2)
                raise

        dwell = seconds / steps
        log: list[dict] = []
        reason = None
        t0 = time.monotonic()
        try:
            cc_run = 0
            for i in range(1, steps + 1):
                stop_check()
                v_i = round(target * i / steps, 3)
                self.set_channel(ch, volts=v_i)
                # measure at the end of the step's slot, so command time does not add up
                wait = max(0.3, t0 + i * dwell - time.monotonic())
                if check is None:
                    time.sleep(wait)
                else:  # in slices, so that a stop does not wait for the step to end
                    end = time.monotonic() + wait
                    while (left := end - time.monotonic()) > 0:
                        time.sleep(min(RAMP_CHECK_S, left))
                        stop_check()
                cs = self.status().channel(ch)
                r = self.measure(ch)
                entry = {"t": round(time.monotonic() - t0, 2), "set_volts": v_i, "volts": r.volts,
                         "amps": r.amps, "mode": cs.mode if cs.output else "off"}
                log.append(entry)
                if on_step:
                    on_step(entry)
                if st.tracking == "parallel":  # CC flags are always set: judge by the reading
                    limited = r.amps >= 0.95 * 2 * limit
                else:
                    limited = cs.mode == "CC"
                cc_run = cc_run + 1 if cs.output and limited else 0
                if not cs.output:
                    reason = f"the output went off at {v_i:g} V (over-current protection?)"
                elif time.monotonic() > deadline and i < steps:
                    reason = (f"the supply was answering too slowly: {v_i:g} V after "
                              f"{time.monotonic() - t0:.0f} s of a {seconds:g} s ramp")
                elif abort_amps is not None and r.amps > abort_amps:
                    reason = f"the current reached {r.amps:g} A at {v_i:g} V, above the {abort_amps:g} A abort level"
                elif stop_on_cc and cc_run >= 2:
                    reason = (f"the channel stayed in current limit (CC, {limit:g} A) at {v_i:g} V: the "
                              "load wants more current than allowed")
                if reason:
                    break
        except BaseException as e:  # Ctrl-C included: never leave a half-finished ramp on
            if not isinstance(e, Exception):
                switch_off()  # read back and sent again: no reply will carry a warning
                raise
            _, text = switch_off()
            what = (f"soft start stopped at step {len(log) + 1} of {steps}: {e}" if isinstance(e, _RampStop)
                    else f"soft start failed at step {len(log) + 1} ({e})")
            raise SupplyError(f"{what}; {text}") from e
        # in parallel mode the two channels' limits add up
        ceiling = 2 * limit if st.tracking == "parallel" else limit
        note = {}
        if abort_amps is not None and abort_amps > ceiling:
            note = {"note": f"abort_amps {abort_amps:g} A is above the {ceiling:g} A current limit, so it "
                            "could not have stopped this ramp"}
        if reason:
            state, text = switch_off()
            if state != "off":
                last = log[-1]
                raise SupplyError(f"soft start stopped: {reason}; {text}. {len(log)} steps were logged, "
                                  f"the last at {last['set_volts']:g} V, {last['amps']:g} A")
            if abort_amps is not None and log[-1]["amps"] > abort_amps:
                note = {}  # it read above the limit and the abort level: do not say it could not
            return {"channel": f"CH{ch}", "completed": False, "output": False,
                    "stopped": f"{reason}; {text}", **note, "log": log}
        warnings = []
        if cc_run:
            warnings.append(f"CH{ch} was in current limit at the last step: the load may want more than "
                            f"the {ceiling:g} A limit")
        try:
            set_v, set_a = self.setpoints(ch)
        except Exception as e:
            # the ramp is done; only the report failed
            set_v = set_a = None
            warnings.append(f"CH{ch} is ON at {target:g} V (the ramp completed), but reading its setpoints "
                            f"back failed: {e}")
        except BaseException:  # Ctrl-C
            switch_off()
            raise
        return {"channel": f"CH{ch}", "completed": True, "output": True, "set_volts": set_v,
                "set_amps": set_a, **({"warning": "; ".join(warnings)} if warnings else {}), **note,
                "log": log}

    # ---- over-current protection (undocumented, verified) -----------------

    def ocp(self, ch: int) -> float:
        """The OCP setting: the output switches off when the current reaches it.
        3.5 A, the default, is above the maximum and never trips."""
        _channel(ch)
        return self._float(f"CH{ch}:OCP?")

    def set_ocp(self, ch: int, amps: float) -> float:
        """Set the over-current protection of CH1/CH2; read back to confirm.
        The supply drops a minus sign (-1 sets 1 A), so the range is checked
        here first. A trip leaves 'Over current protect!' on the display until
        a front-panel arrow key is pressed."""
        _channel(ch)
        if not isinstance(amps, (int, float)) or isinstance(amps, bool) or not math.isfinite(amps):
            raise SupplyError("OCP must be a finite number of amps")
        a = round(amps, 3)
        if not 0.001 <= a <= OCP_OFF_AMPS:
            raise SupplyError(f"OCP must be between 0.001 and {OCP_OFF_AMPS:g} A "
                              f"({OCP_OFF_AMPS:g} A turns it off), not {amps!r}")
        if self.limits.ch1_ocp is not None or self.limits.ch2_ocp is not None:
            # Raising it past this project's requirement is fine with the outputs
            # off (switching on checks it), but not while it is protecting a load.
            st = self.status()
            _known_mode(st)
            need = self._ocp_need(ch, st.tracking)
            powered = st.any_output_on if st.tracking in ("series", "parallel") else st.channel(ch).output
            if need is not None and a > need + 1e-9 and powered:
                raise LimitError(f"CH{ch} over-current protection of {a:g} A is above the {need:g} A this "
                                 f"project requires, and the output is on", self._ocp_raises(ch, st.tracking, a))
        try:
            self.write(f"CH{ch}:OCP {a:.3f}")
            actual = self.ocp(ch)
        except Exception as e:
            raise SupplyError(f"setting CH{ch} over-current protection to {a:.3f} A could not be confirmed "
                              f"({e}); it may have been applied: read it back") from e
        if abs(actual - a) > 0.0015:
            raise SupplyError(f"CH{ch} OCP reads back {actual:.3f} A after setting {a:.3f} A")
        return actual

    # ---- timer (verified) -------------------------------------------------

    def timer_steps(self, ch: int) -> list[dict]:
        """The five steps of a channel's timer program. The program runs the
        steps in order, setting the channel to each step's volts and amps for
        its seconds, then switches the output off."""
        _channel(ch)
        steps = []
        for n in range(1, TIMER_STEPS + 1):
            reply = self.query(f"TIME:SET? CH{ch},{n}")
            parts = [p for p in reply.split(",") if p.strip()]
            try:
                v, a, secs = float(parts[0]), float(parts[1]), int(float(parts[2]))
            except (IndexError, ValueError) as e:
                raise SupplyError(f"TIME:SET? CH{ch},{n} returned {reply!r}") from e
            steps.append({"step": n, "volts": v, "amps": a, "seconds": secs})
        return steps

    def _check_timer_steps(self, ch: int, steps: list[dict] | None = None,
                           tracking: str = "independent") -> None:
        """Every step must be within the limits of `tracking` mode. Steps of 0 s
        are checked too: whether the supply skips them is not known."""
        v_lim, a_lim = self._setpoint_limits(ch, tracking)
        over = _Violations()
        for s in steps if steps is not None else self.timer_steps(ch):
            over.check(lambda s=s: _check_value(f"CH{ch} timer step {s['step']} voltage", s["volts"],
                                                HW_MAX_VOLTS, v_lim, "V",
                                                lambda x: _setpoint_raises(ch, "volts", x, tracking),
                                                series=tracking == "series"))
            over.check(lambda s=s: _check_value(f"CH{ch} timer step {s['step']} current", s["amps"],
                                                HW_MAX_AMPS, a_lim, "A",
                                                lambda x: _setpoint_raises(ch, "amps", x, tracking)))
        over.done()

    def _pop_errors(self) -> list[str]:
        errors = []
        for _ in range(20):
            e = self.error()
            if e.lstrip("+").startswith("0"):
                break
            errors.append(e)
        return errors

    def set_timer_step(self, ch: int, step: int, volts: float, amps: float, seconds: int) -> dict:
        """Store one step of a channel's timer program (checked against the
        limits, read back). Refused while that channel's timer is on."""
        _channel(ch)
        if step not in range(1, TIMER_STEPS + 1):
            raise SupplyError(f"timer step must be 1-{TIMER_STEPS}")
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds != int(seconds) \
                or not 0 <= seconds <= TIMER_MAX_S:
            raise SupplyError(f"seconds must be a whole number from 0 to {TIMER_MAX_S} "
                              "(the supply truncates fractions)")
        seconds = int(seconds)
        st = self.status()
        if st.channel(ch).timer:
            raise SupplyError(f"CH{ch}'s timer is on: stop it before changing its steps")
        over = _Violations()
        v = over.check(lambda: _check_value(f"CH{ch} timer step {step} voltage", volts, HW_MAX_VOLTS,
                                            self.limits.volts(ch), "V", lambda x: {f"ch{ch}_volts": x}))
        a = over.check(lambda: _check_value(f"CH{ch} timer step {step} current", amps, HW_MAX_AMPS,
                                            self.limits.amps(ch), "A", lambda x: {f"ch{ch}_amps": x}))
        over.done()
        earlier = self._pop_errors()  # so that `errors` holds only this step's
        self.write(f"TIME:SET CH{ch},{step},{v:.3f},{a:.3f},{seconds}")
        other = [e for e in self._pop_errors() if e != _SPURIOUS_TIMER_ERROR]
        stored = self.timer_steps(ch)[step - 1]
        if abs(stored["volts"] - v) > 0.0015 or abs(stored["amps"] - a) > 0.0015 or stored["seconds"] != seconds:
            raise SupplyError(f"CH{ch} timer step {step} reads back {stored} after setting "
                              f"{v:.3f} V, {a:.3f} A, {seconds} s" + (f" (errors: {other})" if other else "")
                              + (f" (earlier errors: {earlier})" if earlier else ""))
        return {**stored, **({"errors": other} if other else {}),
                **({"earlier_errors": earlier} if earlier else {})}

    @_off_when_not_on
    def timer(self, ch: int, on: bool) -> dict:
        """Start or stop a channel's timer program. Starting it switches the
        output on by itself, so every step is checked against the limits first.
        Stopping it switches the output off: TIME and OUTP OFF, sent again once
        if the status still reads on. Independent mode only."""
        _channel(ch)
        try:
            st = self.status()
        except Exception as e:
            if on:
                raise
            # a stop must still send OFF when the status cannot be read
            state, text = self._off_and_confirm(ch, timer=True)
            if state != "off":
                raise SupplyError(f"stopping CH{ch}'s timer: {text}") from e
            return {"channel": f"CH{ch}", "timer": False, "output": False, "status": None,
                    "warning": f"the status could not be read before stopping ({e}); {text}"}
        steps = None
        if on:
            if st.tracking != "independent":
                raise SupplyError(f"the timer only works in independent mode, not {st.tracking}")
            steps = self.timer_steps(ch)
            if not any(s["seconds"] > 0 for s in steps):
                raise SupplyError(f"CH{ch}'s timer program is empty: give at least one step a duration")
            over = _Violations()
            over.check(lambda: self._check_timer_steps(ch, steps))
            self._ocp_requirement(ch, st, over)
            over.done()
            self.energized = True

        class Final(SupplyError):
            """An error that already says what was done: not to be handled again."""

        sent_off = False  # by interrupted(), in full: stop() and the handler below both call it

        def interrupted() -> None:  # Ctrl-C: OFF, with no wait for confirmation
            nonlocal sent_off
            if sent_off:
                return
            self._try_write(f"TIME CH{ch},OFF", attempts=2)
            self._try_write(f"OUTP CH{ch},OFF", attempts=2)
            sent_off = True

        def stop(reason: str, cause: Exception | None = None):
            try:
                _, text = self._off_and_confirm(ch, timer=True)
            except BaseException:  # it raises no Exception; also covers a call from a handler
                interrupted()
                raise
            raise Final(f"{reason}; {text}") from cause

        if not on:
            try:
                state, text = self._off_and_confirm(ch, st.tracking != "independent", timer=True)
            except BaseException:  # it raises no Exception
                interrupted()
                raise
            if state != "off":
                raise SupplyError(f"stopping CH{ch}'s timer: {text}")
            try:
                status = self.status().to_dict()
            except Exception:
                status = None  # the output and timer were already read back as off
            return {"channel": f"CH{ch}", "timer": False, "output": False, "status": status,
                    "note": text}
        try:
            self.write(f"TIME CH{ch},ON")
            deadline = time.monotonic() + self.confirm_s
            while True:
                st = self.status()
                cs = st.channel(ch)
                if cs.timer and cs.output:
                    break
                if time.monotonic() > deadline:
                    stop(f"CH{ch}'s timer did not start (status {st.to_dict()})")
                time.sleep(0.1)
            self._check_timer_steps(ch)  # the front panel may have changed a step since the check
        except Final:
            raise
        except Exception as e:
            stop(str(e) if isinstance(e, SupplyError)
                 else f"starting CH{ch}'s timer could not be confirmed ({e})", e)
        except BaseException:
            interrupted()
            raise
        return {"channel": f"CH{ch}", "timer": True, "output": st.channel(ch).output,
                **({"steps": steps} if steps else {}), "status": st.to_dict()}

    # ---- front panel ------------------------------------------------------

    def selected(self) -> int:
        """The channel the front-panel knob and keys act on."""
        reply = self.query("INST?")
        if reply.strip().upper() not in ("CH1", "CH2"):
            raise SupplyError(f"INST? returned {reply!r}")
        return int(reply.strip()[-1])

    def select(self, ch: int) -> int:
        _channel(ch)
        self.write(f"INST CH{ch}")
        if (now := self.selected()) != ch:
            raise SupplyError(f"the selected channel reads CH{now} after selecting CH{ch}")
        return now

    def waveform_display(self, ch: int, on: bool) -> Status:
        """Show CH1's or CH2's voltage and current as a graph on the supply's own
        screen (display only; there is no remote waveform data)."""
        _channel(ch)
        st = self.status()
        if st.channel(ch).waveform_display == on:
            return st  # sending it again only logs -108
        self.write(f"OUTP:WAVE CH{ch},{'ON' if on else 'OFF'}")
        deadline = time.monotonic() + self.confirm_s
        while (st := self.status()).channel(ch).waveform_display != on:
            if time.monotonic() > deadline:
                raise SupplyError(f"CH{ch} waveform display still reads {'off' if on else 'on'}")
            time.sleep(0.1)
        return st

    # ---- LAN ------------------------------------------------------------

    def set_lan(self, dhcp: bool | None = None, ip: str | None = None, mask: str | None = None,
                gateway: str | None = None) -> dict:
        """Change the LAN settings; they take effect at once. Only over USB:
        over LAN the change would cut the connection making it. A static
        address needs DHCP off (the supply ignores it otherwise)."""
        if dhcp is None and ip is None and mask is None and gateway is None:
            raise SupplyError("give dhcp, ip, mask and/or gateway")
        if self.transport.name.startswith("tcp:"):
            raise SupplyError("LAN settings can only be changed over USB: changing them over LAN "
                              "would cut this connection")
        values = {}
        for key, value in (("ip", ip), ("mask", mask), ("gateway", gateway)):
            if value is not None:
                try:
                    values[key] = str(ipaddress.IPv4Address(value.strip()))
                except (ipaddress.AddressValueError, AttributeError) as e:
                    raise SupplyError(f"{key} {value!r} is not an IPv4 address") from e
        if "mask" in values:
            # ones from the top, then zeros: the inverse is then 2**n - 1
            host_bits = int(ipaddress.IPv4Address(values["mask"])) ^ 0xFFFFFFFF
            if host_bits & (host_bits + 1):
                raise SupplyError(f"mask {values['mask']} is not a valid netmask")
        if values.get("ip") in ("0.0.0.0", "255.255.255.255"):
            raise SupplyError(f"ip {values['ip']} is not an address the supply can use")
        if values and (dhcp is True or (dhcp is None and self.lan().get("dhcp"))):
            raise SupplyError("a static ip/mask/gateway needs DHCP off: pass dhcp=False with it")
        commands = ["DHCP OFF"] if dhcp is False else []
        commands += [f"{cmd} {values[key]}" for key, cmd in (("ip", "IP"), ("mask", "MASK"), ("gateway", "GATE"))
                     if key in values]
        if dhcp is True:
            commands.append("DHCP ON")
        done: list[str] = []

        def applied() -> str:
            return "already applied: " + (", ".join(done) or "nothing confirmed")

        for cmd in commands:
            try:
                self.write(cmd)
            except Exception as e:
                raise SupplyError(f"changing the LAN settings failed at {cmd!r} ({e}), which may itself "
                                  f"have been applied; {applied()}") from e
            done.append(cmd)
        time.sleep(0.5)
        try:
            now = self.lan()
        except Exception as e:
            raise SupplyError(f"the LAN settings could not be read back ({e}); {applied()}") from e
        wrong = [k for k, v in values.items() if now.get(k) != v]
        if dhcp is not None and now.get("dhcp") != dhcp:
            wrong.append("dhcp")
        if wrong:
            keys = {"DHCP": "dhcp", "IP": "ip", "MASK": "mask", "GATE": "gateway"}
            done = [c for c in done if keys[c.split()[0]] not in wrong]  # what did not stick was not applied
            raise SupplyError(f"LAN settings read back {now} (not as set: {', '.join(wrong)}); {applied()}")
        return now

    def lan(self) -> dict:
        info = {}
        for key, cmd in (("ip", "IP?"), ("mask", "MASK?"), ("gateway", "GATE?"), ("dhcp", "DHCP?")):
            try:
                info[key] = self.query(cmd)
            except NoReply:
                info[key] = None
        if all(v is None for v in info.values()):
            raise NoReply("no reply from the supply to any LAN query")
        if info.get("dhcp"):
            info["dhcp"] = info["dhcp"].split(":")[-1].strip().upper() == "ON"
        if info.get("ip") == "0.0.0.0":
            info["note"] = ("no address: with DHCP on this usually means no Ethernet link or no "
                            "DHCP server answered")
        return info


def summarize(readings: list[Reading]) -> dict:
    def stats(xs: list[float]) -> dict:
        return {"mean": round(statistics.fmean(xs), 4), "min": min(xs), "max": max(xs),
                "stdev": round(statistics.stdev(xs), 5) if len(xs) > 1 else 0.0}

    return {"count": len(readings),
            "volts": stats([r.volts for r in readings]),
            "amps": stats([r.amps for r in readings]),
            "watts": stats([r.watts for r in readings])}


def connect(host: str | None = None, serial: str | None = None, limits: Limits | None = None,
            lock_timeout: float = 10.0, transport: str | None = None) -> SPD3303X:
    """Open the supply (see transport.open_transport for the precedence) with
    limits from the environment unless given, waiting up to lock_timeout
    seconds for another process using it. Close it with .transport.close()
    or use it as a context manager via `with connect() as psu:`."""
    from .transport import open_transport

    limits = limits or Limits.from_env()  # parse first: a bad variable must not leave the supply locked
    return SPD3303X(open_transport(host, serial, lock_timeout, transport), limits)
