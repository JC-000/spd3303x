"""Limits, setpoints and recall: empty cap settings, the 60 V series maximum,
recall with a paused timer or an empty slot, what errors say, partial status,
LAN settings, an OCP of 0 A. Fakes only."""

import asyncio
import re

import pytest

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X, LimitError, Limits, SupplyError
from siglent_spd3303x.transport import NoReply, TransportError, Unreachable

from test_mcp_overrides import Ctx
from test_ramp import LoadFake, clock
from test_supply import FakeSupply, psu

run = asyncio.run


class Lossy(LoadFake):
    """Reads are numbered from 1; reply number `lose` is lost (the command was
    still carried out)."""

    def __init__(self, lose=0):
        super().__init__()
        self.lose, self.reads, self.lost = lose, 0, None

    def read(self, timeout=None):
        self.reads += 1
        if self.reads == self.lose:
            self.lost, self._reply = self.sent[-1], None
            raise NoReply("no reply from the supply")
        return super().read(timeout)


class Odd(FakeSupply):
    """Chosen queries get no reply (None) or a chosen one."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies

    def read(self, timeout=None):
        r = super().read(timeout)
        if self.sent[-1] in self.replies:
            r = self.replies[self.sent[-1]]
            if r is None:
                raise NoReply("no reply")
        return r


def count_reads(action, prepare):
    fake = Lossy()
    prepare(fake)
    action(psu(fake))
    return fake.reads


@pytest.fixture
def server(monkeypatch):
    fake = FakeSupply()
    for name in [n for n in __import__("os").environ if n.startswith("SPD3303X_")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    yield fake
    srv._clear_overrides()


# ---- A3: empty settings ----------------------------------------------------

@pytest.mark.parametrize("name", ["SPD3303X_MAX_VOLTS", "SPD3303X_CH2_MAX_AMPS", "SPD3303X_CH1_MAX_VOLTS",
                                  "SPD3303X_MAX_AMPS", "SPD3303X_MAX_OCP", "SPD3303X_CH1_MAX_OCP"])
@pytest.mark.parametrize("value", ["", "  "])
def test_empty_setting_is_an_error(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(SupplyError, match=f"{name} is set but empty: give a number, or remove it"):
        Limits.from_env()


@pytest.mark.parametrize("value", ["nan", "-1", "inf"])
def test_bad_number_is_an_error(monkeypatch, value):
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", value)
    with pytest.raises(SupplyError):
        Limits.from_env()


def test_server_does_not_start_with_an_empty_cap(monkeypatch):
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "")
    monkeypatch.setattr(srv.mcp, "run", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(SystemExit) as e:
        srv.main()
    assert e.value.code == 2


def test_empty_host_and_serial_still_mean_not_set(monkeypatch):
    import siglent_spd3303x.transport as tr
    got = []
    monkeypatch.setattr(tr, "TcpTransport", lambda *a, **k: pytest.fail("LAN"))
    monkeypatch.setattr(tr, "UsbTransport", lambda serial, **k: got.append(serial))
    monkeypatch.setenv("SPD3303X_HOST", "")
    monkeypatch.setenv("SPD3303X_SERIAL", "")
    Limits.from_env()
    tr.open_transport()
    assert len(got) == 1 and not got[0]


# ---- B6: 60 V in series ----------------------------------------------------

def test_series_takes_30_volts_per_channel():
    fake = FakeSupply()
    fake.track = 1
    p = psu(fake)
    p.set_channel(1, 30, 0.1)
    p.output(1, True)
    assert fake.out[1] and fake.sp[1][0] == 30


def test_series_refuses_more_than_30_volts_and_sends_nothing():
    fake = FakeSupply()
    fake.track = 1
    with pytest.raises(LimitError, match="CH1 voltage 30.5 V is above the 30 V per channel") as e:
        psu(fake).set_channel(1, 30.5, 0.1)
    assert e.value.raises is None
    assert not [c for c in fake.sent if not c.endswith("?")]


@pytest.mark.parametrize("limits", [{}, {"ch1_volts": 5}])
def test_series_live_setpoints_above_30_volts_cannot_be_approved(limits):
    fake = FakeSupply()
    fake.track = 1
    fake.sp = {1: [32.0, 0.1], 2: [32.0, 0.1]}
    with pytest.raises(LimitError, match="30 V per channel") as e:
        psu(fake, **limits).output(1, True)
    assert e.value.raises is None and not fake.out[1]


def test_series_refuses_one_millivolt_above_30_volts():
    fake = FakeSupply()
    fake.track = 1
    with pytest.raises(LimitError) as e:
        psu(fake).set_channel(1, 30.001, 0.1)
    assert e.value.raises is None and fake.sp[1][0] == 0


def test_series_approval_stops_at_60_volts():
    assert Limits(ch1_volts=5).raised({"series_total": 64}).series_volts() == 60


@pytest.mark.parametrize("cap", [None, "5"])
def test_server_refuses_31_volts_in_series_without_asking(server, monkeypatch, cap):
    if cap:
        monkeypatch.setenv("SPD3303X_MAX_VOLTS", cap)
    server.track = 1
    ctx = Ctx(True)
    with pytest.raises(Exception, match="30 V per channel"):
        run(srv.spd_set(1, ctx, volts=31))
    assert not ctx.asked and server.sp[1][0] == 0


@pytest.mark.parametrize("track", [0, 2])
def test_other_modes_still_allow_32_volts(track):
    fake = FakeSupply()
    fake.track = track
    p = psu(fake)
    p.set_channel(1, 32, 0.1)
    p.output(1, True)
    assert fake.out[1]


# ---- B5: paused timers and recall ------------------------------------------

def test_recall_refused_while_a_timer_is_paused():
    fake = FakeSupply()
    p = psu(fake, ch1_volts=12, ch2_volts=12)
    p.set_timer_step(1, 1, 3, 0.5, 5)
    p.set_timer_step(1, 2, 12, 0.5, 500)
    p.set_tracking("series")
    p.set_channel(1, 3, 0.5)
    p.save(3)
    p.set_tracking("independent")
    p.timer(1, True)
    p.output(1, False)
    sent = len(fake.sent)
    with pytest.raises(SupplyError, match="a timer program is paused"):
        p.recall(3)
    assert fake.sent[sent:] == ["SYST:STAT?"] and fake.track == 0


@pytest.mark.parametrize("ch", [1, 2])
def test_recall_refused_for_either_channels_timer(ch):
    fake = FakeSupply()
    fake.timer[ch] = True
    with pytest.raises(SupplyError, match="timer program is paused"):
        psu(fake).recall(1)
    assert not [c for c in fake.sent if c.startswith("*RCL")]


def test_series_switch_on_checks_paused_steps_against_the_combined_cap():
    fake = FakeSupply()
    fake.track = 1
    fake.sp = {1: [3.0, 0.1], 2: [3.0, 0.1]}
    fake.timer[1] = True
    fake.steps[1][0] = [12.0, 0.1, 5]
    with pytest.raises(LimitError) as e:
        psu(fake, ch1_volts=12, ch2_volts=12).output(1, True)
    assert e.value.raises["series_total"] == 24 and not fake.out[1]


@pytest.mark.parametrize("track, key, value", [(1, "series_total", 24), (2, "parallel_total", 2)])
@pytest.mark.parametrize("timers", [(1,), (2,), (1, 2)])
def test_coupled_switch_on_checks_either_channels_paused_steps(track, key, value, timers):
    fake = FakeSupply()
    fake.track = track
    fake.sp = {1: [3.0, 0.1], 2: [3.0, 0.1]}
    for c in timers:
        fake.timer[c], fake.steps[c][0] = True, [12.0, 1.0, 5]
    with pytest.raises(LimitError) as e:
        psu(fake, ch1_volts=12, ch2_volts=12, ch1_amps=1, ch2_amps=1).output(1, True)
    assert e.value.raises[key] == value and not fake.out[1]


def test_series_switch_on_refuses_a_paused_step_above_30_volts():
    fake = FakeSupply()
    fake.track = 1
    fake.timer[1] = True
    fake.steps[1][0] = [31.0, 0.1, 5]
    with pytest.raises(LimitError, match="30 V per channel") as e:
        psu(fake).output(1, True)
    assert e.value.raises is None and not fake.out[1]


def test_timer_steps_are_stored_against_independent_limits():
    fake = FakeSupply()
    fake.track = 1
    psu(fake, ch1_volts=12, ch2_volts=12).set_timer_step(1, 1, 12, 0.1, 5)


# ---- B15: a set that cannot be confirmed -----------------------------------

def _live(fake):
    fake.sp[1], fake.out[1] = [5.0, 0.2], True


@pytest.mark.parametrize("volts, amps", [(12, 0.1), (12, None), (None, 0.1)])
def test_set_with_any_one_reply_lost(volts, amps):
    total = count_reads(lambda p: p.set_channel(1, volts, amps), _live)
    for k in range(1, total + 1):
        fake = Lossy(k)
        _live(fake)
        try:
            result = psu(fake).set_channel(1, volts, amps)
        except (SupplyError, TransportError) as e:
            assert "failed" not in str(e), str(e)
            if any(c.startswith(("CH1:VOLT ", "CH1:CURR ")) for c in fake.sent):
                assert "could not be confirmed" in str(e) and "read it back" in str(e)
            else:
                assert fake.sp[1] == [5.0, 0.2]
        else:
            assert result == tuple(fake.sp[1])


def test_set_returns_the_value_not_changed():
    fake = FakeSupply()
    fake.sp[1] = [5.0, 0.2]
    assert psu(fake).set_channel(1, volts=3) == (3.0, 0.2)
    assert psu(fake).set_channel(1, amps=0.1) == (3.0, 0.1)


# ---- B18 and C9: what a recall reports -------------------------------------

def test_recall_of_an_empty_slot_says_nothing_changed():
    r = psu(FakeSupply()).recall(2)
    assert r["note"] == "nothing changed: memory 2 may be empty, or it holds the settings already in force"


def test_recall_of_the_present_state_says_nothing_changed():
    p = psu(FakeSupply())
    p.set_channel(1, 5, 0.1)
    p.save(1)
    assert p.recall(1)["note"].startswith("nothing changed")


@pytest.mark.parametrize("change", ["sp", "ocp", "steps", "track"])
def test_recall_that_changes_something_keeps_the_note(change):
    fake = FakeSupply()
    p = psu(fake)
    p.save(1)
    if change == "sp":
        fake.sp[2] = [1.0, 0.1]
    elif change == "ocp":
        fake.ocp[2] = 1.0
    elif change == "steps":
        fake.steps[2][4] = [1.0, 0.1, 5]
    else:
        fake.track = 1
    assert p.recall(1)["note"].startswith("the recall also restored")


def test_recall_warning_says_what_happens_next():
    fake = FakeSupply()
    fake.sp[2] = [9.0, 0.1]
    r = psu(fake, ch2_volts=5).recall(1)
    assert r["warning"].endswith(WARNING_END)


WARNING_END = ("; switching on will be refused, or ask for approval where the user can allow it, "
               "until they are corrected")


@pytest.mark.parametrize("state", ["series_31_volts", "ocp_zero"])
def test_recall_warning_is_true_where_nobody_can_approve(state):
    fake = FakeSupply()
    limits = {}
    if state == "series_31_volts":
        fake.track, fake.sp = 1, {1: [31.0, 0.1], 2: [31.0, 0.1]}
    else:
        fake.ocp[1], limits = 0.0, {"ch1_ocp": 1.0}
    p = psu(fake, **limits)
    assert p.recall(1)["warning"].endswith(WARNING_END)  # no promise of a question, no "lowered"
    with pytest.raises(LimitError) as e:
        p.output(1, True)
    assert e.value.raises is None


# ---- C5: errors that say what was done -------------------------------------

def _recalled(fake):
    fake.mem[1] = {"sp": {1: [9.0, 0.1], 2: [0.0, 0.0]}, "ocp": {1: 3.5, 2: 3.5},
                   "steps": {c: [[0.0, 0.0, 0] for _ in range(5)] for c in (1, 2)}, "track": 0}


def test_recall_with_any_one_reply_lost():
    total = count_reads(lambda p: p.recall(1), _recalled)
    for k in range(1, total + 1):
        fake = Lossy(k)
        _recalled(fake)
        try:
            psu(fake).recall(1)
        except (SupplyError, TransportError) as e:
            if "*RCL 1" in fake.sent:
                said = ("recalling memory 1 could not be confirmed" if fake.lost == "*OPC?"
                        else "memory 1 was recalled")
                assert said in str(e) and "as a precaution OFF was sent to CH1 and CH2" in str(e), str(e)
                assert "OUTP CH1,OFF" in fake.sent and "OUTP CH2,OFF" in fake.sent
                assert "OUTP CH3,OFF" not in fake.sent
            else:
                assert fake.sp[1] == [0.0, 0.0]
        else:
            pytest.fail(f"reply {k} ({fake.lost}) lost without an error")


def test_recall_that_was_never_sent_is_not_reported_as_done():
    class NoWrite(FakeSupply):
        def write(self, line):
            if line.startswith("*RCL"):
                raise TransportError("USB write failed: timed out")
            super().write(line)

    fake = NoWrite()
    with pytest.raises(SupplyError) as e:
        psu(fake).recall(1)
    assert "*RCL 1" not in fake.sent and "OUTP CH1,OFF" in fake.sent and "OUTP CH3,OFF" not in fake.sent
    assert str(e.value).startswith("recalling memory 1 could not be confirmed (USB write failed: timed out); "
                                   "it may have been carried out; ")
    assert "was recalled" not in str(e.value)


class SwitchesOn(LoadFake):
    """*RCL switches CH1 on (not seen on hardware), and the status then goes."""

    def __init__(self, status_lost=True, stuck=False):
        super().__init__()
        self.status_lost, self.stuck = status_lost, stuck

    def write(self, line):
        if self.stuck and line == "OUTP CH1,OFF":
            self.sent.append(line)
            return
        super().write(line)
        if line.startswith("*RCL"):
            self.out[1] = True

    def read(self, timeout=None):
        if self.status_lost and self.out[1] and self.sent[-1] == "SYST:STAT?":
            self._reply = None
        return super().read(timeout)


def test_recall_that_switches_on_and_loses_the_status_switches_off():
    fake = SwitchesOn()
    with pytest.raises(SupplyError, match="memory 1 was recalled.*read-back failed.*as a precaution"):
        psu(fake).recall(1)
    assert not fake.out[1]


def test_recall_interrupted_after_it_switched_on_switches_off():
    class CtrlC(SwitchesOn):
        pressed = False

        def read(self, timeout=None):
            r = super().read(timeout)
            if self.out[1] and not self.pressed and self.sent[-1] == "SYST:STAT?":
                self.pressed = True
                raise KeyboardInterrupt
            return r

    fake = CtrlC(status_lost=False)
    with pytest.raises(KeyboardInterrupt):
        psu(fake).recall(1)
    assert fake.pressed and not fake.out[1]


def test_recall_reports_a_switch_off_that_could_not_be_confirmed():
    fake = SwitchesOn(stuck=True)
    with pytest.raises(SupplyError) as e:
        psu(fake).recall(1)
    assert str(e.value).endswith(
        "OFF was acknowledged for CH1, but its state could not be read back: check the front panel; "
        "OFF for CH2 was acknowledged"), str(e.value)


class BothOn(LoadFake):
    """*RCL switches `on` on (not seen on hardware), the next status is lost, and
    the first `drop` OFF commands for CH2 never arrive."""

    def __init__(self, on=(1, 2), drop=0):
        super().__init__()
        self.on, self.drop, self.lose_status = on, drop, False

    def write(self, line):
        if line == "OUTP CH2,OFF" and self.drop:
            self.drop -= 1
            self.sent.append(line)
            raise TransportError("write failed")
        super().write(line)
        if line.startswith("*RCL"):
            self.out.update({c: True for c in self.on})
            self.lose_status = True

    def read(self, timeout=None):
        r = super().read(timeout)
        if self.lose_status and self.sent[-1] == "SYST:STAT?":
            self.lose_status = False
            raise NoReply("no reply")
        return r


@pytest.mark.parametrize("on", [(1,), (2,), (1, 2)])
@pytest.mark.parametrize("drop", [0, 2])
def test_failed_recall_switches_off_ch1_and_ch2_and_leaves_ch3(on, drop):
    fake = BothOn(on, drop)
    fake.out[3] = True
    with pytest.raises(SupplyError) as e:
        psu(fake).recall(1)
    assert fake.out == {1: False, 2: False, 3: True}
    assert "OUTP CH3,OFF" not in fake.sent
    assert str(e.value).endswith(
        "as a precaution OFF was sent to CH1 and CH2 (not CH3, which a recall does not change): "
        "CH1 and CH2 have been switched off (confirmed)"), str(e.value)


def test_failed_recall_says_when_ch2_stays_on():
    fake = BothOn((2,), drop=99)
    with pytest.raises(SupplyError, match="CH2 STILL READS ON"):
        psu(fake).recall(1)
    assert fake.out[2]


def test_interrupted_recall_leaves_ch3():
    class CtrlC(BothOn):
        def read(self, timeout=None):
            if self.lose_status and self.sent[-1] == "SYST:STAT?":
                self.lose_status = False
                raise KeyboardInterrupt
            return super().read(timeout)

    fake = CtrlC()
    fake.out[3] = True
    with pytest.raises(KeyboardInterrupt):
        psu(fake).recall(1)
    assert fake.out == {1: False, 2: False, 3: True}


def test_recall_that_switches_on_and_cannot_be_switched_off_says_both():
    fake = SwitchesOn(status_lost=False, stuck=True)
    with pytest.raises(SupplyError, match="recalling memory 1 switched an output on; switching everything off"):
        psu(fake).recall(1)


class LanFails(FakeSupply):
    def __init__(self, at=None, ignore=None):
        super().__init__()
        self.at, self.ignore = at, ignore
        self.lan["DHCP"] = True

    def write(self, line):
        if self.ignore and line.startswith(self.ignore):
            self.sent.append(line)
            return
        super().write(line)

    def read(self, timeout=None):
        if self.at and self.sent[-1] == "*OPC?" and self.sent[-2].startswith(self.at):
            raise NoReply("no reply")
        return super().read(timeout)


def _set_lan(fake):
    return psu(fake).set_lan(False, "192.168.1.50", "255.255.255.0", "192.168.1.1")


def test_lan_change_that_stops_part_way_lists_what_was_done():
    with pytest.raises(SupplyError, match="MASK 255.255.255.0.*may itself have been applied") as e:
        _set_lan(LanFails(at="MASK"))
    assert str(e.value).endswith("already applied: DHCP OFF, IP 192.168.1.50")


def test_lan_change_that_stops_at_the_first_command():
    with pytest.raises(SupplyError) as e:
        _set_lan(LanFails(at="DHCP"))
    assert str(e.value).endswith("already applied: nothing confirmed")


def test_lan_settings_that_read_back_wrong_list_what_was_done():
    with pytest.raises(SupplyError, match="not as set: mask") as e:
        _set_lan(LanFails(ignore="MASK "))
    # the mask did not stick, so it is not listed
    assert str(e.value).endswith("already applied: DHCP OFF, IP 192.168.1.50, GATE 192.168.1.1")


def test_lan_settings_none_of_which_stuck_are_not_called_applied():
    fake = LanFails(ignore="MASK ")
    fake.lan["DHCP"] = False
    with pytest.raises(SupplyError, match="not as set: mask") as e:
        psu(fake).set_lan(mask="255.255.255.0")
    assert str(e.value).endswith("already applied: nothing confirmed")


def test_lan_read_back_that_fails_lists_what_was_done():
    class Mute(FakeSupply):
        def read(self, timeout=None):
            if self.sent[-1] != "*OPC?":
                raise NoReply("no reply")
            return super().read(timeout)

    with pytest.raises(SupplyError, match="could not be read back") as e:
        psu(Mute()).set_lan(dhcp=True)
    assert str(e.value).endswith("already applied: DHCP ON")


# ---- C6: a partial status --------------------------------------------------

def test_status_survives_a_garbled_selected_channel():
    fake = Odd({"INST?": "CH3"})
    fake.out[1] = True
    snap = psu(fake).snapshot()
    assert snap["selected"] is None and snap["channels"]["CH1"]["output"] is True
    assert snap["channels"]["CH2"]["set_volts"] == 0 and snap["tracking"] == "independent"
    assert [e.split(":")[0] for e in snap["errors"]] == ["selected", "ocp_message"]


def test_status_survives_an_unanswered_measurement():
    snap = psu(Odd({"MEAS:CURR? CH2": None})).snapshot()
    ch2 = snap["channels"]["CH2"]
    assert ch2["amps"] is None and ch2["volts"] == 0 and ch2["watts"] == 0 and ch2["timer"] == "off"
    assert snap["errors"] == ["CH2 amps: no reply"]


def test_status_with_any_one_reply_lost():
    total = count_reads(lambda p: p.snapshot(), lambda f: None)
    for k in range(2, total + 1):
        snap = psu(Lossy(k)).snapshot()
        assert snap["channels"]["CH1"]["output"] is False
    with pytest.raises(NoReply):
        psu(Lossy(1)).snapshot()  # without the status there is nothing to report


def test_status_stops_when_the_supply_is_unreachable():
    class Gone(FakeSupply):
        def read(self, timeout=None):
            if self.sent[-1] == "MEAS:VOLT? CH2":
                raise Unreachable("cannot connect")
            return super().read(timeout)

    fake = Gone()
    fake.out[1] = True
    snap = psu(fake).snapshot()
    assert fake.sent[-1] == "MEAS:VOLT? CH2"  # nothing further is tried
    assert snap["channels"]["CH1"]["output"] is True and snap["channels"]["CH1"]["set_volts"] == 0
    assert snap["channels"]["CH2"]["amps"] is None and "ocp_message" not in snap
    assert snap["errors"][0] == "CH2 volts: cannot connect"
    assert snap["errors"][1:] and all(e.endswith("not read (the supply could not be reached)")
                                      for e in snap["errors"][1:])


def test_status_gives_up_on_a_silent_supply_after_two_reads():
    class Silent(FakeSupply):
        def read(self, timeout=None):
            if self.sent[-1] != "SYST:STAT?":
                raise NoReply("no reply")
            return super().read(timeout)

    fake = Silent()
    fake.out[1] = True
    snap = psu(fake).snapshot()
    assert len(fake.sent) == 3 and snap["channels"]["CH1"]["output"] is True
    assert snap["errors"][:2] == ["selected: no reply", "CH1 set_volts: no reply"]
    assert snap["errors"][2] == "CH1 set_amps: not read (two reads in a row went unanswered)"


def test_status_keeps_reading_when_unanswered_reads_are_apart():
    snap = psu(Odd({"INST?": None, "CH1:CURR?": None, "MEAS:CURR? CH2": None})).snapshot()
    assert snap["channels"]["CH2"]["watts"] == 0
    assert not [e for e in snap["errors"] if "not read" in e]


def test_normal_status_has_no_errors_key():
    assert "errors" not in psu(FakeSupply()).snapshot()


# ---- C9: timer errors and LAN addresses ------------------------------------

def test_old_queue_entries_are_reported_apart():
    fake = FakeSupply()
    fake.errors.append("-113,Undefined header,OTHER")
    step = psu(fake).set_timer_step(1, 1, 5, 0.1, 3)
    assert step["earlier_errors"] == ["-113,Undefined header,OTHER"] and "errors" not in step
    assert "earlier_errors" not in psu(fake).set_timer_step(1, 1, 5, 0.1, 3)


@pytest.mark.parametrize("kw", [{"mask": "0.0.0.255"}, {"mask": "255.0.255.0"}, {"ip": "0.0.0.0"},
                                {"ip": "255.255.255.255"}])
def test_bad_addresses_are_refused_before_anything_is_sent(kw):
    fake = FakeSupply()
    with pytest.raises(SupplyError):
        psu(fake).set_lan(dhcp=False, **kw)
    assert fake.sent == []


def test_gateway_zero_means_none_and_is_allowed():
    now = psu(FakeSupply()).set_lan(dhcp=False, mask="255.255.255.255", gateway="0.0.0.0")
    assert now["gateway"] == "0.0.0.0"


def test_old_queue_entries_survive_a_failed_read_back():
    class Ignores(FakeSupply):
        def write(self, line):
            if line.startswith("TIME:SET "):
                self.sent.append(line)
                return
            super().write(line)

    fake = Ignores()
    fake.errors.append("-113,Undefined header,OLD")
    with pytest.raises(SupplyError, match="earlier errors: .*-113,Undefined header,OLD"):
        psu(fake).set_timer_step(1, 1, 5, 0.1, 3)


# ---- C17: an OCP of 0 A ----------------------------------------------------

@pytest.mark.parametrize("track", [0, 1, 2])
def test_ocp_of_zero_does_not_count_as_armed(track):
    fake = FakeSupply()
    fake.track = track
    fake.ocp = {1: 0.0, 2: 0.0}
    with pytest.raises(LimitError, match="CH1 over-current protection reads 0 A.*between 0.001 A and 1 A") as e:
        psu(fake, ch1_ocp=1.0, ch2_ocp=1.0).output(1, True)
    assert e.value.raises is None and not fake.out[1]


def test_ocp_below_one_milliamp_does_not_count_as_armed():
    fake = Odd({"CH1:OCP?": "0.0005"})
    with pytest.raises(LimitError, match="does not count as armed") as e:
        psu(fake, ch1_ocp=1.0).output(1, True)
    assert e.value.raises is None and not fake.out[1]
    assert "does not count as armed" in psu(fake, ch1_ocp=1.0).recall(1)["warning"]


def test_ocp_of_zero_without_a_requirement_changes_nothing():
    fake = FakeSupply()
    fake.ocp[1] = 0.0
    psu(fake).output(1, True)
    assert fake.out[1]


def test_recall_warns_about_an_ocp_of_zero():
    fake = FakeSupply()
    fake.ocp[1] = 0.0
    assert "does not count as armed" in psu(fake, ch1_ocp=1.0).recall(1)["warning"]


# ---- B21: a silent supply --------------------------------------------------

def test_lan_on_a_silent_supply_is_an_error():
    queries = {q: None for q in ("IP?", "MASK?", "GATE?", "DHCP?")}
    with pytest.raises(NoReply, match="any LAN query"):
        psu(Odd(queries)).lan()
    del queries["IP?"]
    assert psu(Odd(queries)).lan()["ip"] == "169.254.100.10"


def test_failed_recall_on_a_dead_link_does_not_claim_a_switch_off():
    class Dies(FakeSupply):
        dead = False

        def write(self, line):
            if self.dead:
                self.sent.append(line)
                raise Unreachable("cannot connect to x")
            super().write(line)
            self.dead = line.startswith("*RCL")

    fake = Dies()
    with pytest.raises(SupplyError) as e:
        psu(fake).recall(1)
    assert "OUTP CH2,OFF" in fake.sent and "OUTP CH1,OFF" in fake.sent and "OUTP CH3,OFF" not in fake.sent
    assert "have been switched off" not in str(e.value)
    assert "the supply could not be reached" in str(e.value)
    assert str(e.value).endswith("; OFF for CH2 was not acknowledged and may not have got there"), str(e.value)
