"""Driver for the Siglent SPD3303X / SPD3303X-E programmable DC supply.

The supply never acknowledges a command and silently ignores an out-of-range
setpoint, so every change here is validated before it is sent and read back
(or confirmed from SYST:STAT?) afterwards. See README "Protocol notes".
"""

from __future__ import annotations

import math
import os
import statistics
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Literal

from .transport import NoReply, Transport

HW_MAX_VOLTS = 32.0
HW_MAX_AMPS = 3.2
CH3_VOLTS = (2.5, 3.3, 5.0)  # selected by the front-panel switch; not readable remotely

Tracking = Literal["independent", "series", "parallel"]
_TRACK_CODE = {"independent": 0, "series": 1, "parallel": 2}
# SYST:STAT? bits 2-3 (verified on hardware): 01 independent, 11 series, 10 parallel
_TRACK_BITS = {0b01: "independent", 0b11: "series", 0b10: "parallel"}


ENV_VARS = frozenset({
    "SPD3303X_HOST", "SPD3303X_SERIAL", "SPD3303X_LOCK_FILE", "SPD3303X_CH3_ENABLED",
    "SPD3303X_MAX_VOLTS", "SPD3303X_MAX_AMPS",
    "SPD3303X_CH1_MAX_VOLTS", "SPD3303X_CH1_MAX_AMPS", "SPD3303X_CH2_MAX_VOLTS", "SPD3303X_CH2_MAX_AMPS",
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


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return None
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
    copies CH1, so CH1 setpoints must satisfy both channels' limits; a CH1 volts
    limit below 32 V also bounds the combined series voltage, and a CH1 amps
    limit below 3.2 A the combined parallel current. ch3_enabled=False refuses
    to switch CH3 on (its 2.5/3.3/5 V level is set by a front-panel switch).

    These bound setpoints, not what flows: at a few mA the supply's real
    current limit was measured 1.8 mA above its setting."""

    ch1_volts: float = HW_MAX_VOLTS
    ch1_amps: float = HW_MAX_AMPS
    ch2_volts: float = HW_MAX_VOLTS
    ch2_amps: float = HW_MAX_AMPS
    ch3_enabled: bool = True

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
        return cls(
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

    def series_volts(self) -> float:
        """Limit on CH1+CH2 in series: the CH1 limit if one is configured."""
        return self.ch1_volts if self.ch1_volts < HW_MAX_VOLTS else 2 * HW_MAX_VOLTS

    def parallel_amps(self) -> float:
        """Limit on CH1+CH2 in parallel: the CH1 limit if one is configured."""
        return self.ch1_amps if self.ch1_amps < HW_MAX_AMPS else 2 * HW_MAX_AMPS

    def to_dict(self) -> dict:
        return asdict(self)

    def raised(self, raises: dict) -> "Limits":
        """A copy with the given fields raised (never lowered), clamped to the
        hardware maximums. Used for approved overrides."""
        hw = {"ch1_volts": HW_MAX_VOLTS, "ch2_volts": HW_MAX_VOLTS, "ch1_amps": HW_MAX_AMPS, "ch2_amps": HW_MAX_AMPS}
        out = Limits(**asdict(self))
        for key, value in raises.items():
            if key == "ch3_enabled":
                out.ch3_enabled = out.ch3_enabled or bool(value)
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
    parallel current total is bounded by the CH1 limit (see Limits)."""
    if tracking not in ("series", "parallel"):
        return {f"ch{ch}_{quantity}": value}
    hw = HW_MAX_VOLTS if quantity == "volts" else HW_MAX_AMPS
    combined = (tracking, quantity) in (("series", "volts"), ("parallel", "amps"))
    return {f"ch1_{quantity}": min(hw, 2 * value) if combined else value, f"ch2_{quantity}": value}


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
                 raises: "Callable[[float], dict] | None" = None) -> float:
    """Validate a setpoint and return it rounded to the supply's 1 mV / 1 mA
    grid. The rounded value is what gets sent, so that is what is checked."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise LimitError(f"{name} must be a finite number")
    v = round(value, 3)
    if v < 0:
        raise LimitError(f"{name} must be >= 0 {unit}")
    if v > hw_max + 1e-9:
        raise LimitError(f"{name} {v:g} {unit} is above the supply's {hw_max:g} {unit} maximum")
    if v > limit + 1e-9:
        raise LimitError(f"{name} {v:g} {unit} is above the limit of {limit:g} {unit}",
                         raises(v) if raises else None)
    return v


def _channel(ch: int, allowed: tuple[int, ...] = (1, 2)) -> int:
    if ch not in allowed:
        raise SupplyError(f"channel must be one of {', '.join(map(str, allowed))}, not {ch!r}")
    return ch


@dataclass
class SPD3303X:
    transport: Transport
    limits: Limits = field(default_factory=Limits)
    settle_s: float = 0.1  # pause after each command; Siglent suggests 100 ms
    confirm_s: float = 1.5  # how long to wait for SYST:STAT? to show a change

    def __enter__(self) -> "SPD3303X":
        return self

    def __exit__(self, *exc) -> None:
        self.transport.close()

    # ---- plumbing -------------------------------------------------------

    def write(self, cmd: str) -> None:
        self.transport.write(cmd)
        time.sleep(self.settle_s)

    def query(self, cmd: str) -> str:
        return self.transport.query(cmd)

    def _float(self, cmd: str) -> float:
        reply = self.query(cmd)
        try:
            return float(reply)
        except ValueError as e:
            raise SupplyError(f"{cmd} returned {reply!r}, not a number") from e

    # ---- identity and state ---------------------------------------------

    def idn(self) -> dict:
        parts = (self.query("*IDN?").split(",") + ["", "", "", ""])[:4]
        maker, model, serial, firmware = (p.strip() for p in parts)
        return {"manufacturer": maker, "model": model, "serial": serial,
                "firmware": firmware, "connection": self.transport.name}

    def status(self) -> Status:
        reply = self.query("SYST:STAT?")
        try:
            return Status.decode(int(reply, 16))
        except ValueError as e:
            raise SupplyError(f"SYST:STAT? returned {reply!r}") from e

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
        out = {"tracking": st.tracking, "status_raw": f"0x{st.raw:x}", "channels": {}}
        for ch in (1, 2):
            v, a = self.setpoints(ch)
            r = self.measure(ch)
            cs = st.channel(ch)
            out["channels"][f"CH{ch}"] = {
                "output": cs.output, "mode": cs.mode if cs.output else None,
                "set_volts": v, "set_amps": a,
                "volts": r.volts, "amps": r.amps, "watts": r.watts,
                "timer": cs.timer,
            }
        if st.tracking in ("series", "parallel"):
            out["note"] = (f"{st.tracking} mode: CH2 follows CH1's setpoints and output switch; "
                           "CH2's CV/CC flag is not meaningful")
        out["channels"]["CH3"] = {"output": None, "note": "CH3 state and level (2.5/3.3/5 V, "
                                  "front-panel switch) cannot be read remotely"}
        out["limits"] = self.limits.to_dict()
        return out

    # ---- setpoints ------------------------------------------------------

    def _tracking_guard(self, ch: int) -> Status:
        st = self.status()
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
        v_lim, a_lim = self._setpoint_limits(ch, st.tracking)
        changes = []
        over = _Violations()
        if volts is not None:
            v = over.check(lambda: _check_value(f"CH{ch} voltage", volts, HW_MAX_VOLTS, v_lim, "V",
                                                lambda x: _setpoint_raises(ch, "volts", x, st.tracking)))
            changes.append(("VOLT", "voltage", "V", v))
        if amps is not None:
            a = over.check(lambda: _check_value(f"CH{ch} current", amps, HW_MAX_AMPS, a_lim, "A",
                                                lambda x: _setpoint_raises(ch, "amps", x, st.tracking)))
            changes.append(("CURR", "current", "A", a))
        over.done()
        if len(changes) == 2 and changes[1][3] < self.setpoints(ch)[1]:
            changes.reverse()
        done: list[str] = []
        for cmd, word, unit, value in changes:
            applied = f" ({', '.join(done)} already applied)" if done else ""
            try:
                self.write(f"CH{ch}:{cmd} {value:.3f}")
                actual = self._float(f"CH{ch}:{cmd}?")
            except Exception as e:
                raise SupplyError(f"setting CH{ch} {word} to {value:.3f} {unit} failed: {e}{applied}") from e
            if abs(actual - value) > 0.0015:
                raise SupplyError(f"CH{ch} {word} reads back {actual:.3f} {unit} after setting "
                                  f"{value:.3f} {unit}{applied}")
            done.append(f"{word} {actual:.3f} {unit}")
        return self.setpoints(ch)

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
                                                     self.limits.volts(c), "V", lambda x: {f"ch{c}_volts": x}))
            over.check(lambda c=c, a=a: _check_value(f"CH{c} current setpoint", a, HW_MAX_AMPS,
                                                     self.limits.amps(c), "A", lambda x: {f"ch{c}_amps": x}))
        if st.tracking == "series":
            total = sp[1][0] + sp[2][0]
            if total > self.limits.series_volts() + 1e-9:
                over.add(f"series output would be {total:g} V, above the limit of "
                         f"{self.limits.series_volts():g} V", {"ch1_volts": min(HW_MAX_VOLTS, total)})
        if st.tracking == "parallel":
            total = sp[1][1] + sp[2][1]
            if total > self.limits.parallel_amps() + 1e-9:
                over.add(f"parallel current limit would be {total:g} A, above the limit of "
                         f"{self.limits.parallel_amps():g} A", {"ch1_amps": min(HW_MAX_AMPS, total)})
        over.done()

    def _await_output(self, chans: tuple[int, ...], on: bool) -> Status:
        deadline = time.monotonic() + self.confirm_s
        while True:
            st = self.status()
            if all(st.channel(c).output == on for c in chans):
                return st
            if time.monotonic() > deadline:
                names = "/".join(f"CH{c}" for c in chans)
                raise SupplyError(f"{names} output still reads {'off' if on else 'on'} "
                                  f"{self.confirm_s:g} s after switching it {'on' if on else 'off'}")
            time.sleep(0.1)

    def output(self, ch: int, on: bool) -> dict:
        """Switch an output on or off and confirm it from SYST:STAT? (CH3 cannot
        be confirmed: it has no status bit)."""
        _channel(ch, (1, 2, 3))
        if ch == 3:
            if on and not self.limits.ch3_enabled:
                raise LimitError("CH3 is disabled by SPD3303X_CH3_ENABLED=0", {"ch3_enabled": True})
            self.write(f"OUTP CH3,{'ON' if on else 'OFF'}")
            return {"channel": "CH3", "output": on, "confirmed": False,
                    "note": "CH3 has no remote status; its level is the front-panel 2.5/3.3/5 V switch"}
        st = self.status()
        coupled = st.tracking in ("series", "parallel")
        if ch == 2 and coupled:
            # verified: OUTP CH2,... logs -108 and does nothing while coupled
            raise SupplyError(f"the supply is in {st.tracking} mode: CH1's output switches both "
                              "channels, CH2 cannot be switched on its own")
        if on:
            self._check_live_setpoints(ch, st)
        self.write(f"OUTP CH{ch},{'ON' if on else 'OFF'}")
        try:
            st = self._await_output((1, 2) if coupled else (ch,), on)
            if on:
                # the front panel may have changed a setpoint since the check above
                self._check_live_setpoints(ch, st)
        except Exception as e:
            if not on:
                raise SupplyError(f"switching CH{ch} off could not be confirmed ({e}); its state is "
                                  "unknown: check the front panel") from e
            try:
                self.write(f"OUTP CH{ch},OFF")
                after = "OFF has been sent"
            except Exception:
                after = "sending OFF also failed"
            raise SupplyError(f"switching CH{ch} on failed ({e}); {after}, check the front panel") from e
        return {"channel": f"CH{ch}", "output": on, "confirmed": True,
                **({"note": f"{st.tracking} mode: CH1 and CH2 switch together"} if coupled else {}),
                "status": st.to_dict()}

    def all_off(self) -> dict:
        """Switch every output off; CH1/CH2 are confirmed, CH3 is sent blind.
        Every command is sent even if an earlier one fails."""
        problems = []
        try:
            coupled = self.status().tracking in ("series", "parallel")
        except Exception:
            coupled = False  # unknown: send everything
        for ch in (1, 3) if coupled else (1, 2, 3):  # CH2 is refused (-108) while coupled
            try:
                self.write(f"OUTP CH{ch},OFF")
            except Exception as e:  # keep going: the others must still go off
                problems.append(f"CH{ch}: {e}")
        st = None
        try:
            st = self._await_output((1, 2), False)
        except Exception as e:
            problems.append(f"confirming: {e}")
        if problems:
            raise SupplyError("OFF was sent to every output, but: " + "; ".join(problems)
                              + ". Check the front panel.")
        return {"ch1": False, "ch2": False, "ch3": "sent (unconfirmable)", "status": st.to_dict()}

    # ---- modes and memories ---------------------------------------------

    def set_tracking(self, mode: Tracking) -> Status:
        if mode not in _TRACK_CODE:
            raise SupplyError(f"tracking must be one of {', '.join(_TRACK_CODE)}")
        if self.status().any_output_on:
            raise SupplyError("switch CH1 and CH2 off before changing the tracking mode")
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
        """Load setpoints and mode from memory 1-5 (refused while CH1/CH2 is on).
        If the recall itself switches an output on, everything is switched off
        again, but only after the ~0.2 s it takes to notice."""
        if slot not in range(1, 6):
            raise SupplyError("memory slot must be 1-5")
        if self.status().any_output_on:
            raise SupplyError("switch CH1 and CH2 off before recalling a memory: it changes the setpoints")
        self.write(f"*RCL {slot}")
        time.sleep(0.2)
        st = self.status()
        if st.any_output_on:
            self.all_off()
            raise SupplyError(f"recalling memory {slot} switched an output on; all outputs are now off")
        sp = {f"CH{c}": dict(zip(("set_volts", "set_amps"), self.setpoints(c))) for c in (1, 2)}
        problems = []
        for c in (1,) if st.tracking in ("series", "parallel") else (1, 2):
            try:
                self._check_live_setpoints(c, st)
            except LimitError as e:
                problems.append(str(e))
        result = {"slot": slot, "tracking": st.tracking, **sp}
        if problems:
            result["warning"] = ("recalled setpoints break the limits (" + "; ".join(problems)
                                 + "); switching on will be refused until they are lowered")
        return result

    # ---- LAN ------------------------------------------------------------

    def lan(self) -> dict:
        info = {}
        for key, cmd in (("ip", "IP?"), ("mask", "MASK?"), ("gateway", "GATE?"), ("dhcp", "DHCP?")):
            try:
                info[key] = self.query(cmd)
            except NoReply:
                info[key] = None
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


def connect(host: str | None = None, serial: str | None = None, limits: Limits | None = None) -> SPD3303X:
    """Open the supply (see transport.open_transport for the precedence) with
    limits from the environment unless given. Close it with .transport.close()
    or use it as a context manager via `with connect() as psu:`."""
    from .transport import open_transport

    limits = limits or Limits.from_env()  # parse first: a bad variable must not leave the supply locked
    return SPD3303X(open_transport(host, serial), limits)
