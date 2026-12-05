"""Driver tests against a simulated supply (no hardware)."""

import math
import re

import pytest

from siglent_spd3303x.supply import SPD3303X, LimitError, Limits, Status, SupplyError
from siglent_spd3303x.transport import NoReply, Transport


class FakeSupply(Transport):
    """Models the behaviour seen on hardware: setpoints out of range are
    silently ignored, unknown queries get no reply, status bits per the
    programming guide (tracking bits verified on a real unit)."""

    name = "fake"

    def __init__(self):
        self.sp = {1: [0.0, 0.0], 2: [0.0, 0.0]}
        self.out = {1: False, 2: False, 3: False}
        self.track = 0
        self.sent: list[str] = []
        self._reply: str | None = None
        self.ignore_output = False
        self.errors: list[str] = []

    def stat(self) -> int:
        bits = {0: 0b01, 1: 0b11, 2: 0b10}[self.track] << 2
        return bits | self.out[1] << 4 | self.out[2] << 5

    def write(self, line):
        self.sent.append(line)
        if m := re.fullmatch(r"CH([12]):(VOLT|CURR) ([\d.]+)", line):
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
                self.out[ch] = on
                if self.track and ch == 1:
                    self.out[2] = on
        elif m := re.fullmatch(r"OUTP:TRACK ([012])", line):
            self.track = int(m[1])
        elif m := re.fullmatch(r"(CH[12]):(VOLT|CURR)\?", line):
            self._reply = f"{self.sp[int(m[1][2])][m[2] == 'CURR']:.3f}"
        elif m := re.fullmatch(r"MEAS:(VOLT|CURR|POWE)\? CH([12])", line):
            ch = int(m[2])
            v = self.sp[ch][0] if self.out[ch] else 0.0
            self._reply = {"VOLT": f"{v:.3f}", "CURR": "0.000", "POWE": "0.000"}[m[1]]
        elif line == "SYST:STAT?":
            self._reply = f"0x{self.stat():x}"
        elif line == "*IDN?":
            self._reply = "Siglent Technologies,SPD3303X,SPDTEST,1.01.01.03.12R2 V6.3"
        elif line == "IP?":
            self._reply = "0.0.0.0"
        elif line == "DHCP?":
            self._reply = "DHCP:ON"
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
    return SPD3303X(fake, Limits(**limits), settle_s=0, confirm_s=0.2)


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
    assert fake.sent[-2] == "CH1:CURR 0.250"


@pytest.mark.parametrize("value", [-1, 33, math.nan, math.inf])
def test_rejects_bad_values_without_sending(fake, value):
    with pytest.raises(LimitError):
        psu(fake).set_voltage(1, value)
    assert not any(s.startswith("CH1:VOLT ") for s in fake.sent)


def test_configured_limit(fake):
    p = psu(fake, ch1_volts=5.0)
    p.set_voltage(1, 5.0)
    with pytest.raises(LimitError, match="configured limit of 5"):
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
    info = psu(fake).lan()
    assert info["dhcp"] is True and "note" in info and info["mask"] is None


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
