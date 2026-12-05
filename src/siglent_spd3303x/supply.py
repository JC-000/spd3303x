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
from typing import Literal

from .transport import NoReply, Transport

HW_MAX_VOLTS = 32.0
HW_MAX_AMPS = 3.2
CH3_VOLTS = (2.5, 3.3, 5.0)  # selected by the front-panel switch; not readable remotely

Tracking = Literal["independent", "series", "parallel"]
_TRACK_CODE = {"independent": 0, "series": 1, "parallel": 2}
# SYST:STAT? bits 2-3 (verified on hardware): 01 independent, 11 series, 10 parallel
_TRACK_BITS = {0b01: "independent", 0b11: "series", 0b10: "parallel"}


class SupplyError(Exception):
    """The supply refused, ignored or could not confirm a request."""


class LimitError(SupplyError):
    """A request would exceed the configured or hardware limits."""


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

    ch1/ch2 volts and amps bound the setpoints. When a CH1 volts limit is set
    below 32 V it also bounds the combined CH1+CH2 voltage in series mode, and
    a CH1 amps limit below 3.2 A bounds the combined current in parallel mode. ch3_enabled=False refuses to
    switch CH3 on (its 2.5/3.3/5 V level is set by a front-panel switch)."""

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

        ch3 = os.environ.get("SPD3303X_CH3_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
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


def _check_value(name: str, value: float, hw_max: float, limit: float, unit: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise LimitError(f"{name} must be a finite number")
    if value < 0:
        raise LimitError(f"{name} must be >= 0 {unit}")
    if value > hw_max:
        raise LimitError(f"{name} {value:g} {unit} is above the supply's {hw_max:g} {unit} maximum")
    if value > limit + 1e-9:
        raise LimitError(f"{name} {value:g} {unit} is above the configured limit of {limit:g} {unit}")
    return round(value, 3)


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

    def set_voltage(self, ch: int, volts: float) -> float:
        _channel(ch)
        st = self._tracking_guard(ch)
        limit = self.limits.volts(ch)
        if st.tracking == "series":
            limit = min(limit, self.limits.series_volts() / 2)  # output is CH1 + CH2
        v = _check_value(f"CH{ch} voltage", volts, HW_MAX_VOLTS, limit, "V")
        self.write(f"CH{ch}:VOLT {v:.3f}")
        actual = self._float(f"CH{ch}:VOLT?")
        if abs(actual - v) > 0.0015:
            raise SupplyError(f"CH{ch} voltage reads back {actual:.3f} V after setting {v:.3f} V")
        return actual

    def set_current(self, ch: int, amps: float) -> float:
        _channel(ch)
        st = self._tracking_guard(ch)
        limit = self.limits.amps(ch)
        if st.tracking == "parallel":
            limit = min(limit, self.limits.parallel_amps() / 2)  # output is CH1 + CH2
        a = _check_value(f"CH{ch} current", amps, HW_MAX_AMPS, limit, "A")
        self.write(f"CH{ch}:CURR {a:.3f}")
        actual = self._float(f"CH{ch}:CURR?")
        if abs(actual - a) > 0.0015:
            raise SupplyError(f"CH{ch} current reads back {actual:.3f} A after setting {a:.3f} A")
        return actual

    # ---- outputs --------------------------------------------------------

    def _check_live_setpoints(self, ch: int, st: Status) -> None:
        """Setpoints can be changed from the front panel at any time, so check
        what is actually set before switching an output on."""
        chans = (1, 2) if st.tracking in ("series", "parallel") else (ch,)
        sp = {c: self.setpoints(c) for c in chans}
        for c, (v, a) in sp.items():
            _check_value(f"CH{c} voltage setpoint", v, HW_MAX_VOLTS, self.limits.volts(c), "V")
            _check_value(f"CH{c} current setpoint", a, HW_MAX_AMPS, self.limits.amps(c), "A")
        if st.tracking == "series":
            total = sp[1][0] + sp[2][0]
            if total > self.limits.series_volts() + 1e-9:
                raise LimitError(f"series output would be {total:g} V, above the limit of "
                                 f"{self.limits.series_volts():g} V")
        if st.tracking == "parallel":
            total = sp[1][1] + sp[2][1]
            if total > self.limits.parallel_amps() + 1e-9:
                raise LimitError(f"parallel current limit would be {total:g} A, above the limit of "
                                 f"{self.limits.parallel_amps():g} A")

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
                raise LimitError("CH3 is disabled by SPD3303X_CH3_ENABLED=0")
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
        st = self._await_output((1, 2) if coupled else (ch,), on)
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
        try:
            st = self._await_output((1, 2), False)
        except SupplyError as e:
            problems.append(str(e))
            st = self.status()
        if problems:
            raise SupplyError("; ".join(problems))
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
        over = [f"CH{c}" for c in (1, 2)
                if sp[f"CH{c}"]["set_volts"] > self.limits.volts(c) + 1e-9
                or sp[f"CH{c}"]["set_amps"] > self.limits.amps(c) + 1e-9]
        result = {"slot": slot, "tracking": st.tracking, **sp}
        if over:
            result["warning"] = (f"{', '.join(over)} setpoints exceed the configured limits; "
                                 "switching those outputs on will be refused until they are lowered")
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

    return SPD3303X(open_transport(host, serial), limits or Limits.from_env())
