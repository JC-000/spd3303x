"""B33: limit arithmetic, timer programs, tracking and recall guards."""

import asyncio

import pytest

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import LimitError, Limits, SupplyError

from test_mcp_overrides import Ctx, fake  # noqa: F401 (fixture)
from test_ramp import LoadFake, clock  # noqa: F401 (fixture)
from test_supply import FakeSupply, psu


def run(coro):
    return asyncio.run(coro)


def ignoring(supply, prefix):
    """The supply takes commands starting with `prefix` and does nothing."""
    write = supply.write
    supply.write = lambda line: supply.sent.append(line) if line.startswith(prefix) else write(line)


# ---- limit arithmetic ----------------------------------------------------

def test_parallel_requires_the_stricter_ocp_of_the_two():  # kills S12
    supply = FakeSupply()
    supply.track, supply.ocp[1] = 2, 0.3
    with pytest.raises(LimitError):
        psu(supply, ch1_ocp=0.5, ch2_ocp=0.1).output(1, True)


def test_raised_never_lowers_a_limit():  # kills S13
    assert Limits(ch2_volts=20).raised({"ch2_volts": 12}).ch2_volts == 20


def test_one_approval_covers_the_highest_of_setpoint_and_timer_step():  # kills S15
    supply = FakeSupply()
    supply.sp[1], supply.timer[1], supply.steps[1][0] = [12, 0.1], True, [9, 0.1, 1]
    with pytest.raises(LimitError) as refused:
        psu(supply, ch1_volts=5).output(1, True)
    assert refused.value.raises == {"ch1_volts": 12}


def test_series_approval_opens_twice_the_value(fake):  # noqa: F811  kills S16, S17
    fake.track = 1
    run(srv.spd_set(1, Ctx(True), volts=12))
    assert srv._overrides["series_total"] == 24


def test_parallel_approval_opens_twice_the_value(fake):  # noqa: F811  kills S18
    fake.track = 2
    run(srv.spd_set(1, Ctx(True), amps=1))
    assert srv._overrides["parallel_total"] == 2


def test_a_boolean_is_not_a_voltage():  # kills S19
    with pytest.raises(LimitError):
        psu(FakeSupply()).set_voltage(1, True)


def test_no_setpoint_is_written_in_an_unknown_mode():  # kills S22
    supply = FakeSupply()
    supply.stat = lambda: 0
    with pytest.raises(SupplyError):
        psu(supply).set_voltage(1, 1)
    assert not [c for c in supply.sent if c.startswith("CH1:VOLT ")]


def test_parallel_switch_on_checks_the_combined_current():  # kills S36
    supply = FakeSupply()
    supply.track, supply.sp = 2, {1: [3, 0.4], 2: [3, 0.4]}
    with pytest.raises(LimitError):
        psu(supply, ch1_amps=0.5, ch2_amps=0.5).output(1, True)


def test_series_checks_ch2s_ocp_requirement():  # kills S49
    supply = FakeSupply()
    supply.track, supply.ocp = 1, {1: 0.1, 2: 3.5}
    with pytest.raises(LimitError):
        psu(supply, ch1_ocp=0.1, ch2_ocp=0.1).output(1, True)


def test_ocp_just_above_the_required_level_is_refused():  # kills S50
    supply = FakeSupply()
    supply.ocp[1] = 0.12
    with pytest.raises(LimitError):
        psu(supply, ch1_ocp=0.1).output(1, True)


def test_the_other_channels_output_does_not_stop_an_ocp_change():  # kills S90
    supply = FakeSupply()
    supply.out[2] = True
    assert psu(supply, ch1_ocp=0.1).set_ocp(1, 3.5) == 3.5


def test_raised_stops_at_the_hardware_maximum():  # kills S14
    raised = Limits(ch1_volts=5, ch1_amps=0.5).raised({"ch1_volts": 40, "ch1_amps": 4})
    assert (raised.ch1_volts, raised.ch1_amps) == (32, 3.2)


@pytest.mark.parametrize("call, value", [("set_voltage", 32.001), ("set_current", 3.201)])  # kills S21
def test_one_step_above_the_hardware_maximum_is_refused(call, value):
    supply = FakeSupply()
    with pytest.raises(LimitError) as refused:
        getattr(psu(supply), call)(1, value)
    assert refused.value.raises is None


def test_coupled_ocp_is_not_raised_while_either_output_reads_on():  # kills S89
    supply = FakeSupply()
    supply.track, supply.out[1] = 1, True  # CH2's bit reads off all the same
    with pytest.raises(LimitError):
        psu(supply, ch2_ocp=0.1).set_ocp(2, 3.5)
    assert supply.ocp[2] == 3.5 and "CH2:OCP 3.500" not in supply.sent


# ---- approvals -----------------------------------------------------------

def test_a_later_approval_never_lowers_an_earlier_one():  # kills M01
    approved = {"ch2_volts": 14.0}
    srv._merge(approved, {"ch1_volts": 12.0, "ch2_volts": 12.0})
    assert approved == {"ch1_volts": 12.0, "ch2_volts": 14.0}


def test_an_approval_for_another_mode_drops_the_old_ones(fake):  # noqa: F811  kills M02
    run(srv.spd_set(2, Ctx(True), volts=12))
    srv._grant({"ch1_volts": 8.0}, "series", srv._epoch, {})
    assert srv._overrides == {"ch1_volts": 8.0}


def lose_status_after(supply, command):
    """After `command`, one SYST:STAT? is answered and the rest are not."""
    write = supply.write
    reads = []

    def lossy(line):
        write(line)
        if line == "SYST:STAT?" and any(c.startswith(command) for c in supply.sent):
            reads.append(line)
            if len(reads) > 1:
                supply._reply = None

    supply.write = lossy


def test_tracking_ends_approvals_even_if_the_status_is_then_lost(fake):  # noqa: F811  kills M21
    run(srv.spd_set(1, Ctx(True), volts=12))
    lose_status_after(fake, "OUTP:TRACK")
    srv.spd_tracking("series")
    assert not srv._overrides


def test_a_mode_changing_recall_ends_approvals_even_if_the_status_is_then_lost(fake):  # noqa: F811  kills M22
    srv.spd_tracking("series")
    srv.spd_save(1)
    srv.spd_tracking("independent")
    run(srv.spd_set(1, Ctx(True), volts=12))
    lose_status_after(fake, "*RCL")
    assert srv.spd_recall(1)["tracking_changed"]
    assert not srv._overrides


# ---- tracking and memories -----------------------------------------------

def test_tracking_refused_while_ch2_is_on():  # kills S62
    supply = FakeSupply()
    supply.out[2] = True
    with pytest.raises(SupplyError):
        psu(supply).set_tracking("series")


def test_tracking_that_does_not_change_is_an_error(clock):  # noqa: F811  kills S63
    supply = FakeSupply()
    ignoring(supply, "OUTP:TRACK")
    with pytest.raises(SupplyError):
        psu(supply).set_tracking("series")


def test_tracking_refused_while_ch2s_timer_is_paused():  # kills S64
    supply = FakeSupply()
    supply.timer[2] = True
    with pytest.raises(SupplyError):
        psu(supply).set_tracking("series")


@pytest.mark.parametrize("method, slot", [("recall", 6), ("save", 0)])  # kills S65, S66
def test_memory_slots_are_1_to_5(method, slot):
    supply = FakeSupply()
    with pytest.raises(SupplyError):
        getattr(psu(supply), method)(slot)
    assert not [c for c in supply.sent if c.startswith("*")]


def test_a_recall_that_switches_an_output_on_is_undone():  # kills S67, S68
    supply = FakeSupply()
    write = supply.write

    def switching_on(line):
        write(line)
        if line.startswith("*RCL"):
            supply.out[2] = True

    supply.write = switching_on
    with pytest.raises(SupplyError):
        psu(supply).recall(1)
    assert not supply.out[2]


def test_recall_warns_about_ch2s_setpoint():  # kills S69
    supply = FakeSupply()
    supply.sp[2] = [9, 0.1]
    assert "warning" in psu(supply, ch2_volts=5).recall(1)


def test_ramp_refused_while_its_timer_is_paused(clock):  # noqa: F811  kills S71
    supply = LoadFake()
    supply.timer[1], supply.steps[1][0] = True, [3, 0.1, 3]
    with pytest.raises(SupplyError, match="paused timer"):
        psu(supply).ramp(1, 3, 0.02, 3)
    # refused by the ramp itself: the switch-on inside it would refuse too, but after writing setpoints
    assert not [c for c in supply.sent if c.startswith(("CH1:VOLT ", "CH1:CURR ", "OUTP "))]


# ---- timer programs ------------------------------------------------------

def test_timer_start_checks_each_steps_current():  # kills S91
    supply = FakeSupply()
    supply.steps[1][0] = [3, 2, 3]
    with pytest.raises(LimitError):
        psu(supply, ch1_amps=0.5).timer(1, True)
    assert "TIME CH1,ON" not in supply.sent


def test_a_step_changed_while_starting_stops_the_timer():  # kills S92
    supply = FakeSupply()
    supply.steps[1][0] = [3, 0.1, 3]
    write = supply.write

    def knob(line):
        write(line)
        if line == "TIME CH1,ON":
            supply.steps[1][1] = [20, 0.1, 3]

    supply.write = knob
    with pytest.raises(SupplyError):
        psu(supply, ch1_volts=5).timer(1, True)
    assert not supply.out[1]


def test_a_program_that_ends_within_the_call_ends_approvals(fake):  # noqa: F811  kills S93
    fake.steps[1][0] = [12, 0.1, 1]
    write = fake.write

    def over_at_once(line):
        write(line)
        if line == "TIME:SET? CH1,5" and fake.out[1]:  # the re-read after the start
            fake.out[1] = fake.timer[1] = False

    fake.write = over_at_once
    run(srv.spd_timer(1, True, Ctx(True)))
    assert not srv._overrides


def test_a_timer_that_ignores_the_stop_is_an_error():  # kills S95
    supply = FakeSupply()
    supply.timer[1] = supply.out[1] = True
    ignoring(supply, "TIME CH1,OFF")
    with pytest.raises(SupplyError):
        psu(supply).timer(1, False)


def test_a_timer_that_leaves_the_output_off_did_not_start():  # kills S96
    supply = FakeSupply()
    supply.steps[1][0] = [3, 0.1, 3]
    write = supply.write

    def no_output(line):
        write(line)
        if line == "TIME CH1,ON":
            supply.out[1] = False

    supply.write = no_output
    with pytest.raises(SupplyError):
        psu(supply).timer(1, True)


def test_no_step_is_stored_while_the_timer_is_on():  # kills S98
    supply = FakeSupply()
    supply.timer[1] = True
    with pytest.raises(SupplyError):
        psu(supply).set_timer_step(1, 1, 1, 0.1, 1)
    assert not [c for c in supply.sent if c.startswith("TIME:SET ")]


def test_an_ignored_step_is_an_error():  # kills S99
    supply = FakeSupply()
    ignoring(supply, "TIME:SET ")
    with pytest.raises(SupplyError):
        psu(supply).set_timer_step(1, 1, 1, 0.1, 1)


@pytest.mark.parametrize("step", [0, 6])
def test_timer_steps_are_1_to_5(step):  # kills S100
    supply = FakeSupply()
    with pytest.raises(SupplyError, match="timer step must be 1-5"):
        psu(supply).set_timer_step(1, step, 1, 0.1, 1)
    assert not [c for c in supply.sent if c.startswith("TIME:SET ")]


# ---- survivors with no draft ---------------------------------------------

def test_ramp_switch_on_refuses_a_setpoint_changed_under_it(clock):  # noqa: F811  kills S74
    supply = LoadFake()
    write = supply.write

    def knob(line):
        write(line)
        if line == "SYST:STAT?" and "CH1:VOLT 0.000" in supply.sent:  # output()'s first read
            supply.sp[1][0] = 2.0

    supply.write = knob
    with pytest.raises(SupplyError, match="not the expected 0.000 V"):
        psu(supply).ramp(1, 6, 0.1, 3)
    assert "OUTP CH1,ON" not in supply.sent


@pytest.mark.parametrize("late_s, completed", [(8, True), (14, False)])
def test_a_ramp_may_run_10_s_past_its_time(clock, late_s, completed):  # noqa: F811  kills S87
    supply = LoadFake()
    write = supply.write

    def slow(line):
        write(line)
        if line == "CH1:VOLT 1.000":
            clock.sleep(late_s)

    supply.write = slow
    result = psu(supply).ramp(1, 3, 0.1, seconds=3, steps=3)
    assert result["completed"] is completed and supply.out[1] is completed


def test_ch2s_trip_at_switch_on_is_read_from_ch2():  # kills S103
    supply = LoadFake(ohms=100)
    supply.sp[2], supply.ocp[2] = [10, 0.5], 0.05
    with pytest.raises(SupplyError, match="CH2 was switched on, but over-current protection cut it off"):
        psu(supply).output(2, True)


def test_dhcp_that_does_not_change_is_an_error(clock):  # noqa: F811  kills S106
    supply = FakeSupply()
    ignoring(supply, "DHCP ON")
    with pytest.raises(SupplyError, match="not as set: dhcp"):
        psu(supply).set_lan(dhcp=True)


def test_ch1s_own_current_cap_wins_over_the_shared_one(monkeypatch):  # kills S04
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "2")
    monkeypatch.setenv("SPD3303X_CH1_MAX_AMPS", "0.3")
    limits = Limits.from_env()
    assert (limits.ch1_amps, limits.ch2_amps) == (0.3, 2)
