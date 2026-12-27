"""Soft start and timer when something goes wrong part-way. Fakes only."""

import asyncio

import pytest

from siglent_spd3303x.supply import LimitError, SupplyError
from siglent_spd3303x.transport import NoReply

from test_ramp import LoadFake, clock
from test_supply import FakeSupply, psu


class Faulty(LoadFake):
    """The replies numbered in `bad` (from 1) are lost; the command is still
    carried out. With `persist`, every reply from the first of them on."""

    def __init__(self, bad=(), persist=False, ohms=2000.0):
        super().__init__(ohms)
        self.bad, self.persist, self.reads = set(bad), persist, 0

    def read(self, timeout=None):
        self.reads += 1
        if self.reads in self.bad or (self.persist and self.bad and self.reads >= min(self.bad)):
            self._reply = None
            raise NoReply("no reply")
        return super().read(timeout)


def hook(fake, before=None, after=None):
    """Run a function around every command the fake receives."""
    write = fake.write

    def wrapped(line):
        if before and before(line):  # True: the supply ignores the command
            fake.sent.append(line)
            return
        write(line)
        if after:
            after(line)

    fake.write = wrapped


def break_status(fake):
    """Make every later SYST:STAT? go unanswered."""
    def drop(line):
        if line == "SYST:STAT?":
            fake._reply = None
    hook(fake, after=drop)


# ---- B1: ramp --------------------------------------------------------------

def stuck_ramp_fake():
    """Ignores OFF once it has been switched on."""
    fake = LoadFake(ohms=100)

    def after(line):
        if line == "OUTP CH1,ON":
            fake.ignore_output = True

    hook(fake, after=after)
    return fake


def test_ramp_abort_with_off_ignored_is_an_error(clock):
    fake = stuck_ramp_fake()
    with pytest.raises(SupplyError) as e:
        psu(fake).ramp(1, 10, 0.5, 10, abort_amps=0.035)
    text = str(e.value)
    assert text.startswith("soft start stopped: the current reached")
    assert "STILL READS ON" in text and "has been switched off" not in text
    assert "4 steps were logged, the last at 4 V, 0.04 A" in text
    assert fake.out[1]


def test_ramp_failure_with_off_ignored_says_so(clock):
    fake = stuck_ramp_fake()

    def on_step(entry):
        raise SupplyError("link lost")

    with pytest.raises(SupplyError, match=r"soft start failed at step 2 \(link lost\); CH1 STILL READS ON"):
        psu(fake).ramp(1, 10, 0.5, 10, on_step=on_step)


def test_ramp_abort_confirmed_off(clock):
    fake = LoadFake(ohms=100)
    r = psu(fake).ramp(1, 10, 0.5, 10, abort_amps=0.035)
    assert r["completed"] is False and r["output"] is False and not fake.out[1]
    assert r["stopped"].endswith("; CH1 has been switched off (confirmed)")


def test_ramp_check_stop_with_status_unreadable(clock):
    fake = LoadFake()
    calls = []

    def check():
        calls.append(1)
        if len(calls) == 4:
            break_status(fake)
            raise SupplyError("stop now")

    with pytest.raises(SupplyError, match="soft start stopped at step 1 of 5: stop now; OFF was "
                                          "acknowledged for CH1, but its state could not be read back"):
        psu(fake).ramp(1, 10, 0.02, 5, check=check)
    assert not fake.out[1]


def test_ramp_abort_in_series_confirms_both_channels(clock):
    fake = LoadFake(ohms=100)
    p = psu(fake)
    p.set_tracking("series")

    def after(line):  # CH2 stays on whatever is sent
        if line == "OUTP CH1,OFF":
            fake.out[2] = True

    hook(fake, after=after)
    with pytest.raises(SupplyError, match="CH2 STILL READS ON"):
        p.ramp(1, 10, 0.5, 10, abort_amps=0.035)


@pytest.mark.parametrize("exc", [KeyboardInterrupt, asyncio.CancelledError])
@pytest.mark.parametrize("when", ["before OFF", "*OPC?", "SYST:STAT?"])
@pytest.mark.parametrize("kind", ["reason", "failure"])
def test_ctrl_c_while_ramp_switches_off(clock, kind, when, exc):
    """The first OFF does not get through, and Ctrl-C arrives during the clean-up."""
    fake = LoadFake(ohms=100)
    write, read = fake.write, fake.read
    offs, hit = [], []

    def lossy_write(line):
        if line == "OUTP CH1,OFF":
            offs.append(1)
            if len(offs) == 1:
                if when == "before OFF":
                    hit.append(1)
                    raise exc
                fake.sent.append(line)
                return
            if len(offs) == 2:  # the Ctrl-C clean-up's first try: it takes two
                fake.sent.append(line)
                fake._reply = None
                fake.lose_next = True
                return
        write(line)

    def interrupted_read(timeout=None):
        if getattr(fake, "lose_next", False):
            fake.lose_next = False
            raise NoReply("no reply")
        if offs and not hit and fake.sent[-1] == when:
            hit.append(1)
            raise exc
        return read(timeout)

    fake.write, fake.read = lossy_write, interrupted_read

    def on_step(entry):
        raise SupplyError("link lost")

    with pytest.raises(exc):
        psu(fake).ramp(1, 10, 0.5, 10, abort_amps=0.035, on_step=on_step if kind == "failure" else None)
    assert hit and not fake.out[1]


# ---- B1: timer -------------------------------------------------------------

def stuck_timer_fake(then=None):
    """A timer start whose after-start step check fails; OFF is ignored."""
    fake = FakeSupply()
    fake.steps[1][0] = [3.0, 0.1, 100]

    def before(line):
        return then is None and line in ("TIME CH1,OFF", "OUTP CH1,OFF")

    def after(line):
        if line == "TIME CH1,ON":
            fake.steps[1][1] = [20.0, 0.1, 3]  # turned at the front panel
            if then:
                then(fake)

    hook(fake, before, after)
    return fake


def test_timer_failed_start_with_off_ignored(clock):
    fake = stuck_timer_fake()
    with pytest.raises(SupplyError) as e:
        psu(fake, ch1_volts=5).timer(1, True)
    assert "STILL READS ON" in str(e.value) and "have been switched off" not in str(e.value)
    assert fake.out[1]


def test_timer_failed_start_confirmed_off(clock):
    fake = FakeSupply()
    fake.steps[1][0] = [3.0, 0.1, 100]
    hook(fake, after=lambda line: line == "TIME CH1,ON" and fake.steps[1].__setitem__(1, [20.0, 0.1, 3]))
    with pytest.raises(SupplyError, match=r"CH1 has been switched off \(confirmed\)"):
        psu(fake, ch1_volts=5).timer(1, True)
    assert not fake.out[1] and not fake.timer[1]
    assert fake.sent.count("TIME CH1,OFF") == 1


def test_timer_failed_start_status_unreadable(clock):
    fake = FakeSupply()
    fake.steps[1][0] = [3.0, 0.1, 100]

    def after(line):
        if line == "TIME CH1,ON":
            fake.steps[1][1] = [20.0, 0.1, 3]
        if line == "TIME:SET? CH1,5" and fake.timer[1]:
            fake.broken = True
        if line == "SYST:STAT?" and getattr(fake, "broken", False):
            fake._reply = None

    hook(fake, after=after)
    with pytest.raises(SupplyError, match="its state could not be read back"):
        psu(fake, ch1_volts=5).timer(1, True)
    assert fake.sent.count("TIME CH1,OFF") == 1


def never_starts():
    """TIME CH1,ON switches the output on, but the timer bit never appears."""
    fake = FakeSupply()
    fake.steps[1][0] = [4.0, 0.1, 100]
    write = fake.write

    def wrapped(line):
        if line == "TIME CH1,ON":
            fake.sent.append(line)
            fake.out[1] = True
            return
        write(line)

    fake.write = wrapped
    return fake


def test_timer_that_does_not_start_is_stopped_once(clock):
    fake = never_starts()  # stop() is called inside the try: its error must not be handled again
    with pytest.raises(SupplyError, match=r"did not start .*; CH1 has been switched off \(confirmed\)"):
        psu(fake, ch1_volts=5).timer(1, True)
    assert not fake.out[1]
    assert fake.sent.count("TIME CH1,OFF") == 1


def test_ctrl_c_while_a_timer_that_did_not_start_is_stopped(clock):
    fake = never_starts()
    interrupt_once(fake, lambda line: line == "TIME CH1,OFF")
    with pytest.raises(KeyboardInterrupt):
        psu(fake, ch1_volts=5).timer(1, True)
    assert not fake.out[1]
    # the interrupted attempt is not recorded; one clean-up pair follows it
    assert fake.sent.count("TIME CH1,OFF") == 1 and fake.sent.count("OUTP CH1,OFF") == 1


# ---- A6: the read-back after a finished ramp -------------------------------

def ramp_reads(clock):
    fake = Faulty()
    assert psu(fake).ramp(1, 6, 0.1, 3)["completed"]
    return fake.reads


@pytest.mark.parametrize("from_end", [0, 1])  # CH1:CURR?, CH1:VOLT?
def test_ramp_done_but_read_back_lost(clock, from_end):
    fake = Faulty([ramp_reads(clock) - from_end])
    r = psu(fake).ramp(1, 6, 0.1, 3)
    assert r["completed"] and r["output"] and fake.out[1] and fake.sp[1][0] == 6
    assert r["set_volts"] is None and r["set_amps"] is None and len(r["log"]) == 3
    assert r["warning"].startswith("CH1 is ON at 6 V (the ramp completed), but reading its setpoints back")


@pytest.mark.parametrize("persist", [False, True])
def test_ramp_with_any_reply_lost(clock, persist):
    for k in range(1, ramp_reads(clock) + 1):
        fake = Faulty([k], persist)
        try:
            r = psu(fake).ramp(1, 6, 0.1, 3)
        except SupplyError as e:
            assert not fake.out[1], (k, e)
        except NoReply:
            assert not fake.out[1], k
        else:
            assert r["completed"] and fake.out[1] and fake.sp[1][0] == 6, k


def test_ctrl_c_in_final_read_back(clock):
    fake = LoadFake()
    done = []

    def before(line):
        if done and line == "CH1:VOLT?":
            raise KeyboardInterrupt

    hook(fake, before)
    with pytest.raises(KeyboardInterrupt):
        psu(fake).ramp(1, 6, 0.1, 3, on_step=lambda e: e["set_volts"] == 6 and done.append(1))
    assert not fake.out[1]


# ---- A9: Ctrl-C ------------------------------------------------------------

def interrupt_once(fake, when):
    hit = []

    def before(line):
        if not hit and when(line):
            hit.append(1)
            raise KeyboardInterrupt

    hook(fake, before)
    return hit


@pytest.mark.parametrize("when", ["SYST:STAT?", "*OPC?", "TIME:SET? CH1,1"])
def test_ctrl_c_while_timer_start_is_confirmed(clock, when):
    fake = FakeSupply()
    fake.steps[1][0] = [4.0, 0.1, 100]
    hit = interrupt_once(fake, lambda line: line == when and fake.timer[1])
    with pytest.raises(KeyboardInterrupt):
        psu(fake).timer(1, True)
    assert hit and not fake.timer[1] and not fake.out[1]
    assert "TIME CH1,OFF" in fake.sent and "OUTP CH1,OFF" in fake.sent


def test_ctrl_c_while_a_failed_timer_start_is_stopped(clock):
    fake = FakeSupply()
    fake.steps[1][0] = [3.0, 0.1, 100]
    hook(fake, after=lambda line: line == "TIME CH1,ON" and fake.steps[1].__setitem__(1, [20.0, 0.1, 3]))
    interrupt_once(fake, lambda line: line == "TIME CH1,OFF")
    with pytest.raises(KeyboardInterrupt):
        psu(fake, ch1_volts=5).timer(1, True)
    assert not fake.timer[1] and not fake.out[1]


def test_ctrl_c_in_the_ramp_switch_on_read_back(clock):
    fake = FakeSupply()
    reads = []

    def before(line):
        if fake.out[1] and line == "CH1:VOLT?":
            reads.append(1)
            if len(reads) == 3:  # output()'s report, after both of its checks
                raise KeyboardInterrupt

    hook(fake, before)
    with pytest.raises(KeyboardInterrupt):
        psu(fake).ramp(1, 12, 0.1, 2)
    assert len(reads) == 3 and not fake.out[1] and "OUTP CH1,OFF" in fake.sent


# ---- A4: stopping a timer --------------------------------------------------

def running_timer(bad=(), persist=False):
    fake = Faulty(bad, persist)
    fake.steps[1][0] = [5.0, 0.1, 30]
    fake.sp[1] = [5.0, 0.1]
    fake.timer[1] = fake.out[1] = True
    return fake


@pytest.mark.parametrize("persist", [False, True])
def test_timer_off_with_any_reply_lost(clock, persist):
    clean = running_timer()
    psu(clean).timer(1, False)
    for k in range(1, clean.reads + 1):
        fake = running_timer([k], persist)
        try:
            r = psu(fake).timer(1, False)
        except SupplyError:
            pass
        else:
            assert r["timer"] is False and not fake.timer[1] and not fake.out[1], k
        assert "TIME CH1,OFF" in fake.sent, k


def test_timer_off_status_lost_once_says_so(clock):
    fake = running_timer([1])
    r = psu(fake).timer(1, False)
    assert r["status"] is None and r["output"] is False
    assert "could not be read before stopping (no reply)" in r["warning"]
    assert "CH1 has been switched off (confirmed)" in r["warning"]


def test_timer_off_status_lost_and_off_ignored_is_an_error(clock):
    fake = running_timer([1])
    hook(fake, before=lambda line: line in ("TIME CH1,OFF", "OUTP CH1,OFF"))
    with pytest.raises(SupplyError, match="stopping CH1's timer: CH1 STILL READS ON"):
        psu(fake).timer(1, False)
    assert fake.out[1] and fake.timer[1]


def ignore_once(fake, command):
    """The supply acknowledges `command` the first time and does not carry it out."""
    seen = []

    def before(line):
        if line == command and not seen:
            seen.append(line)
            return True

    hook(fake, before=before)


def test_timer_off_ignored_once_is_sent_again(clock):
    fake = running_timer()
    ignore_once(fake, "TIME CH1,OFF")
    r = psu(fake).timer(1, False)
    assert not fake.out[1] and not fake.timer[1]
    assert r["timer"] is False and r["output"] is False
    assert r["note"] == "CH1 has been switched off (confirmed)"
    assert r["status"]["ch1"]["output"] is False


def test_timer_off_with_only_time_off_ignored_still_switches_the_output_off(clock):
    fake = running_timer()
    hook(fake, before=lambda line: line == "TIME CH1,OFF")
    with pytest.raises(SupplyError, match="CH1's timer STILL READS ON"):
        psu(fake).timer(1, False)
    assert "OUTP CH1,OFF" in fake.sent and not fake.out[1]


def test_timer_off_ignored_for_good_is_an_error_after_two_rounds(clock):
    fake = running_timer()
    hook(fake, before=lambda line: line in ("TIME CH1,OFF", "OUTP CH1,OFF"))
    with pytest.raises(SupplyError, match="stopping CH1's timer: CH1 STILL READS ON"):
        psu(fake).timer(1, False)
    assert fake.sent.count("TIME CH1,OFF") == 2 and fake.sent.count("OUTP CH1,OFF") == 2


def test_timer_off_in_series_checks_both_channels(clock):
    fake = running_timer()
    fake.track, fake.out[2] = 1, True

    def stays_on(line):
        if line == "OUTP CH1,OFF":
            fake.out[2] = True

    hook(fake, after=stays_on)
    with pytest.raises(SupplyError, match="CH2 STILL READS ON"):
        psu(fake).timer(1, False)


def test_timer_off_confirmed_with_the_last_status_lost(clock):
    fake = running_timer()
    p = psu(fake)
    real, calls = p.status, []

    def status():
        calls.append(1)
        if len(calls) > 2:  # before the OFF, and the confirming read
            raise NoReply("no reply")
        return real()

    p.status = status
    r = p.timer(1, False)
    assert r["status"] is None and r["output"] is False and "(confirmed)" in r["note"]


def test_ctrl_c_while_a_timer_stop_is_confirmed_sends_off_again(clock):
    fake = running_timer()
    ignore_once(fake, "TIME CH1,OFF")
    ignore_once(fake, "OUTP CH1,OFF")
    p = psu(fake)
    real, calls = p.status, []

    def status():
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real()

    p.status = status
    with pytest.raises(KeyboardInterrupt):
        p.timer(1, False)
    assert not fake.out[1] and not fake.timer[1]


@pytest.mark.parametrize("acked,words", [
    (True, "OFF was acknowledged for CH1, but"),
    (False, "OFF was sent to CH1 but not acknowledged, and")])
def test_timer_off_unconfirmed_says_whether_acknowledged(clock, acked, words):
    fake = running_timer()
    p = psu(fake)
    real = p.status
    calls = []

    def status():
        calls.append(1)
        if len(calls) > 1:
            raise NoReply("no reply")
        return real()

    p.status = status
    if not acked:
        write = p.write

        def unacked(cmd):
            write(cmd)
            raise NoReply("no reply")

        p.write = unacked
    with pytest.raises(SupplyError, match=f"stopping CH1's timer: {words} its state could not be read back"):
        p.timer(1, False)


# ---- B16 -------------------------------------------------------------------

def test_ramp_refuses_for_the_ocp_message_before_asking():
    fake = FakeSupply()
    fake.ocp_message = True
    with pytest.raises(SupplyError, match="Over current protect") as e:
        psu(fake, ch1_volts=5).ramp(1, 12, 0.02, 10)
    assert not isinstance(e.value, LimitError)
    assert not any(c.startswith(("CH1:", "OUTP")) for c in fake.sent)


# ---- C8 --------------------------------------------------------------------

def test_ramp_zero_steps_is_refused(clock):
    with pytest.raises(SupplyError, match="steps must be a whole number from 2 to 200"):
        psu(LoadFake()).ramp(1, 6, 0.1, 3, steps=0)


def test_ramp_in_current_limit_only_at_the_last_step(clock):
    fake = LoadFake(ohms=100)  # 90 mA at 9 V, 100 mA at 10 V
    r = psu(fake).ramp(1, 10, 0.095, 10)
    assert r["completed"] and r["log"][-1]["mode"] == "CC"
    assert "in current limit at the last step" in r["warning"] and "0.095 A" in r["warning"]


def test_ramp_two_warnings_are_joined(clock):
    fake = Faulty(ohms=100)
    psu(fake).ramp(1, 10, 0.095, 10)
    again = Faulty([fake.reads], ohms=100)
    r = psu(again).ramp(1, 10, 0.095, 10)
    assert "last step" in r["warning"] and "; CH1 is ON at 10 V" in r["warning"]


def test_ramp_notes_an_abort_level_it_cannot_reach(clock):
    note = "abort_amps 0.5 A is above the 0.02 A current limit, so it could not have stopped this ramp"
    r = psu(LoadFake()).ramp(1, 6, 0.02, 3, abort_amps=0.5)
    assert r["completed"] and r["note"] == note
    r = psu(LoadFake(ohms=100)).ramp(1, 10, 0.02, 10, abort_amps=0.5)  # stopped by CC
    assert not r["completed"] and r["note"] == note
    p = psu(LoadFake())
    p.set_tracking("parallel")
    assert "note" not in p.ramp(1, 6, 0.02, 3, abort_amps=0.03)  # below the combined 40 mA
    p.output(1, False)
    assert "above the 0.04 A current limit" in p.ramp(1, 6, 0.02, 3, abort_amps=0.05)["note"]


def test_no_note_when_the_abort_level_did_stop_the_ramp(clock):
    fake = LoadFake(ohms=100)
    fake.amps = lambda ch: 0.03 if fake.out[ch] else 0.0  # reads above its 20 mA limit
    r = psu(fake).ramp(1, 6, 0.02, 3, abort_amps=0.025, stop_on_cc=False)
    assert not r["completed"] and "abort level" in r["stopped"] and "note" not in r
