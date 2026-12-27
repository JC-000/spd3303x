"""Required over-current protection and the soft start (ramp), against the
simulated supply with a resistive load."""

import asyncio
import re

import pytest

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.supply as supply_mod
from siglent_spd3303x.supply import SPD3303X, LimitError, Limits, SupplyError

from test_mcp_overrides import Ctx
from test_supply import FakeSupply, psu


class LoadFake(FakeSupply):
    """A resistor on each channel: the current is V/R up to the limit (then CC),
    and over-current protection switches the output off when the current
    reaches its setting. In series mode either channel's setting switches both
    outputs off (verified). In parallel mode CH2's setting is ignored, the CC
    flags are set whenever the outputs are on and CH1 reads the combined
    current; after a trip both flags stay set until the message is cleared
    (verified)."""

    # False: a series trip leaves no CC flag (status 0xc, as recorded after the
    # verified series trips). True: the other variant, since BENCH X9 has not
    # settled what CH2's trip reads
    series_trip_cc = False

    def __init__(self, ohms=2000.0):
        super().__init__()
        self.ohms = {1: ohms, 2: ohms}
        self.extra_amps = {1: 0.0, 2: 0.0}  # a fault: current beyond Ohm's law

    def amps(self, ch):
        if not self.out[ch]:
            return 0.0
        v, limit = self.sp[ch]
        if self.track == 2:
            limit = 2 * limit
        return min(v / self.ohms[ch] + self.extra_amps[ch], limit)

    def trip(self):
        for ch in (1, 2):
            if self.track == 2 and ch == 2:
                continue
            if self.trip_delay_s and self.now() < self.on_since[ch] + self.trip_delay_s:
                continue
            if self.out[ch] and self.amps(ch) >= self.ocp[ch]:
                self.out[ch] = False
                if self.track:
                    self.out[1] = self.out[2] = False
                if self.track == 2:
                    self.cc_flag = {1: True, 2: True}
                    self.cc_held = True
                else:
                    self.cc_flag[ch] = self.track == 0 or self.series_trip_cc
                self.ocp_message = True

    def stat(self):
        self.trip()
        for ch in (1, 2):
            if self.out[ch]:
                v, limit = self.sp[ch]
                self.cc_flag[ch] = self.track == 2 or self.amps(ch) >= limit - 1e-9
        return super().stat()

    def write(self, line):
        if m := re.fullmatch(r"MEAS:CURR\? CH([12])", line):
            self.sent.append(line)
            self.advance()
            self.trip()
            self._reply = f"{self.amps(int(m[1])):.3f}"
            return
        super().write(line)


class Clock:
    """Fake time for supply.py: sleeps advance the clock instantly."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, s):
        self.now += max(0.0, s)


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(supply_mod, "time", c)
    return c


# ---- required OCP --------------------------------------------------------

def test_ocp_requirement_from_env(monkeypatch):
    monkeypatch.setenv("SPD3303X_MAX_OCP", "1.5")
    monkeypatch.setenv("SPD3303X_CH2_MAX_OCP", "0.2")
    lim = Limits.from_env()
    assert (lim.ch1_ocp, lim.ch2_ocp) == (1.5, 0.2)
    monkeypatch.setenv("SPD3303X_MAX_OCP", "4")
    with pytest.raises(SupplyError, match="between 0.001 and 3.5"):
        Limits.from_env()


def test_switch_on_refused_until_ocp_armed():
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.5)
    p.set_channel(1, 3, 0.1)
    with pytest.raises(LimitError, match="over-current protection is 3.5 A .off.*at or below 0.5 A") as e:
        p.output(1, True)
    assert e.value.raises == {"ch1_ocp": 3.5}
    assert not fake.out[1] and "OUTP CH1,ON" not in fake.sent
    p.set_ocp(1, 0.5)
    assert p.output(1, True)["output"] is True


def test_ocp_requirement_parallel_uses_ch1_only():
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.5, ch2_ocp=0.5)
    p.set_tracking("parallel")
    p.set_ocp(1, 0.4)  # CH2's is ignored by the supply in parallel mode, so not required
    p.set_channel(1, 3, 0.1)
    assert p.output(1, True)["output"] is True


def test_timer_start_needs_ocp():
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.5)
    p.set_timer_step(1, 1, 2, 0.1, 5)
    with pytest.raises(LimitError, match="over-current protection"):
        p.timer(1, True)
    assert not fake.timer[1]


def test_raising_ocp_above_requirement_only_while_off():
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.5)
    p.set_ocp(1, 0.5)
    p.set_channel(1, 3, 0.1)
    p.output(1, True)
    with pytest.raises(LimitError, match="output is on") as e:
        p.set_ocp(1, 1.0)
    assert e.value.raises == {"ch1_ocp": 1.0} and fake.ocp[1] == 0.5
    p.set_ocp(1, 0.3)  # lowering is always fine
    p.output(1, False)
    assert p.set_ocp(1, 3.5) == 3.5  # restoring with the output off is fine


def test_raised_keeps_no_requirement_as_none():
    assert Limits().raised({"ch1_ocp": 3.5}).ch1_ocp is None
    assert Limits(ch1_ocp=0.5).raised({"ch1_ocp": 3.5}).ch1_ocp == 3.5


def test_warning_when_ocp_below_current_limit():
    fake = LoadFake()
    p = psu(fake)
    p.set_ocp(1, 0.05)
    p.set_channel(1, 3, 0.1)
    assert "soft start" in p.output(1, True)["warning"]


# ---- OCP message signs -----------------------------------------------------

def test_message_sign_off_with_cc_flag():
    fake = LoadFake()
    p = psu(fake)
    fake.track = 2
    fake.cc_flag = {1: True, 2: True}  # seen after a parallel-mode trip (0xb)
    assert "CH1 is off with its CC flag set" in p.snapshot()["ocp_message"]


# ---- ramp ----------------------------------------------------------------

def test_ramp_reaches_target(clock):
    fake = LoadFake()
    p = psu(fake)
    seen = []
    r = p.ramp(1, 10, 0.02, 10, on_step=seen.append)
    assert r["completed"] and r["output"] and fake.out[1] and fake.sp[1] == [10.0, 0.02]
    assert [e["set_volts"] for e in r["log"]] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]
    assert seen == r["log"] and r["log"][-1]["mode"] == "CV"
    assert 9.9 <= r["log"][-1]["t"] <= 10.5  # command time does not add up
    # switched on at 0 V, with the limit already in place
    on = fake.sent.index("OUTP CH1,ON")
    assert "CH1:VOLT 0.000" in fake.sent[:on] and "CH1:CURR 0.020" in fake.sent[:on]


def test_ramp_stops_on_abort_amps(clock):
    fake = LoadFake(ohms=100)
    p = psu(fake)
    r = p.ramp(1, 10, 0.5, 10, abort_amps=0.035)
    assert not r["completed"] and "above the 0.035 A abort level" in r["stopped"]
    assert r["log"][-1]["set_volts"] == 4.0 and not fake.out[1]


def test_ramp_stops_when_held_in_current_limit(clock):
    fake = LoadFake(ohms=100)
    p = psu(fake)
    r = p.ramp(1, 10, 0.03, 10)  # 3 V and up is current-limited
    assert not r["completed"] and "current limit" in r["stopped"]
    assert [e["mode"] for e in r["log"]][-2:] == ["CC", "CC"] and not fake.out[1]


def test_ramp_reports_ocp_trip(clock):
    fake = LoadFake()
    p = psu(fake)
    p.set_ocp(1, 0.004)
    r = p.ramp(1, 10, 0.02, 10)  # 4 mA at 8 V
    assert not r["completed"] and "went off at 8 V" in r["stopped"]


def test_ramp_parallel_ignores_cc_flags(clock):
    fake = LoadFake()
    p = psu(fake)
    p.set_tracking("parallel")
    r = p.ramp(1, 10, 0.02, 5)
    assert r["completed"], r
    with pytest.raises(SupplyError, match="already on"):
        p.ramp(1, 5, 0.02, 5)
    p.output(1, False)
    with pytest.raises(SupplyError, match="ramp CH1"):
        p.ramp(2, 5, 0.02, 5)


def test_ramp_parallel_stops_at_combined_limit(clock):
    fake = LoadFake(ohms=100)
    p = psu(fake)
    p.set_tracking("parallel")
    r = p.ramp(1, 10, 0.02, 10)  # 40 mA combined at 4 V
    assert not r["completed"] and "current limit" in r["stopped"]


def test_ramp_checks_before_anything_changes(clock):
    fake = LoadFake()
    p = psu(fake, ch1_volts=5)
    with pytest.raises(LimitError):
        p.ramp(1, 12, 0.02, 10)
    for bad in (dict(seconds=0.5), dict(seconds=1000), dict(steps=1), dict(seconds=5, steps=10),
                dict(abort_amps=-1), dict(abort_amps=True)):
        kw = dict(seconds=10) | bad
        with pytest.raises(SupplyError):
            p.ramp(1, 3, 0.02, **kw)
    assert not any(c.startswith(("CH1:", "OUTP")) for c in fake.sent)


def test_ramp_needs_ocp_when_required(clock):
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.1)
    with pytest.raises(LimitError, match="over-current protection"):
        p.ramp(1, 3, 0.02, 5)
    assert not fake.out[1]


def test_ramp_switches_off_on_error_and_interrupt(clock, monkeypatch):
    for exc in (SupplyError("link lost"), KeyboardInterrupt()):
        fake = LoadFake()
        p = psu(fake)
        real = p.measure
        calls = []

        def flaky(ch):
            calls.append(ch)
            if len(calls) == 3:
                raise exc
            return real(ch)

        monkeypatch.setattr(p, "measure", flaky)
        with pytest.raises(type(exc) if isinstance(exc, KeyboardInterrupt) else SupplyError,
                           match=None if isinstance(exc, KeyboardInterrupt) else "switched off"):
            p.ramp(1, 10, 0.02, 10)
        assert not fake.out[1] and fake.sent[-1] != "OUTP CH1,ON"


# ---- MCP -----------------------------------------------------------------

@pytest.fixture
def mcp_fake(monkeypatch, clock):
    fake = LoadFake()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "5")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "0.5")
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    yield fake
    srv._clear_overrides()


def test_mcp_ramp_and_approval(mcp_fake):
    r = asyncio.run(srv.spd_ramp(1, 4, 0.02, 4, Ctx()))
    assert r["completed"] and mcp_fake.out[1]
    srv.spd_all_off()
    ctx = Ctx(False)
    with pytest.raises(srv.ToolError, match="did not approve"):
        asyncio.run(srv.spd_ramp(1, 12, 0.02, 10, ctx))
    assert "soft-start CH1 to 12 V" in ctx.asked[0] and not mcp_fake.out[1]
    with pytest.raises(srv.ToolError, match="at most 60"):
        asyncio.run(srv.spd_ramp(1, 4, 0.02, 120, Ctx()))


def test_mcp_ocp_requirement_asks_user(mcp_fake, monkeypatch):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "0.1")
    asyncio.run(srv.spd_set(1, Ctx(), volts=3, amps=0.02))
    ctx = Ctx(False)
    with pytest.raises(srv.ToolError, match="did not approve"):
        asyncio.run(srv.spd_output(1, True, ctx, 3, 0.02))
    assert "CH1 OCP at or below 0.1 A" in ctx.asked[0] and not mcp_fake.out[1]
    asyncio.run(srv.spd_ocp(1, 0.1, Ctx()))
    assert asyncio.run(srv.spd_output(1, True, Ctx(), 3, 0.02))["output"] is True
    with pytest.raises(srv.ToolError, match="did not approve"):
        asyncio.run(srv.spd_ocp(1, 2, Ctx(False)))
    assert mcp_fake.ocp[1] == 0.1


# ---- memories ------------------------------------------------------------

def test_recall_restores_ocp_and_mode_and_warns():
    fake = LoadFake()
    p = psu(fake, ch1_ocp=0.5)
    p.set_tracking("series"); p.set_channel(1, 2, 0.1); p.set_ocp(1, 0.5)
    p.save(4)
    p.set_tracking("independent"); p.set_ocp(1, 3.5)
    r = p.recall(4)
    assert r["tracking"] == "series" and r["tracking_changed"] and r["ocp_amps"]["CH1"] == 0.5
    assert "warning" not in r
    p.set_tracking("independent"); p.save(5)  # CH1 OCP 0.5
    p.set_ocp(1, 0.5); fake.ocp[1] = 2.0; p.save(3)
    r = p.recall(3)
    assert not r["tracking_changed"] and "above the 0.5 A this project requires" in r["warning"]


def test_recall_of_empty_slot_changes_nothing():
    fake = LoadFake()
    p = psu(fake)
    p.set_channel(1, 1, 0.01)
    r = p.recall(2)
    assert r["CH1"] == {"set_volts": 1.0, "set_amps": 0.01} and not r["tracking_changed"]


def test_mcp_recall_mode_change_ends_approvals(mcp_fake):
    p = SPD3303X(mcp_fake, Limits(), settle_s=0)
    p.set_tracking("series"); p.save(4); p.set_tracking("independent")
    asyncio.run(srv.spd_set(1, Ctx(True), volts=8))  # above the 5 V cap: approved
    assert srv._overrides == {"ch1_volts": 8.0}
    r = srv.spd_recall(4)  # series: 8 V on CH1 would be 16 V at the output
    assert r["tracking"] == "series" and not srv._overrides and "cleared" in r["overrides"]
    srv._overrides["ch1_volts"] = 8.0
    p.set_tracking("series")
    assert "overrides" not in srv.spd_recall(4)  # same mode: approvals stay
