"""The shared pieces of the fix job: ramp's stop check, the confirmed switch-off
helper, the Unreachable error and recall_warnings. Fakes only."""

import asyncio
import socket
import time

import pytest

from siglent_spd3303x.supply import RAMP_CHECK_S, LimitError, Limits, SupplyError
from siglent_spd3303x.transport import TcpTransport, TransportError, Unreachable

from test_ramp import LoadFake, clock
from test_supply import FakeSupply, psu


def outp(fake):
    return [c for c in fake.sent if c.startswith("OUTP ")]


def writes(fake):
    return [c for c in fake.sent if c.startswith(("CH1:", "OUTP ")) and "?" not in c]


class StopOnCall:
    """A stop check that raises `exc` on its `n`th call (never when n is 0)."""

    def __init__(self, n, exc=None):
        self.n, self.exc, self.calls = n, exc or SupplyError("x"), 0

    def __call__(self):
        self.calls += 1
        if self.calls == self.n:
            raise self.exc


def short_ramp(p, check):
    return p.ramp(1, 2, 0.02, 4, steps=2, check=check)


# ---- K1: ramp(check=) ------------------------------------------------------

def count_calls(clock):
    """Calls of a whole short ramp, and the call at the top of step 2."""
    fake, seen = LoadFake(), []
    check = StopOnCall(0)

    def recording():
        check()
        seen.append(sum(c.startswith("CH1:VOLT ") for c in fake.sent))

    assert short_ramp(psu(fake), recording)["completed"]
    # seen counts voltage writes: 0 before the first, 1 (0 V) at the top of step 1,
    # 2 during step 1's wait and at the top of step 2, 3 during step 2's wait
    return check.calls, len(seen) - seen.count(3)


def test_check_stops_before_anything_is_sent(clock):
    fake = LoadFake()
    with pytest.raises(SupplyError, match="^soft start not started: x; nothing was changed on the supply$"):
        short_ramp(psu(fake), StopOnCall(1))
    assert not writes(fake)


def test_check_stops_at_every_later_call(clock):
    total, top_of_step_2 = count_calls(clock)
    assert total > 10 and 2 < top_of_step_2 < total
    for n in range(2, total + 1):
        fake = LoadFake()
        with pytest.raises(SupplyError) as e:
            short_ramp(psu(fake), StopOnCall(n))
        step = 1 if n < top_of_step_2 else 2
        assert f"soft start stopped at step {step} of 2: x; CH1 has been switched off" in str(e.value), n
        assert outp(fake)[-1] == "OUTP CH1,OFF" and fake.out[1] is False, n


@pytest.mark.parametrize("n,step", [(2, 1), (5, 1), (0, 2)])  # top of step 1, mid-wait, the last call
def test_check_stop_names_the_step(clock, n, step):
    n = n or count_calls(clock)[0]
    fake = LoadFake()
    with pytest.raises(SupplyError, match=f"stopped at step {step} of 2: x"):
        short_ramp(psu(fake), StopOnCall(n))
    assert outp(fake)[-1] == "OUTP CH1,OFF" and fake.out[1] is False


@pytest.mark.parametrize("exc", [KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize("n", [1, 5])
def test_check_base_exception_passes_through(clock, exc, n):
    fake = LoadFake()
    stop = exc()
    with pytest.raises(exc) as e:
        short_ramp(psu(fake), StopOnCall(n, stop))
    assert e.value is stop
    if n == 1:
        assert not writes(fake)
    else:
        assert outp(fake)[-1] == "OUTP CH1,OFF" and fake.out[1] is False


def test_check_is_called_at_least_every_check_interval(clock):
    fake, times = LoadFake(), []
    r = psu(fake).ramp(1, 2, 0.02, 16, steps=2, check=lambda: times.append(clock.monotonic()))
    assert r["completed"] and times[-1] - times[0] == pytest.approx(16)
    assert max(b - a for a, b in zip(times, times[1:])) <= RAMP_CHECK_S + 1e-9


def test_check_interrupts_a_long_step():
    fake = LoadFake()
    p = psu(fake)
    t0 = time.monotonic()

    def check():
        if time.monotonic() - t0 >= 1.0:
            raise SupplyError("x")

    with pytest.raises(SupplyError, match="stopped at step 1 of 2: x"):
        p.ramp(1, 2, 0.02, 4, steps=2, check=check)
    assert time.monotonic() - t0 < 1.6
    assert [c for c in fake.sent if c.startswith("CH1:VOLT ")] == ["CH1:VOLT 0.000", "CH1:VOLT 1.000"]


def test_without_check_the_commands_are_unchanged(clock):
    fake = LoadFake()
    psu(fake).ramp(1, 2, 0.02, 2, steps=2)
    st, sp = ["SYST:STAT?"], ["CH1:VOLT?", "CH1:CURR?"]

    def step(v):
        return [*st, *sp, f"CH1:VOLT {v}", "*OPC?", "CH1:VOLT?", *st,
                "MEAS:VOLT? CH1", "MEAS:CURR? CH1", "MEAS:POWE? CH1"]

    assert fake.sent == [
        *st, "INST?", "INST CH1", "*OPC?",
        # setpoints to 0 V with the limit
        *st, *sp, "CH1:VOLT 0.000", "*OPC?", "CH1:VOLT?", "CH1:CURR 0.020", "*OPC?", "CH1:CURR?",
        # switch on, checked before and after
        *st, *sp, *sp, "OUTP CH1,ON", "*OPC?", *st, *sp, *sp, *sp, "CH1:OCP?",
        *step("1.000"), *step("2.000"), *sp,
    ]


# ---- K2: _off_and_confirm --------------------------------------------------

class Stubborn(FakeSupply):
    """CH1 on; chosen queries get no reply or a chosen reply, chosen outputs stay on."""

    def __init__(self, silent=(), stuck=(), replies=None):
        super().__init__()
        self.out[1] = True
        self.silent, self.stuck, self.replies = set(silent), set(stuck), replies or {}

    def write(self, line):
        super().write(line)
        for ch in self.stuck:
            self.out[ch] = True
        if line in self.silent:
            self._reply = None
        elif line in self.replies:
            self._reply = self.replies[line]


def test_off_confirmed():
    fake = Stubborn()
    assert psu(fake)._off_and_confirm(1) == ("off", "CH1 has been switched off (confirmed)")
    assert outp(fake) == ["OUTP CH1,OFF"] and not fake.out[1]


def test_off_ignored_reads_on():
    fake = Stubborn()
    fake.ignore_output = True
    state, text = psu(fake)._off_and_confirm(1)
    assert (state, text) == ("on", "CH1 STILL READS ON after OFF was sent twice: switch it off at the front panel")
    assert outp(fake).count("OUTP CH1,OFF") >= 2


def test_off_read_on_stays_on_when_the_link_then_dies(clock):
    """Replies lost from number k on, for every k: once a status that reads on
    got through, the answer is "on", not "could not be read back"."""

    class LinkDies(Stubborn):
        def __init__(self, k):
            super().__init__()
            self.k, self.replies_due, self.read_on = k, 0, False

        def write(self, line):
            super().write(line)
            if line.endswith("?"):
                self.replies_due += 1
                if self.replies_due >= self.k:
                    self._reply = None
                elif line == "SYST:STAT?":
                    self.read_on = True

    k, served_all = 0, False
    while not served_all:
        k += 1
        fake = LinkDies(k)
        fake.ignore_output = True
        state, _ = psu(fake)._off_and_confirm(1)
        assert state == ("on" if fake.read_on else "unconfirmed"), k
        served_all = fake.replies_due < k
    assert k > 3


def test_off_keeps_reading_until_it_reads_off(clock):
    class SlowToSwitch(Stubborn):
        reads = 0

        def write(self, line):
            super().write(line)
            if line == "SYST:STAT?":
                self.reads += 1
                if self.reads == 1:
                    self._reply = "0x14"  # independent, CH1 still on

    fake = SlowToSwitch()
    p = psu(fake)
    p.confirm_s = 1.0
    assert p._off_and_confirm(1)[0] == "off"
    assert fake.reads == 2 and outp(fake) == ["OUTP CH1,OFF"]


class LosesFirstAck(Stubborn):
    """The *OPC? after the first `cmd` gets no reply."""

    def __init__(self, cmd):
        super().__init__()
        self.cmd, self.lost = cmd, False

    def write(self, line):
        super().write(line)
        if line == "*OPC?" and self.sent[-2] == self.cmd and not self.lost:
            self.lost, self._reply = True, None


def test_off_resends_an_unacknowledged_timer_stop():
    fake = LosesFirstAck("TIME CH1,OFF")
    assert psu(fake)._off_and_confirm(1, timer=True)[0] == "off"
    assert fake.sent.count("TIME CH1,OFF") == 2


def test_ramp_cleanup_resends_an_unacknowledged_off(clock):
    class RampLosesOffAck(LoadFake):
        lost = False

        def write(self, line):
            super().write(line)
            if line == "*OPC?" and self.sent[-2] == "OUTP CH1,OFF" and not self.lost:
                self.lost, self._reply = True, None

    fake = RampLosesOffAck()
    with pytest.raises(SupplyError, match="CH1 has been switched off"):
        short_ramp(psu(fake), StopOnCall(5))
    assert outp(fake).count("OUTP CH1,OFF") == 2 and not fake.out[1]


def test_falsy_check_is_still_called(clock):
    class Falsy(StopOnCall):
        def __len__(self):
            return 0

    for n in (1, 5):
        fake = LoadFake()
        with pytest.raises(SupplyError, match=": x;"):
            short_ramp(psu(fake), Falsy(n))
        assert not fake.out[1]


def test_limit_error_starts_without_epoch_or_state():
    e = LimitError("x")
    assert (e.epoch, e.state) == (None, None)


def test_off_unreadable_but_acknowledged():
    state, text = psu(Stubborn(silent={"SYST:STAT?"}))._off_and_confirm(1)
    assert state == "unconfirmed"
    assert text == "OFF was acknowledged for CH1, but its state could not be read back: check the front panel"


def test_off_unreadable_and_not_acknowledged():
    fake = Stubborn(silent={"SYST:STAT?", "*OPC?"})
    state, text = psu(fake)._off_and_confirm(1)
    assert state == "unconfirmed" and outp(fake).count("OUTP CH1,OFF") == 2
    assert text == ("OFF was sent to CH1 but not acknowledged, and its state could not be read back: "
                    "check the front panel")


def test_off_coupled_checks_both_channels():
    fake = Stubborn(stuck={2})
    fake.track = 1
    assert psu(fake)._off_and_confirm(1, coupled=True)[0] == "on"
    fake.stuck = set()
    assert psu(fake)._off_and_confirm(1, coupled=True)[0] == "off"


def test_off_stops_the_timer_first():
    fake = Stubborn()
    fake.timer[1] = True
    assert psu(fake)._off_and_confirm(1, timer=True)[0] == "off"
    assert fake.sent.index("TIME CH1,OFF") < fake.sent.index("OUTP CH1,OFF")


def test_off_needs_the_timer_bit_clear():
    class TimerStays(Stubborn):
        def write(self, line):
            super().write(line)
            self.timer[1] = True

    fake = TimerStays()
    assert psu(fake)._off_and_confirm(1, timer=True)[0] == "on"
    assert not fake.out[1]
    assert psu(fake)._off_and_confirm(1)[0] == "off"


def test_off_unknown_tracking_mode_is_unconfirmed():
    assert psu(Stubborn(replies={"SYST:STAT?": "1"}))._off_and_confirm(1)[0] == "unconfirmed"


def test_off_lets_interrupts_through():
    class Interrupted(Stubborn):
        def write(self, line):
            if line == "SYST:STAT?":
                raise KeyboardInterrupt
            super().write(line)

    with pytest.raises(KeyboardInterrupt):
        psu(Interrupted())._off_and_confirm(1)


# ---- K3: Unreachable -------------------------------------------------------

def test_unreachable_when_no_connection_opens():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    t = TcpTransport("127.0.0.1", port)
    try:
        with pytest.raises(Unreachable, match="cannot connect to 127.0.0.1") as e:
            t._connect(attempts=1, timeout=0.2)
        assert isinstance(e.value, TransportError)
    finally:
        t.close()


# ---- K4: recall_warnings ---------------------------------------------------

def warnings(fake, **limits):
    p = psu(fake, **limits)
    n = len(fake.sent)
    out = p.recall_warnings(p.status())
    assert all(c.endswith("?") or "? " in c for c in fake.sent[n:])  # queries only
    return out


def test_recall_warnings_nothing_wrong():
    assert warnings(FakeSupply()) == []


def test_recall_warnings_setpoint_over_limit():
    fake = FakeSupply()
    fake.sp[1] = [8.0, 0.1]
    [w] = warnings(fake, ch1_volts=5)
    assert "CH1 voltage setpoint 8 V" in w


def test_recall_warnings_ocp_above_required():
    [w] = warnings(FakeSupply(), ch1_ocp=0.5)
    assert w == "CH1 over-current protection is 3.5 A, above the 0.5 A this project requires"


def test_recall_warnings_parallel_uses_ch2_requirement_for_ch1():
    fake = FakeSupply()
    fake.track = 2
    [w] = warnings(fake, ch2_ocp=0.5)
    assert w.startswith("CH1 over-current protection is 3.5 A")


# ---- K2 amended after R-W0: coupling from the status, Unreachable -----------

def reads_on(*names):
    what = " and ".join(f"{n} STILL READS ON" for n in names)
    them = "it" if len(names) == 1 else "them"
    return f"{what} after OFF was sent twice: switch {them} off at the front panel"


@pytest.mark.parametrize("track", [1, 2])  # series, parallel
def test_off_coupled_status_checks_both_channels_unasked(clock, track):
    fake = Stubborn(stuck={2})
    fake.track = track
    assert psu(fake)._off_and_confirm(1) == ("on", reads_on("CH2"))


def test_off_independent_leaves_the_other_channel_alone():
    fake = Stubborn(stuck={2})
    assert psu(fake)._off_and_confirm(1)[0] == "off" and fake.out[2]


def test_off_names_everything_that_reads_on(clock):
    fake = Stubborn(stuck={1, 2})
    fake.track = 1
    assert psu(fake)._off_and_confirm(1) == ("on", reads_on("CH1", "CH2"))


def test_off_names_the_timer_alone(clock):
    class TimerStays(Stubborn):
        def write(self, line):
            super().write(line)
            self.timer[1] = True

    assert psu(TimerStays())._off_and_confirm(1, timer=True) == ("on", reads_on("CH1's timer"))


def test_off_unknown_mode_checks_both_channels(clock):
    # 0x20: tracking bits 00 (unknown), CH2 on; 0x0: nothing on, still no "off"
    fake = Stubborn(replies={"SYST:STAT?": "0x20"})
    assert psu(fake)._off_and_confirm(1) == ("on", reads_on("CH2"))
    fake = Stubborn(replies={"SYST:STAT?": "0x0"})
    assert psu(fake)._off_and_confirm(1)[0] == "unconfirmed"


class GoesAway(Stubborn):
    """The LAN is gone from the `k`th command or query on."""

    def __init__(self, k):
        super().__init__()
        self.k, self.tried = k, []

    def write(self, line):
        self.tried.append(line)
        if len(self.tried) >= self.k:
            raise Unreachable("cannot connect to x")
        super().write(line)


@pytest.mark.parametrize("timer", [False, True])
def test_off_unreachable_makes_one_attempt(clock, timer):
    fake = GoesAway(1)
    state, text = psu(fake)._off_and_confirm(1, timer=timer)
    assert fake.tried == ["TIME CH1,OFF" if timer else "OUTP CH1,OFF"]
    assert state == "unconfirmed"
    assert text == ("OFF was sent to CH1 but not acknowledged, and its state could not be read back: "
                    "check the front panel; the supply could not be reached, so OFF may not have got there")


@pytest.mark.parametrize("ignored", [False, True])
def test_off_stops_at_the_first_unreachable(clock, ignored):
    """The link goes at command k, for every k: nothing is tried after it, and
    a status that read on is not forgotten."""
    k, served_all = 0, False
    while not served_all:
        k += 1
        fake = GoesAway(k)
        fake.stuck = {1} if ignored else set()  # CH1 stays on whatever is sent
        state, text = psu(fake)._off_and_confirm(1, timer=True)
        served_all = len(fake.tried) < k
        assert len(fake.tried) <= k, k
        assert ("could not be reached" in text) == (not served_all), k
        read_status = "SYST:STAT?" in fake.tried[:k - 1]
        if ignored:
            assert state == ("on" if read_status else "unconfirmed"), k
        else:
            assert state == ("off" if read_status else "unconfirmed"), k
        assert ("has been switched off" in text) == (state == "off"), k
    assert k > 5


def test_off_on_then_unreachable_says_off_went_once(clock):
    class GoneForTheResend(Stubborn):
        def write(self, line):
            if line == "OUTP CH1,OFF" and "SYST:STAT?" in self.sent:
                raise Unreachable("cannot connect to x")
            super().write(line)

    fake = GoneForTheResend()
    fake.ignore_output = True
    assert psu(fake)._off_and_confirm(1) == (
        "on", "CH1 STILL READS ON after OFF was sent once: switch it off at the front panel; "
              "the supply could not be reached")


def test_off_lost_reply_still_tries_twice():
    fake = Stubborn(silent={"*OPC?"})
    assert psu(fake)._off_and_confirm(1)[0] == "off"
    assert outp(fake) == ["OUTP CH1,OFF"] * 2
