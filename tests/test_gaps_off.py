"""B31: switching off and confirming it; all-off with timers and CH3."""

import pytest

from siglent_spd3303x.supply import SupplyError
from siglent_spd3303x.transport import NoReply, TransportError

from test_supply import FakeSupply, psu


def ignoring(fake, command):
    """The supply takes `command` and does nothing."""
    write = fake.write
    fake.write = lambda line: fake.sent.append(line) if line == command else write(line)


@pytest.mark.parametrize("on", [True, False], ids=["on", "off"])
def test_coupled_switch_needs_ch2_to_follow(on):  # kills S37, S43
    fake = FakeSupply()
    fake.track = 1
    if not on:
        fake.out = {1: True, 2: True, 3: False}
    write = fake.write

    def stuck(line):
        write(line)
        if line.startswith("OUTP CH1,"):
            fake.out[2] = not on

    fake.write = stuck
    with pytest.raises(SupplyError):
        psu(fake).output(1, on)


def test_ch3_off_switches_ch3_off():  # kills S38
    fake = FakeSupply()
    fake.out[3] = True
    psu(fake).output(3, False)
    assert not fake.out[3]


def test_an_ignored_off_is_an_error_not_a_success():  # kills S44
    fake = FakeSupply()
    fake.out[1] = True
    fake.ignore_output = True
    with pytest.raises(SupplyError, match="unknown"):
        psu(fake).output(1, False)


def test_a_refused_switch_on_sends_off_again_when_the_first_off_is_lost():  # kills S45
    fake = FakeSupply()
    write = fake.write
    lost = []

    def lossy(line):
        if line == "OUTP CH1,OFF" and not lost:
            lost.append(line)
            raise TransportError("reset")
        write(line)
        if line == "OUTP CH1,ON":
            fake.sp[1][0] = 9  # the knob, above the limit

    fake.write = lossy
    with pytest.raises(SupplyError):
        psu(fake, ch1_volts=5).output(1, True)
    assert lost and not fake.out[1]


def test_all_off_in_series_mode_switches_ch3_off_too():  # kills S55
    fake = FakeSupply()
    fake.track = 1
    fake.out = {1: True, 2: True, 3: True}
    psu(fake).all_off()
    assert not any(fake.out.values())


def test_all_off_without_a_status_still_sends_every_off_and_stops_the_timers():  # kills S56, S58
    fake = FakeSupply()
    fake.out = {1: True, 2: True, 3: True}
    fake.timer[2] = True
    write = fake.write

    def silent(line):
        write(line)
        if line == "SYST:STAT?":
            fake._reply = None

    fake.write = silent
    with pytest.raises(SupplyError):
        psu(fake).all_off()
    # CH2's timer stop also switches CH2 off, so look for the OFF commands themselves
    assert {f"OUTP CH{ch},OFF" for ch in (1, 2, 3)} <= set(fake.sent)
    assert not any(fake.out.values()) and not fake.timer[2]


def test_all_off_reports_a_timer_that_did_not_stop():  # kills S59
    fake = FakeSupply()
    fake.timer[1] = True
    ignoring(fake, "TIME CH1,OFF")
    with pytest.raises(SupplyError):
        psu(fake).all_off()


def test_all_off_reports_ch2_that_stays_on():  # kills S60
    fake = FakeSupply()
    fake.out[2] = True
    ignoring(fake, "OUTP CH2,OFF")
    with pytest.raises(SupplyError):
        psu(fake).all_off()


def test_all_off_does_not_believe_an_unknown_mode_after_stopping_the_timers():
    fake = FakeSupply()
    fake.timer[1] = True
    stat = fake.stat
    fake.stat = lambda: 0 if any(c.startswith("TIME CH") for c in fake.sent) else stat()
    with pytest.raises(SupplyError):
        psu(fake).all_off()


def test_all_off_resends_ch3s_off_although_ch1s_keeps_failing():
    fake = FakeSupply()
    fake.out[3] = True
    write, tries = fake.write, []

    def lossy(line):
        if line == "OUTP CH1,OFF":
            raise NoReply("lost")
        if line == "OUTP CH3,OFF" and len(tries) < 2:
            tries.append(line)
            raise NoReply("lost")
        write(line)

    fake.write = lossy
    with pytest.raises(SupplyError):
        psu(fake).all_off()
    assert not fake.out[3]
