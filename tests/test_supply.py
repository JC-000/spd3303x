"""Driver tests against a simulated supply (no hardware)."""

import copy
import math
import re
import time

import pytest

from siglent_spd3303x import supply as supply_mod
from siglent_spd3303x.supply import SPD3303X, LimitError, Limits, Status, SupplyError
from siglent_spd3303x.transport import NoReply, Transport


class FakeSupply(Transport):
    """Models the behaviour seen on hardware: setpoints out of range are
    silently ignored, unknown queries get no reply, status bits per the
    programming guide (tracking bits verified on a real unit).

    The delays and the advancing timer are off unless a test turns them on.
    They use supply.py's clock, so the `clock` fixture drives them."""

    name = "fake"
    # an output, timer, tracking or waveform change shows in SYST:STAT? this long after the command (hardware: ~0.1 s)
    status_delay_s = 0.0
    # an over-current trip happens this long after switch-on (hardware: up to ~0.3 s)
    trip_delay_s = 0.0
    # a running timer program moves through its steps and ends; switching a paused one on moves on a step
    timer_advances = False
    # set by a parallel-mode trip: OFF does not clear the CC flags while the message shows
    cc_held = False

    def __init__(self):
        self.sp = {1: [0.0, 0.0], 2: [0.0, 0.0]}
        self.out = {1: False, 2: False, 3: False}
        self.track = 0
        self.sent: list[str] = []
        self._reply: str | None = None
        self.ignore_output = False
        self.errors: list[str] = []
        self.ocp = {1: 3.5, 2: 3.5}
        self.inst = 1
        self.wave = {1: False, 2: False}
        self.steps = {c: [[0.0, 0.0, 0] for _ in range(5)] for c in (1, 2)}
        self.timer = {1: False, 2: False}
        self.trip_on_switch_on = False
        self.ocp_message = False
        self.cc_flag = {1: False, 2: False}
        self.mem: dict = {}
        self.lan = {"IP": "169.254.100.10", "MASK": "255.255.0.0", "GATE": "0.0.0.0", "DHCP": False}
        self.on_since = {1: 0.0, 2: 0.0}
        self.step = {1: 0, 2: 0}  # the timer step in force (index into self.steps[ch])
        self.step_since = {1: 0.0, 2: 0.0}
        self._lagging: tuple[float, int] | None = None  # (until, the register before the change)
        self._pending_trip: int | None = None

    def stat(self) -> int:
        bits = {0: 0b01, 1: 0b11, 2: 0b10}[self.track] << 2
        return (bits | self.cc_flag[1] | self.cc_flag[2] << 1 | self.out[1] << 4 | self.out[2] << 5 | self.timer[1] << 6 | self.timer[2] << 7
                | self.wave[1] << 8 | self.wave[2] << 9)

    def now(self) -> float:
        return supply_mod.time.monotonic()

    def advance(self):
        """What has happened by itself since the last command."""
        if (ch := self._pending_trip) is not None and self.now() >= self.on_since[ch] + self.trip_delay_s:
            self._pending_trip = None
            if self.out[ch]:
                self._cut(ch)
        if not self.timer_advances:
            return
        for ch in (1, 2):
            while self.timer[ch] and self.out[ch]:
                seconds = self.steps[ch][self.step[ch]][2]
                if self.now() < self.step_since[ch] + seconds:
                    break
                self._next_step(ch, self.step_since[ch] + seconds)

    def _next_step(self, ch, since):
        later = [i for i in range(self.step[ch] + 1, 5) if self.steps[ch][i][2] > 0]
        if not later:  # the program has ended: the setpoints stay at the last step's
            self.timer[ch] = self.out[ch] = False
            return
        self.step[ch], self.step_since[ch] = later[0], since
        self.sp[ch] = self.steps[ch][later[0]][:2]

    def _cut(self, ch):
        self.out[ch] = False
        self.cc_flag[ch] = True  # verified: 0x5 after a CH1 trip
        self.ocp_message = True

    def write(self, line):
        self.sent.append(line)
        self.advance()
        before = self.stat() if self.status_delay_s and line.startswith(("OUTP CH", "OUTP:TRACK", "OUTP:WAVE", "TIME CH")) else None
        self._handle(line)
        if before is not None and self.stat() != before:
            self._lagging = (self.now() + self.status_delay_s, before)

    def _handle(self, line):
        if m := re.fullmatch(r"CH([12]):OCP (-?)([\d.]+)", line):
            if float(m[3]) <= 3.5:  # verified: the minus sign is dropped, > 3.5 ignored
                self.ocp[int(m[1])] = round(float(m[3]), 3)
        elif m := re.fullmatch(r"CH([12]):OCP\?", line):
            self._reply = f"{self.ocp[int(m[1])]:.3f}"
        elif m := re.fullmatch(r"INST CH([12])", line):
            self.inst = int(m[1])
        elif line == "INST?":
            self._reply = f"CH{self.inst}"
        elif m := re.fullmatch(r"OUTP:WAVE CH([12]),(ON|OFF)", line):
            ch, on = int(m[1]), m[2] == "ON"
            if self.wave[ch] == on:
                self.errors.append("-108,Parameter not allowed,")
            self.wave[ch] = on
        elif m := re.fullmatch(r"TIME:SET CH([12]),([1-5]),([\d.]+),([\d.]+),([\d.]+)", line):
            v, a, t = float(m[3]), float(m[4]), int(float(m[5]))
            if v > 32 or a > 3.2 or t > 10000:
                self.errors.append("-108,Parameter not allowed,")
            else:
                self.steps[int(m[1])][int(m[2]) - 1] = [round(v, 3), round(a, 3), t]
                self.errors.append("-103,Invalid separator,TIME:SET")  # verified quirk
        elif m := re.fullmatch(r"TIME:SET\? CH([12]),([1-5])", line):
            v, a, t = self.steps[int(m[1])][int(m[2]) - 1]
            self._reply = f"{v:.3f},{a:.3f},{t},"
        elif m := re.fullmatch(r"TIME CH([12]),(ON|OFF)", line):
            ch, on = int(m[1]), m[2] == "ON"
            self.timer[ch] = on
            self.out[ch] = on  # starting switches the output on, stopping switches it off
            if on:
                index, first = next((i, s) for i, s in enumerate(self.steps[ch]) if s[2] > 0)
                self.sp[ch] = [first[0], first[1]]
                self.step[ch], self.step_since[ch] = index, self.now()
                self.on_since[ch] = self.now()
        elif m := re.fullmatch(r"\*(SAV|RCL) (\d+)", line):
            # verified: a slot holds setpoints, OCP, timer steps and the tracking
            # mode, not outputs; an empty slot or one outside 1-5 does nothing
            n = int(m[2])
            if m[1] == "SAV" and 1 <= n <= 5:
                self.mem[n] = {k: copy.deepcopy(getattr(self, k))
                               for k in ("sp", "ocp", "steps", "track")}
            elif m[1] == "RCL" and n in self.mem:
                for k, v in copy.deepcopy(self.mem[n]).items():
                    setattr(self, k, v)
        elif line == "*OPC?":
            if self.ocp_message and self.sent[-2:-1] and not self.sent[-2].endswith("?"):
                supply_mod.time.sleep(0.1)  # stands in for the ~2 s each write takes under the message
            self._reply = "1"
        elif line == "SYST:ERR?":
            self._reply = self.errors.pop(0) if self.errors else "+0, No error"
        elif m := re.fullmatch(r"(IP|MASK|GATE) ([\d.]+)", line):
            if not self.lan["DHCP"]:
                self.lan[m[1]] = m[2]
        elif m := re.fullmatch(r"DHCP (ON|OFF)", line):
            self.lan["DHCP"] = m[1] == "ON"
        elif m := re.fullmatch(r"(IP|MASK|GATE)\?", line):
            self._reply = self.lan[m[1]]
        elif line == "DHCP?":
            self._reply = f"DHCP:{'ON' if self.lan['DHCP'] else 'OFF'}"
        elif m := re.fullmatch(r"CH([12]):(VOLT|CURR) ([\d.]+)", line):
            ch, kind, v = int(m[1]), m[2], float(m[3])
            if v <= (32 if kind == "VOLT" else 3.2):
                self.sp[ch][kind == "CURR"] = v
                if self.track and ch == 1:
                    self.sp[2][kind == "CURR"] = v
        elif m := re.fullmatch(r"OUTP CH([123]),(ON|OFF)", line):
            ch, on = int(m[1]), m[2] == "ON"
            if self.track and ch == 2:
                self.errors.append("-108,Parameter not allowed,")
            elif not self.ignore_output:
                was_on = self.out[ch]
                self.out[ch] = on
                if self.track and ch == 1:
                    self.out[2] = on
                if on and not was_on and ch in (1, 2):
                    self.on_since.update({c: self.now() for c in ((1, 2) if self.track else (ch,))})
                    if self.timer_advances and self.timer[ch]:  # resumes on the next step
                        self._next_step(ch, self.now())
                if on and ch in (1, 2) and self.trip_on_switch_on:
                    if self.trip_delay_s:
                        self._pending_trip = ch
                    else:
                        self._cut(ch)
                elif not on and ch in (1, 2) and not (self.cc_held and self.ocp_message):
                    self.cc_flag[ch] = False
        elif m := re.fullmatch(r"OUTP:TRACK ([012])", line):
            self.track = int(m[1])
        elif m := re.fullmatch(r"(CH[12]):(VOLT|CURR)\?", line):
            self._reply = f"{self.sp[int(m[1][2])][m[2] == 'CURR']:.3f}"
        elif m := re.fullmatch(r"MEAS:(VOLT|CURR|POWE)\? CH([12])", line):
            ch = int(m[2])
            v = self.sp[ch][0] if self.out[ch] else 0.0
            self._reply = {"VOLT": f"{v:.3f}", "CURR": "0.000", "POWE": "0.000"}[m[1]]
        elif line == "SYST:STAT?":
            register = self.stat()
            if self._lagging and self.now() < self._lagging[0]:
                register = self._lagging[1]
            self._reply = f"0x{register:x}"
        elif line == "*IDN?":
            self._reply = "Siglent Technologies,SPD3303X,SPDTEST,1.01.01.03.12R2 V6.3"
        elif line.endswith("?"):
            self._reply = None

    def read(self, timeout=None):
        r, self._reply = self._reply, None
        if r is None:
            raise NoReply("no reply")
        return r

    def close(self):
        pass


@pytest.fixture
def fake():
    return FakeSupply()


def psu(fake, **limits):
    return SPD3303X(fake, Limits(**limits), settle_s=0, confirm_s=0.2, slow_write_s=0.05)


def test_status_decode():
    st = Status.decode(0x4)
    assert st.tracking == "independent" and not st.any_output_on
    assert Status.decode(0xC).tracking == "series"
    assert Status.decode(0x8).tracking == "parallel"
    st = Status.decode(0x4 | 0x10 | 0x2)
    assert st.ch1.output and not st.ch2.output and st.ch2.mode == "CC" and st.ch1.mode == "CV"


def test_idn(fake):
    assert psu(fake).idn()["model"] == "SPD3303X"


def test_set_and_readback(fake):
    p = psu(fake)
    assert p.set_voltage(1, 3.3) == 3.3
    assert p.set_current(1, 0.25) == 0.25
    assert "CH1:CURR 0.250" in fake.sent


@pytest.mark.parametrize("value", [-1, 33, math.nan, math.inf])
def test_rejects_bad_values_without_sending(fake, value):
    with pytest.raises(LimitError):
        psu(fake).set_voltage(1, value)
    assert not any(s.startswith("CH1:VOLT ") for s in fake.sent)


def test_configured_limit(fake):
    p = psu(fake, ch1_volts=5.0)
    p.set_voltage(1, 5.0)
    with pytest.raises(LimitError, match="limit of 5"):
        p.set_voltage(1, 5.1)
    p.set_voltage(2, 12)  # CH2 unaffected


def test_silent_ignore_is_caught(fake):
    p = psu(fake)
    real = fake.write
    fake.write = lambda line: real(line) if not line.startswith("CH1:VOLT ") else fake.sent.append(line)
    with pytest.raises(SupplyError, match="reads back"):
        p.set_voltage(1, 1.0)


def test_output_on_checks_live_setpoints(fake):
    p = psu(fake, ch1_volts=5.0)
    fake.sp[1] = [12.0, 0.1]  # changed at the front panel
    with pytest.raises(LimitError):
        p.output(1, True)
    assert "OUTP CH1,ON" not in fake.sent


def test_output_confirmed(fake):
    p = psu(fake)
    assert p.output(1, True)["confirmed"]
    assert fake.out[1]
    p.output(1, False)
    assert not fake.out[1]


def test_output_unconfirmed_raises(fake):
    fake.ignore_output = True
    with pytest.raises(SupplyError, match="still reads off"):
        psu(fake).output(2, True)


def test_ch3_can_be_disabled(fake):
    with pytest.raises(LimitError):
        psu(fake, ch3_enabled=False).output(3, True)
    assert psu(fake).output(3, True)["confirmed"] is False


def test_all_off(fake):
    fake.out = {1: True, 2: True, 3: True}
    psu(fake).all_off()
    assert fake.out == {1: False, 2: False, 3: False}


def test_tracking_requires_outputs_off(fake):
    fake.out[1] = True
    with pytest.raises(SupplyError, match="off before"):
        psu(fake).set_tracking("series")
    fake.out[1] = False
    assert psu(fake).set_tracking("series").tracking == "series"


def test_series_mode_limits(fake):
    p = psu(fake, ch1_volts=10.0)
    p.set_tracking("series")
    with pytest.raises(SupplyError, match="CH2 follows CH1"):
        p.set_voltage(2, 1)
    p.set_voltage(1, 5.0)
    with pytest.raises(LimitError):
        p.set_voltage(1, 5.1)  # 2 x 5.1 V > 10 V
    # no configured limit: series allows the full 32 V per channel
    q = psu(fake)
    assert q.set_voltage(1, 30) == 30


def test_series_output_checks_sum(fake):
    p = psu(fake, ch1_volts=10.0)
    fake.track = 1
    fake.sp[1] = [6.0, 0.1]
    fake.sp[2] = [6.0, 0.1]
    with pytest.raises(LimitError):
        p.output(1, True)


def test_recall_refused_when_on(fake):
    fake.out[2] = True
    with pytest.raises(SupplyError):
        psu(fake).recall(1)


def test_lan_note(fake):
    fake.lan.update(IP="0.0.0.0", DHCP=True)
    info = psu(fake).lan()
    assert info["dhcp"] is True and "note" in info


def test_limits_from_env(monkeypatch):
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "12")
    monkeypatch.setenv("SPD3303X_CH2_MAX_VOLTS", "5")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "9")  # clamped to hardware
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", "0")
    lim = Limits.from_env()
    assert (lim.ch1_volts, lim.ch2_volts, lim.ch1_amps, lim.ch3_enabled) == (12, 5, 3.2, False)
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "abc")
    with pytest.raises(SupplyError):
        Limits.from_env()


def test_coupled_outputs(fake):
    p = psu(fake)
    p.set_tracking("series")
    p.set_voltage(1, 1.5)
    with pytest.raises(SupplyError, match="cannot be switched on its own"):
        p.output(2, True)
    r = p.output(1, True)
    assert fake.out[1] and fake.out[2] and "together" in r["note"]
    p.all_off()
    assert not fake.out[1] and not fake.out[2]
    assert "OUTP CH2,OFF" not in fake.sent and not fake.errors


# ---- regressions from the adversarial review --------------------------------

def test_coupled_setpoints_respect_ch2_limits(fake):
    p = psu(fake, ch2_volts=5.0, ch2_amps=0.1)
    p.set_tracking("series")
    with pytest.raises(LimitError):
        p.set_voltage(1, 20)  # CH2 would copy 20 V
    p.set_tracking("independent")
    p.set_tracking("parallel")
    with pytest.raises(LimitError):
        p.set_current(1, 3.0)  # CH2 would copy 3 A
    assert fake.sp[2] == [0.0, 0.0]


def test_set_channel_validates_both_before_sending(fake):
    p = psu(fake, ch1_amps=1.0)
    with pytest.raises(LimitError):
        p.set_channel(1, volts=12, amps=2)
    assert not any(x.startswith("CH1:VOLT ") for x in fake.sent)


def test_set_channel_lowers_current_first(fake):
    p = psu(fake)
    fake.sp[1] = [3.3, 3.0]
    p.set_channel(1, volts=12, amps=0.05)
    writes = [x for x in fake.sent if x.startswith("CH1:") and not x.endswith("?")]
    assert writes == ["CH1:CURR 0.050", "CH1:VOLT 12.000"]


def test_failed_on_is_rolled_back(fake):
    p = psu(fake)
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "SYST:STAT?" and fake.out[1]:
            fake._reply = None  # status goes silent once the output is on
    fake.write = write
    with pytest.raises(SupplyError, match=r"has been switched off \(confirmed\)"):
        p.output(1, True)
    assert not fake.out[1]


def test_front_panel_change_during_on_is_caught(fake):
    p = psu(fake, ch1_volts=5.0)
    fake.sp[1] = [3.0, 0.1]
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "OUTP CH1,ON":
            fake.sp[1][0] = 12.0  # someone turns the knob
    fake.write = write
    with pytest.raises(SupplyError):
        p.output(1, True)
    assert not fake.out[1]


def test_limit_checked_after_rounding(fake):
    p = psu(fake, ch1_volts=1.2346)
    with pytest.raises(LimitError):
        p.set_voltage(1, 1.2346)  # would be sent as 1.235
    assert p.set_voltage(1, 1.2344) == 1.234


def test_all_off_reports_unconfirmed(fake):
    fake.out[1] = True
    p = psu(fake)
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "SYST:STAT?":
            fake._reply = None
    fake.write = write
    with pytest.raises(SupplyError, match="switching everything off was attempted"):
        p.all_off()


def test_recall_warns_on_series_total(fake):
    p = psu(fake, ch1_volts=10.0)
    real_write = fake.write

    def write(line):
        real_write(line)
        if line == "*RCL 2":
            fake.track, fake.sp[1], fake.sp[2] = 1, [6.0, 0.1], [6.0, 0.1]
    fake.write = write
    assert "warning" in p.recall(2)


@pytest.mark.parametrize("value", ["disabled", "n", "0.0", "nope"])
def test_ch3_enabled_is_strict(monkeypatch, value):
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", value)
    with pytest.raises(SupplyError):
        Limits.from_env()


def test_misspelled_setting_is_refused(monkeypatch):
    monkeypatch.setenv("SPD3303X_MAX_VOLT", "5")
    with pytest.raises(SupplyError, match="unknown setting"):
        Limits.from_env()


def test_connect_parses_limits_before_opening(monkeypatch):
    import siglent_spd3303x.transport as tr
    from siglent_spd3303x.supply import connect

    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "12V")
    monkeypatch.setattr(tr, "open_transport", lambda *a: pytest.fail("opened the supply"))
    with pytest.raises(SupplyError):
        connect()
