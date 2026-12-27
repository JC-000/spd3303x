"""B35: read-backs, and behaviour the simulated supply did not model before: a
status register that lags, a trip after the switch-on was confirmed, a timer
program that advances, a series trip by CH2."""

import asyncio
import re

import pytest

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.transport as T
from siglent_spd3303x.supply import SPD3303X, LimitError, SupplyError

from test_mcp_overrides import Ctx, fake  # noqa: F401 (fixture)
from test_ramp import LoadFake, clock  # noqa: F401 (fixture)
from test_supply import FakeSupply, psu


def after(supply, prefix, then):
    """Run `then` after each command that starts with `prefix`."""
    write = supply.write

    def changed(line):
        write(line)
        if line.startswith(prefix):
            then()

    supply.write = changed


# ---- read-backs ----------------------------------------------------------

def test_an_opc_reply_other_than_1_is_an_error():  # kills S24
    supply = FakeSupply()
    after(supply, "*OPC?", lambda: setattr(supply, "_reply", "0"))
    with pytest.raises(SupplyError):
        psu(supply).write("CH1:VOLT 1.000")


@pytest.mark.parametrize("track, limit, call", [
    (1, {"ch2_amps": 0.1}, ("set_current", 1)),  # kills S26
    (2, {"ch2_volts": 5}, ("set_voltage", 20)),  # kills S27
], ids=["series amps", "parallel volts"])
def test_a_coupled_setpoint_obeys_ch2s_limit(track, limit, call):
    supply = FakeSupply()
    supply.track = track
    with pytest.raises(LimitError):
        getattr(psu(supply, **limit), call[0])(1, call[1])


def test_a_raised_current_is_applied_after_the_voltage():  # kills S31
    supply = FakeSupply()
    supply.sp[1] = [12, 0.1]
    psu(supply).set_channel(1, volts=3, amps=1)
    assert [c for c in supply.sent if re.match(r"CH1:\w+ ", c)] == ["CH1:VOLT 3.000", "CH1:CURR 1.000"]


def test_a_setpoint_that_reads_back_10_mv_off_is_an_error():  # kills S32
    supply = FakeSupply()

    def off_by_10_mv():
        supply.sp[1][0] += 0.01

    after(supply, "CH1:VOLT ", off_by_10_mv)
    with pytest.raises(SupplyError, match="reads back"):
        psu(supply).set_voltage(1, 3)


def test_an_expected_value_20_mv_off_is_refused():  # kills S46
    supply = FakeSupply()
    supply.sp[1] = [5.02, 0.1]
    with pytest.raises(SupplyError):
        psu(supply).output(1, True, 5.0, 0.1)
    assert not supply.out[1]


def test_nan_is_not_an_expected_value():  # kills S47
    supply = FakeSupply()
    with pytest.raises(SupplyError):
        psu(supply).output(1, True, float("nan"), None)
    assert not supply.out[1]


def test_a_ramp_stops_at_the_second_step_in_current_limit(clock):  # noqa: F811  kills S76, X07
    result = psu(LoadFake(ohms=100)).ramp(1, 10, 0.03, 10)
    assert not result["completed"]
    assert [entry["mode"] for entry in result["log"]].count("CC") == 2


def test_an_ignored_ocp_setting_is_an_error():  # kills S88
    supply = FakeSupply()
    write = supply.write
    supply.write = lambda line: supply.sent.append(line) if line.startswith("CH1:OCP ") else write(line)
    with pytest.raises(SupplyError):
        psu(supply).set_ocp(1, 0.2)


def test_approvals_end_once_an_output_seen_on_reads_off(fake):  # noqa: F811  kills M06
    asyncio.run(srv.spd_set(1, Ctx(True), volts=12))
    fake.out[1] = True  # switched on at the front panel
    srv.spd_status()
    assert srv._overrides
    fake.out[1] = False
    srv.spd_status()
    assert not srv._overrides


def test_the_drivers_default_timings():  # kills X04, X05, X06, X09
    driver = SPD3303X(None)
    assert (driver.confirm_s, driver.settle_s, driver.slow_write_s) == (1.5, 0.1, 1.0)
    assert T.REPLY_TIMEOUT_S == 5


# ---- a status register that lags: the polling loops must poll again ------

@pytest.fixture
def lagging(clock):  # noqa: F811
    supply = FakeSupply()
    supply.status_delay_s = 0.1
    return supply


def test_the_fakes_status_follows_an_output_change_late(lagging, clock):  # noqa: F811
    driver = psu(lagging)
    driver.write("OUTP CH1,ON")
    assert not driver.status().ch1.output
    clock.sleep(0.1)
    assert driver.status().ch1.output


def test_switching_waits_for_the_status_to_follow(lagging):  # kills X01
    driver = psu(lagging)
    assert driver.output(1, True)["confirmed"]
    assert driver.output(1, False)["confirmed"]
    assert not lagging.out[1]


def test_timer_start_and_stop_wait_for_the_status_to_follow(lagging):  # kills X02
    lagging.steps[1][0] = [3, 0.1, 30]
    driver = psu(lagging)
    assert driver.timer(1, True)["output"]
    assert driver.timer(1, False)["timer"] is False
    assert not lagging.out[1] and not lagging.timer[1]


def test_a_tracking_change_waits_for_the_status_to_follow(lagging):  # kills X03
    assert psu(lagging).set_tracking("series").tracking == "series"


# ---- a trip after the switch-on was confirmed ----------------------------

def test_a_late_trip_shows_at_the_next_status(clock):  # noqa: F811
    supply = LoadFake(ohms=100)
    supply.trip_delay_s = 0.3
    supply.sp[1], supply.ocp[1] = [10, 0.5], 0.05
    driver = psu(supply)
    assert driver.output(1, True)["output"] is True  # true when it was read
    clock.sleep(0.5)
    snapshot = driver.snapshot()
    assert snapshot["channels"]["CH1"]["output"] is False
    assert "CH1 is off with its CC flag set" in snapshot["ocp_message"]


def test_a_late_trip_at_switch_on_shows_at_the_next_status_of_the_plain_fake(clock):  # noqa: F811
    supply = FakeSupply()
    supply.trip_on_switch_on, supply.trip_delay_s = True, 0.3
    driver = psu(supply)
    assert driver.output(1, True)["output"] is True
    clock.sleep(0.5)
    assert driver.snapshot()["channels"]["CH1"]["output"] is False


def test_a_late_trip_ends_the_approvals_at_the_next_call(monkeypatch, clock):  # noqa: F811
    supply = LoadFake(ohms=100)
    supply.trip_delay_s = 0.3
    supply.sp[1], supply.ocp[1] = [10, 0.5], 0.05
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "5")
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(supply, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    try:
        assert asyncio.run(srv.spd_output(1, True, Ctx(True)))["output"] is True
        assert srv._overrides
        clock.sleep(0.5)
        srv.spd_status()
        assert not srv._overrides
    finally:
        srv._clear_overrides()


# ---- a timer program that advances ---------------------------------------

@pytest.fixture
def program(clock):  # noqa: F811
    supply = FakeSupply()
    supply.timer_advances = True
    supply.steps[1][0] = [3.0, 0.1, 5]
    supply.steps[1][1] = [9.0, 0.1, 5]
    return supply


def test_a_program_moves_through_its_steps_and_ends(program, clock):  # noqa: F811
    driver = psu(program)
    driver.timer(1, True)
    assert driver.setpoints(1) == (3.0, 0.1)
    clock.sleep(6)
    assert driver.setpoints(1) == (9.0, 0.1)
    clock.sleep(5)
    status = driver.status()
    assert not status.ch1.output and not status.ch1.timer


def test_switching_a_paused_program_on_gives_the_next_steps_voltage(program):
    driver = psu(program)
    driver.timer(1, True)
    driver.output(1, False)
    result = driver.output(1, True)
    assert result["set_volts"] == 9.0 and "resumed" in result["note"]


def test_a_paused_program_whose_next_step_is_over_the_limit_is_not_resumed(program):
    program.steps[1][1] = [3.0, 0.1, 5]
    driver = psu(program, ch1_volts=5)
    driver.timer(1, True)
    driver.output(1, False)
    program.steps[1][1] = [9.0, 0.1, 5]  # changed at the front panel while paused
    with pytest.raises(LimitError):
        driver.output(1, True)
    assert not program.out[1]


def test_expected_values_refuse_to_resume_onto_another_step(program):
    driver = psu(program)
    driver.timer(1, True)
    driver.output(1, False)
    with pytest.raises(SupplyError, match="paused timer program"):
        driver.output(1, True, 3.0, 0.1)
    assert not program.out[1]


# ---- a series trip by CH2 ------------------------------------------------

@pytest.fixture(params=[True, False], ids=["CC flag", "status 0xc"])
def series(request, clock):  # noqa: F811
    supply = LoadFake(ohms=100)
    supply.series_trip_cc = request.param
    supply.track, supply.ocp[2] = 1, 0.05
    return supply


def test_a_series_trip_by_ch2_at_switch_on_leaves_both_off(series):
    series.sp = {1: [10, 0.5], 2: [10, 0.5]}
    named = "CH2's over-current protection cut the series output off" if series.series_trip_cc else "failed"
    with pytest.raises(SupplyError, match=named):
        psu(series).output(1, True)
    assert not series.out[1] and not series.out[2]


def test_a_series_trip_by_ch2_stops_a_ramp(series):
    result = psu(series).ramp(1, 10, 0.5, 10)
    assert not result["completed"] and "the output went off" in result["stopped"]
    assert result["log"][-1]["set_volts"] == 5
    assert not series.out[1] and not series.out[2]


def test_ch2s_ocp_is_ignored_in_parallel_mode(clock):  # noqa: F811
    supply = LoadFake(ohms=100)
    supply.track, supply.ocp[2] = 2, 0.05
    supply.sp = {1: [10, 0.5], 2: [10, 0.5]}
    assert psu(supply).output(1, True)["output"] is True
    assert supply.out[1] and supply.out[2]


def test_the_waveform_display_is_polled_until_it_shows(clock):  # noqa: F811
    supply = FakeSupply()
    supply.status_delay_s = 0.1
    assert SPD3303X(supply, settle_s=0, confirm_s=1.5).waveform_display(1, True).channel(1).waveform_display


def test_a_parallel_trip_leaves_both_cc_flags_set_after_off(clock):  # noqa: F811
    supply = LoadFake(ohms=100)
    supply.track, supply.ocp[1] = 2, 0.05
    supply.sp = {1: [10, 0.5], 2: [10, 0.5]}
    supply.write("OUTP CH1,ON")
    supply.write("SYST:STAT?")
    assert supply.read() == "0xb"
    supply.write("OUTP CH1,OFF")
    supply.write("SYST:STAT?")
    assert supply.read() == "0xb"
