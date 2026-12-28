"""Switching on and off, status and all-off when replies are lost, odd or
never come (simulated supply only)."""

import pytest

from siglent_spd3303x.supply import SupplyError
from siglent_spd3303x.transport import NoReply, TransportError, Unreachable

from test_ramp import LoadFake, clock
from test_supply import FakeSupply, psu

ALL_OFFS = ["OUTP CH1,OFF", "OUTP CH2,OFF", "OUTP CH3,OFF"]


class Faulty(LoadFake):
    """Reads are numbered from 1; read `bad` loses its reply (the command was
    still carried out), and with `persist` every later one too."""

    def __init__(self, bad=None, persist=False):
        super().__init__()
        self.bad, self.persist, self.reads = bad, persist, 0

    def read(self, timeout=None):
        self.reads += 1
        if self.bad is not None and (self.reads == self.bad or self.persist and self.reads > self.bad):
            self._reply = None
            raise NoReply("no reply")
        return super().read(timeout)


class Odd(FakeSupply):
    """Answers the given queries with a fixed text."""

    def __init__(self, replies):
        super().__init__()
        self.replies = replies

    def write(self, line):
        super().write(line)
        if line in self.replies:
            self._reply = self.replies[line]


class Lost(FakeSupply):
    """Loses the confirmation of the given command (after carrying it out)."""

    def __init__(self, command, error=None):
        super().__init__()
        self.command, self.error = command, error

    def read(self, timeout=None):
        if self.sent[-2:] == [self.command, "*OPC?"]:
            self._reply = None
            raise self.error or NoReply("no reply")
        return super().read(timeout)


# ---- B2: a status that cannot be believed ----------------------------------

@pytest.mark.parametrize("reply", ["1", "0", "2", "0x0"])
def test_implausible_status_is_not_off(clock, reply):
    fake = Odd({"SYST:STAT?": reply})
    fake.out[1] = True
    fake.ignore_output = True
    with pytest.raises(SupplyError, match="tracking mode unknown.*cannot be confirmed off"):
        psu(fake).output(1, False)
    assert "OUTP CH1,OFF" in fake.sent
    fake.sent.clear()
    with pytest.raises(SupplyError, match="cannot be confirmed off"):
        psu(fake).all_off()
    assert set(ALL_OFFS) <= set(fake.sent)


def test_plausible_status_still_confirms():
    fake = Odd({"SYST:STAT?": "0x4"})
    assert psu(fake).output(1, False)["confirmed"]


def test_off_is_still_sent_in_an_unknown_mode(clock):  # draft test_S105
    fake = FakeSupply()
    fake.out[1] = True
    fake.stat = lambda: fake.out[1] << 4
    with pytest.raises(SupplyError, match="unknown"):
        psu(fake).output(1, False)
    assert not fake.out[1]


# ---- A4: switching off with lost replies -----------------------------------

@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("track", [0, 1, 2])
def test_output_off_with_any_reply_lost(clock, track, persist):
    for k in range(1, 30):
        fake = Faulty(k, persist)
        fake.track = track
        fake.out[1] = True
        fake.out[2] = bool(track)
        try:
            psu(fake).output(1, False)
        except (SupplyError, TransportError):
            pass
        else:
            assert not fake.out[1] and not (track and fake.out[2]), k
        assert "OUTP CH1,OFF" in fake.sent, k


def test_off_error_says_whether_off_was_acknowledged(clock):
    fake = Faulty(1, persist=True)
    fake.out[1] = True
    with pytest.raises(SupplyError, match="OFF was sent but not acknowledged; its state is unknown"):
        psu(fake).output(1, False)
    fake = FakeSupply()
    fake.out[1] = True
    fake.ignore_output = True
    with pytest.raises(SupplyError, match="OFF was acknowledged by the supply; its state is unknown"):
        psu(fake).output(1, False)  # draft test_S44


@pytest.mark.parametrize("on", [False, True])
def test_ch2_off_in_series_with_the_mode_unread(clock, on):
    fake = Faulty(1)
    fake.track = 1
    fake.out[1] = fake.out[2] = on
    with pytest.raises(SupplyError, match="series mode.*this OFF did nothing"):
        psu(fake).output(2, False)
    assert fake.out[2] is on


# ---- A5, B19: CH3 -----------------------------------------------------------

def test_ch3_on_with_the_confirmation_lost():
    fake = Lost("OUTP CH3,ON")
    with pytest.raises(SupplyError, match="CH3 may be on.*OFF was acknowledged"):
        psu(fake).output(3, True)
    assert "OUTP CH3,OFF" in fake.sent and not fake.out[3]


def test_ch3_on_interrupted():
    fake = Lost("OUTP CH3,ON", KeyboardInterrupt())
    p = psu(fake)
    with pytest.raises(KeyboardInterrupt):
        p.output(3, True)
    assert "OUTP CH3,OFF" in fake.sent and not fake.out[3]
    assert not p.energized


def test_ch3_off_not_acknowledged():
    fake = Lost("OUTP CH3,OFF")
    with pytest.raises(SupplyError, match="CH3 may still be on"):
        psu(fake).output(3, False)
    assert fake.sent.count("OUTP CH3,OFF") == 2


def test_ch3_off_takes_expected_values():
    fake = FakeSupply()
    fake.out[3] = True
    assert not psu(fake).output(3, False, expect_volts=5)["output"]
    assert "OUTP CH3,OFF" in fake.sent and not fake.out[3]


# ---- B17: expected values and a timer ---------------------------------------

@pytest.mark.parametrize("track, ch_timer", [(0, 1), (1, 2)])
@pytest.mark.parametrize("expect", [{"expect_volts": 1}, {"expect_amps": 0.1}])
def test_expected_values_with_a_paused_timer_are_refused(track, ch_timer, expect):
    fake = FakeSupply()
    fake.track = track
    fake.timer[ch_timer] = True
    with pytest.raises(SupplyError, match=f"CH{ch_timer} has a paused timer program"):
        psu(fake).output(1, True, **expect)
    assert not any(s.startswith("OUTP") for s in fake.sent)


def test_running_timer_is_not_called_paused():
    fake = FakeSupply()
    fake.timer[1] = fake.out[1] = True
    with pytest.raises(SupplyError, match="running timer program.*left on"):
        psu(fake).output(1, True, expect_volts=0)
    assert not any(s.startswith("OUTP") for s in fake.sent)


def test_paused_timer_still_resumes_without_expected_values():
    fake = FakeSupply()
    fake.steps[1][0] = [1.0, 0.1, 30]
    fake.timer[1] = True
    assert "resumed" in psu(fake).output(1, True)["note"]
    fake = FakeSupply()
    fake.steps[1][0] = [9.0, 0.1, 30]
    fake.timer[1] = True
    with pytest.raises(SupplyError, match="limit of 5"):
        psu(fake, ch1_volts=5).output(1, True)
    assert "OUTP CH1,ON" not in fake.sent


# ---- C3: what a failed switch-on says ---------------------------------------

def test_already_on_is_said():
    fake = FakeSupply()
    fake.sp[1] = [12.0, 0.1]
    fake.out[1] = True
    with pytest.raises(SupplyError, match="already ON and voltage is 12.000 V.*left on"):
        psu(fake).output(1, True, 5.0, 0.1)
    assert fake.out[1] and not any(s.startswith("OUTP") for s in fake.sent)


class SeriesTrip(LoadFake):
    """In series mode CH2's OCP cuts the output too, leaving CH2's CC flag."""

    def trip(self):
        if self.out[1] and self.amps(2) >= self.ocp[2]:
            self.out[1] = self.out[2] = False
            self.cc_flag[2] = True


def test_series_trip_by_ch2_is_named(clock):
    fake = SeriesTrip(ohms=20.0)
    fake.track = 1
    fake.sp = {1: [5.0, 1.0], 2: [5.0, 1.0]}
    fake.ocp = {1: 3.5, 2: 0.1}
    with pytest.raises(SupplyError, match="CH2's over-current protection cut the series output off at 0.1 A"
                       r".*; CH1 has been switched off \(confirmed\)"):
        psu(fake).output(1, True)


def test_a_cc_flag_from_before_is_not_a_trip(clock):
    fake = FakeSupply()
    fake.sp[1] = [5.0, 0.0]
    fake.cc_flag[1] = True
    fake.ignore_output = True
    with pytest.raises(SupplyError) as e:
        psu(fake).output(1, True)
    assert "over-current" not in str(e.value) and "switching CH1 on failed" in str(e.value)


def test_trip_message_does_not_hide_a_failed_off(clock):
    class NoOff(FakeSupply):
        def write(self, line):
            if line == "OUTP CH1,OFF":
                raise TransportError("write failed")
            super().write(line)

    fake = NoOff()
    fake.trip_on_switch_on = True
    with pytest.raises(SupplyError, match=r"over-current protection cut it off"
                       r".*; CH1 has been switched off \(confirmed\)"):
        psu(fake).output(1, True)


# ---- C4: nan ----------------------------------------------------------------

def test_nan_ocp_does_not_meet_a_requirement():
    fake = Odd({"CH1:OCP?": "nan"})
    with pytest.raises(SupplyError, match="not a finite number"):
        psu(fake, ch1_ocp=0.5).output(1, True)
    assert "OUTP CH1,ON" not in fake.sent


def test_nan_current_stops_a_ramp(clock):
    class Nan(LoadFake):
        def write(self, line):
            super().write(line)
            if line == "MEAS:CURR? CH1":
                self._reply = "nan"

    fake = Nan(ohms=20.0)
    with pytest.raises(SupplyError, match="not a finite number"):
        psu(fake).ramp(1, 6, 1.0, 3, abort_amps=0.1)
    assert "OUTP CH1,OFF" in fake.sent and not fake.out[1]


# ---- C8: a paused timer is mentioned -----------------------------------------

def test_off_says_the_timer_is_only_paused():
    fake = FakeSupply()
    fake.timer[1] = fake.out[1] = True
    assert "paused, not stopped" in psu(fake).output(1, False)["note"]
    assert "note" not in psu(FakeSupply()).output(1, False)


# ---- B12: all-off when the supply cannot be reached --------------------------

class Dead(FakeSupply):
    """Each command raises Unreachable after 15 s while `failing(line)`."""

    name = "lan 192.0.2.1:5025"

    def __init__(self, clock, failing=lambda line: True):
        super().__init__()
        self.clock, self.failing, self.tried = clock, failing, []

    def write(self, line):
        self.tried.append(line)
        if self.failing(line):
            self.clock.sleep(15)
            raise Unreachable("cannot connect")
        super().write(line)


def test_all_off_gives_up_on_an_unreachable_supply(clock):
    fake = Dead(clock)
    start = clock.now
    with pytest.raises(SupplyError) as e:
        psu(fake).all_off()
    assert clock.now - start <= 31
    assert fake.tried == ["SYST:STAT?", "OUTP CH1,OFF"]  # no second attempt
    text = str(e.value)
    assert "cannot be reached over lan 192.0.2.1:5025" in text and "(USB)" in text
    for cmd in ("OUTP CH2,OFF", "OUTP CH3,OFF", "TIME CH1,OFF", "TIME CH2,OFF"):
        assert f"{cmd}: not sent" in text


def test_all_off_with_lost_replies_sends_everything(clock):
    fake = Faulty(1, persist=True)
    with pytest.raises(SupplyError) as e:
        psu(fake).all_off()
    for cmd in ALL_OFFS + ["TIME CH1,OFF", "TIME CH2,OFF"]:
        assert fake.sent.count(cmd) == 2
    assert "cannot be reached" not in str(e.value)


def test_all_off_carries_on_after_one_unreachable(clock):
    left = [1]
    fake = Dead(clock, lambda line: bool(left) and bool(left.pop()))
    fake.out = {1: True, 2: True, 3: True}
    fake.timer[1] = True
    psu(fake).all_off()
    assert set(ALL_OFFS + ["TIME CH1,OFF"]) <= set(fake.sent)
    assert not any(fake.out.values())


def test_all_off_forgets_an_unreachable_once_answered(clock):
    failed = []

    def first_off(line):
        if line == "OUTP CH1,OFF" and not failed:
            failed.append(line)
            return True
        return False

    fake = Dead(clock, first_off)
    fake.timer = {1: True, 2: True}
    psu(fake).all_off()  # the one that failed was sent again: nothing left to report
    assert set(ALL_OFFS + ["TIME CH1,OFF", "TIME CH2,OFF"]) <= set(fake.sent)


# ---- review findings -----------------------------------------------------------

def test_all_off_with_replies_lost_after_one_unreachable_sends_everything(clock):  # F1 (b)
    class LostAfter(Dead):
        def read(self, timeout=None):
            self._reply = None
            self.clock.sleep(5)
            raise NoReply("no reply")

    left = [1]
    fake = LostAfter(clock, lambda line: bool(left) and bool(left.pop()))
    fake.out = {1: True, 2: True, 3: True}
    with pytest.raises(SupplyError) as e:
        psu(fake).all_off()
    for cmd in ALL_OFFS + ["TIME CH1,OFF", "TIME CH2,OFF"]:
        assert fake.sent.count(cmd) == 2
    assert not any(fake.out.values())
    assert "not sent" not in str(e.value) and "cannot be reached over" not in str(e.value)


class NoWrite(FakeSupply):
    """OUTP commands (all, or OFF only) never leave."""

    def __init__(self, only="OUTP", error=Unreachable):
        super().__init__()
        self.error = error
        self.only, self.tried = only, []

    def write(self, line):
        self.tried.append(line)
        if line.startswith(self.only) and line.endswith("OFF"):
            raise self.error("cannot connect to the supply")
        super().write(line)


@pytest.mark.parametrize("ch", [1, 2, 3])
def test_off_that_never_left_is_not_called_sent(clock, ch):  # F2
    fake = NoWrite(error=TransportError)  # Unreachable: one attempt, tested below
    fake.out[ch] = True
    with pytest.raises(SupplyError, match="may not have been sent.*cannot connect to the supply") as e:
        psu(fake).output(ch, False)
    assert "OFF was sent" not in str(e.value)
    assert fake.tried.count(f"OUTP CH{ch},OFF") == 2  # F5: two attempts


def test_ch3_on_clean_up_that_never_left_is_not_called_sent():  # F2, F5
    class NoCh3(NoWrite):
        def write(self, line):
            if line == "OUTP CH3,ON":
                raise TransportError("write failed")
            super().write(line)

    fake = NoCh3("OUTP CH3")
    with pytest.raises(SupplyError, match="CH3 may be on.*may not have been sent.*cannot connect") as e:
        psu(fake).output(3, True)
    assert "OFF was sent" not in str(e.value)
    assert fake.tried.count("OUTP CH3,OFF") == 2


def test_stray_status_reply_is_not_reported_as_a_trip(clock):  # F3
    class Stray(FakeSupply):
        def write(self, line):
            if line == "OUTP CH1,OFF":
                raise TransportError("write failed")
            super().write(line)
            if line == "SYST:STAT?" and self.out[1]:
                self._reply = "1"

    fake = Stray()
    with pytest.raises(SupplyError) as e:
        psu(fake).output(1, True)
    assert fake.out[1]
    assert "over-current" not in str(e.value) and "OFF was sent to CH1 but not acknowledged" in str(e.value)


# ---- lead's decisions at G1 ------------------------------------------------------

def all_on(fake):
    fake.out = {1: True, 2: True, 3: True}
    return fake


@pytest.mark.parametrize("cmd", ALL_OFFS)
def test_all_off_resends_what_hit_unreachable(clock, cmd):  # G1 item 1 (F1 a)
    left = [cmd]
    fake = all_on(Dead(clock, lambda line: bool(left) and line == left[0] and bool(left.pop())))
    result = psu(fake).all_off()  # everything was delivered and read back: not an error
    assert not any(fake.out.values()) and not result["ch1"]
    assert fake.tried.count(cmd) == 2


def test_all_off_resends_a_timer_stop_that_hit_unreachable(clock):
    left = [1]
    fake = all_on(Dead(clock, lambda line: line == "TIME CH2,OFF" and bool(left) and bool(left.pop())))
    fake.timer = {1: True, 2: True}
    psu(fake).all_off()
    assert not any(fake.timer.values()) and fake.tried.count("TIME CH2,OFF") == 2


class Outage(FakeSupply):
    """The first reply is lost, then nothing connects until `until` seconds in; each
    failed connection takes `cost` s."""

    name = "lan 192.0.2.1:5025"

    def __init__(self, clock, until, cost=15.3):
        super().__init__()
        self.clock, self.start, self.until, self.cost = clock, clock.now, until, cost
        self.first, self.tried = True, []

    def write(self, line):
        self.tried.append(line)
        if not self.first and self.clock.now - self.start < self.until:
            self.clock.sleep(self.cost)
            raise Unreachable("cannot connect")
        super().write(line)

    def read(self, timeout=None):
        if self.first:
            self.first, self._reply = False, None
            self.clock.sleep(5)
            raise NoReply("no reply")
        return super().read(timeout)


def test_all_off_delivers_every_off_after_a_lost_reply_and_an_outage(clock):
    fake = all_on(Outage(clock, until=17.5))  # one Unreachable ends at 20.3 s
    psu(fake).all_off()
    assert not any(fake.out.values())


def test_all_off_names_what_was_never_acknowledged(clock):
    fake = all_on(Outage(clock, until=1000))
    fake.timer = {1: True, 2: True}
    with pytest.raises(SupplyError) as e:
        psu(fake).all_off()
    assert "OFF was never acknowledged for: CH1, CH2, CH3, CH1's timer, CH2's timer." in str(e.value)
    assert clock.now - fake.start <= 36


def test_all_off_tries_an_off_even_when_the_status_read_used_up_the_time(clock):
    fake = all_on(Dead(clock))
    fake.clock = type("Slow", (), {"sleep": lambda _, s: clock.sleep(27.3)})()
    with pytest.raises(SupplyError):
        psu(fake).all_off()
    assert fake.tried == ["SYST:STAT?", "OUTP CH1,OFF"]


@pytest.mark.parametrize("ch", [1, 2, 3])
def test_single_off_over_a_dead_link_is_tried_once(clock, ch):  # G1 item 2 (F4)
    fake = all_on(Dead(clock))
    with pytest.raises(SupplyError, match="could not be reached and OFF was not delivered"):
        psu(fake).output(ch, False)
    assert fake.tried == ([] if ch == 3 else ["SYST:STAT?"]) + [f"OUTP CH{ch},OFF"]


def test_single_off_lost_then_unreachable_does_not_say_it_never_left(clock):
    class LostThenGone(Dead):
        def read(self, timeout=None):
            self.failing = lambda line: True
            self._reply = None
            raise NoReply("no reply")

    fake = LostThenGone(clock, lambda line: False)
    with pytest.raises(SupplyError, match="could not be reached and OFF was sent but not acknowledged"):
        psu(fake).output(3, False)
    assert fake.tried == ["OUTP CH3,OFF", "*OPC?", "OUTP CH3,OFF"]


def test_single_off_does_not_read_again_once_unreachable(clock):
    fake = all_on(Dead(clock, lambda line: line == "SYST:STAT?"))
    with pytest.raises(SupplyError, match="OFF was acknowledged"):
        psu(fake).output(2, False)
    assert fake.tried == ["SYST:STAT?", "OUTP CH2,OFF", "*OPC?", "SYST:STAT?"]


class Interrupted(LoadFake):
    """Ctrl-C while reply number `at` is read (the command was carried out)."""

    def __init__(self, at):
        super().__init__()
        self.at, self.reads = at, 0

    def read(self, timeout=None):
        self.reads += 1
        if self.reads == self.at:
            self._reply = None
            raise KeyboardInterrupt()
        return super().read(timeout)


@pytest.mark.parametrize("track", [0, 1, 2])
def test_ctrl_c_at_any_read_of_a_switch_on_leaves_it_off(clock, track):  # G1 item 3 (F6)
    for k in range(1, 60):
        fake = Interrupted(k)
        fake.track = track
        fake.sp = {1: [5.0, 1.0], 2: [5.0, 1.0]}
        try:
            psu(fake).output(1, True, expect_volts=5)
        except KeyboardInterrupt:
            assert not fake.out[1], k
        else:
            assert k > fake.reads and fake.out[1]
            return
    raise AssertionError("never ran to the end")


@pytest.mark.parametrize("ch", [1, 2])
def test_ctrl_c_in_the_first_status_read_of_a_switch_off_still_sends_off(clock, ch):
    fake = all_on(Interrupted(1))
    with pytest.raises(KeyboardInterrupt):
        psu(fake).output(ch, False)
    assert f"OUTP CH{ch},OFF" in fake.sent and not fake.out[ch]
