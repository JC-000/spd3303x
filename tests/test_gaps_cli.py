"""B30: the CLI's power commands, against the simulated supply."""

import pytest

import siglent_spd3303x.cli as cli
from siglent_spd3303x.supply import SPD3303X, Limits

from test_ramp import LoadFake, clock  # noqa: F401 (fixture)


@pytest.fixture
def cl(monkeypatch):
    fake = LoadFake()

    def connect(host=None, serial=None, limits=None, lock_timeout=10.0):
        return SPD3303X(fake, limits or Limits.from_env(), settle_s=0, confirm_s=0.2)

    monkeypatch.setattr(cli, "connect", connect)
    return fake


@pytest.fixture
def no_supply(monkeypatch):
    monkeypatch.setattr(cli, "connect", lambda *a, **k: pytest.fail("opened the supply"))


def test_claude_code_may_not_store_a_timer_step(monkeypatch, no_supply):  # kills C01
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["timer", "1", "set", "1", "5", "1", "3"]) == 1


def test_raw_refuses_a_second_line_after_a_carriage_return(no_supply):  # kills C02
    assert cli.main(["raw", "*IDN?\rOUTP CH1,ON"]) == 1


def test_on_refuses_setpoints_that_are_not_the_given_ones(cl):  # kills C04
    cl.sp[1] = [9, 0.1]
    assert cli.main(["on", "1", "-v", "5"]) == 1
    assert not cl.out[1] and "OUTP CH1,ON" not in cl.sent


def test_off_switches_off(cl):  # kills C05
    cl.out[1] = True
    assert cli.main(["off", "1"]) == 0
    assert not cl.out[1] and "OUTP CH1,ON" not in cl.sent


def test_ramp_passes_the_abort_level_and_a_stopped_ramp_exits_1(cl, clock):  # noqa: F811  kills C08, C11
    cl.ohms = {1: 100, 2: 100}
    code = cli.main(["ramp", "1", "-v", "10", "-a", ".5", "-s", "10", "--abort-amps", ".035"])
    assert code == 1
    assert cl.sp[1][0] == 4.0 and not cl.out[1]


def test_timer_on_starts_the_program(cl):
    cl.steps[1][0] = [3, 0.1, 3]
    assert cli.main(["timer", "1", "on"]) == 0
    assert cl.out[1] and cl.timer[1]


def test_timer_off_stops_the_program(cl):  # kills C09
    cl.steps[1][0] = [3, 0.1, 3]
    cl.out[1] = cl.timer[1] = True
    assert cli.main(["timer", "1", "off"]) == 0
    assert not cl.out[1] and not cl.timer[1]
    assert "TIME CH1,ON" not in cl.sent


def test_set_passes_volts_and_amps_the_right_way_round(cl):  # kills C10
    assert cli.main(["set", "1", "-v", "3", "-a", ".2"]) == 0
    assert cl.sp[1] == [3, 0.2]


def test_lan_dhcp_on_switches_dhcp_on(cl, clock):  # noqa: F811  kills C12
    assert cli.main(["lan", "--dhcp", "on"]) == 0
    assert cl.lan["DHCP"] is True


def test_ocp_with_a_value_sets_it(cl):  # kills C13
    assert cli.main(["ocp", "1", ".25"]) == 0
    assert cl.ocp[1] == 0.25


def test_set_obeys_the_limits_in_the_environment(cl, monkeypatch):  # kills C14, C16
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "12")
    assert cli.main(["set", "1", "-v", "15"]) == 1
    assert cl.sp[1][0] == 0


@pytest.mark.parametrize("wave, shown", [("on", True), ("off", False)])
def test_display_wave_shows_or_hides_the_graph(cl, wave, shown):  # kills C17
    cl.wave[1] = not shown
    assert cli.main(["display", "1", "--wave", wave]) == 0
    assert cl.wave[1] is shown


def test_alloff_switches_every_output_off_and_stops_the_timers(cl):
    cl.out, cl.timer = {1: True, 2: True, 3: True}, {1: False, 2: True}
    assert cli.main(["alloff"]) == 0
    assert not any(cl.out.values()) and not any(cl.timer.values())


def test_measure_reads_the_channel_asked_for(cl, capsys):
    cl.out[2], cl.sp[2] = True, [10, 0.1]
    assert cli.main(["measure", "2"]) == 0
    assert "10.0" in capsys.readouterr().out
