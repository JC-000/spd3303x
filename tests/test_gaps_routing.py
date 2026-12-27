"""B32: CH2 goes to CH2, and the MCP tools' arguments reach the driver. Also
one call of each tool no other test calls (testsdocs T11)."""

import asyncio

import pytest

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X

from test_fix_w3b import Busy
from test_mcp_overrides import Ctx, fake  # noqa: F401 (fixture)
from test_ramp import LoadFake, clock  # noqa: F401 (fixture)
from test_supply import psu


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def load(monkeypatch, clock):  # noqa: F811
    """The server on a supply with 100 ohm on each channel, no cap."""
    loaded = LoadFake(ohms=100)
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(loaded, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    yield loaded
    srv._clear_overrides()


# ---- the driver ----------------------------------------------------------

def test_ramp_on_ch2_reads_and_drives_ch2_only(clock):  # noqa: F811  kills S80, S81, S82
    loaded = LoadFake(ohms=100)
    result = psu(loaded).ramp(2, 10, 0.5, 10, abort_amps=0.035)
    assert not result["completed"] and result["log"][-1]["set_volts"] == 4
    assert not loaded.out[2] and loaded.sp[1] == [0, 0]


def test_ramp_on_ch2_completes_when_ch1_is_off(clock):  # noqa: F811  kills S81
    loaded = LoadFake()
    result = psu(loaded).ramp(2, 10, 0.02, 10)
    assert result["completed"] and loaded.sp[2] == [10, 0.02]


def test_measure_reads_the_channel_asked_for():  # kills S104
    loaded = LoadFake()
    loaded.out[2], loaded.sp[2] = True, [10, 0.1]
    assert psu(loaded).measure(2).amps == 0.005


# ---- safety arguments ----------------------------------------------------

def test_all_off_tool_ignores_a_bad_setting(fake, monkeypatch):  # noqa: F811  kills M12
    fake.out[1] = True
    monkeypatch.setenv("SPD3303X_MAX_VOLT", "x")
    srv.spd_all_off()
    assert not fake.out[1]


def test_all_off_waits_for_a_busy_supply(fake, monkeypatch):  # noqa: F811  kills M11
    monkeypatch.setattr(srv, "_lock", Busy())  # free only to a call that waits over a minute
    fake.out[1] = True
    srv.spd_all_off()
    assert not fake.out[1]


def test_spd_output_passes_both_expected_values(fake):  # noqa: F811  kills M13
    fake.sp[1] = [3, 0.3]
    with pytest.raises(srv.ToolError):
        run(srv.spd_output(1, True, Ctx(), 3, 0.1))
    assert not fake.out[1]


def test_spd_output_switches_the_channel_asked_for(fake):  # noqa: F811  kills M15
    run(srv.spd_output(2, True, Ctx()))
    assert fake.out == {1: False, 2: True, 3: False}


def test_spd_ramp_passes_channel_and_abort_amps(load):  # kills M17, M20
    result = run(srv.spd_ramp(2, 10, 0.5, 10, Ctx(), abort_amps=0.035))
    assert not result["completed"] and result["channel"] == "CH2" and "abort" in result["stopped"]


def test_spd_ramp_passes_steps(load):  # kills M18
    assert len(run(srv.spd_ramp(1, 1, 0.5, 10, Ctx(), steps=4))["log"]) == 4


@pytest.mark.parametrize("arguments", [{}, {"count": 2, "interval_s": 0.01}], ids=["at once", "spaced"])
def test_spd_measure_reads_the_channel_asked_for(fake, arguments):  # noqa: F811  kills M23, M24
    fake.sp[2], fake.out[2] = [3, 0.1], True
    assert srv.spd_measure(2, **arguments)["summary"]["volts"]["mean"] == 3


@pytest.mark.parametrize("count, interval", [(0, 0), (601, 0), (100, 4), (2, -1)])
def test_spd_measure_refuses_before_it_waits(fake, monkeypatch, count, interval):  # noqa: F811  kills M25, M26
    monkeypatch.setattr(srv.time, "sleep", lambda s: pytest.fail("slept"))
    with pytest.raises(srv.ToolError):
        srv.spd_measure(1, count, interval)


def test_spd_save_uses_the_slot_asked_for(fake):  # noqa: F811  kills M27
    srv.spd_save(2)
    assert list(fake.mem) == [2]


def test_spd_timer_starts_the_channel_asked_for(fake):  # noqa: F811  kills M29
    fake.steps[2][0] = [3, 0.1, 3]
    run(srv.spd_timer(2, True, Ctx()))
    assert fake.out[2] and not fake.out[1]


def test_spd_timer_off_stops_the_channel_asked_for(fake):  # noqa: F811  kills M28, M29
    fake.out[2] = fake.timer[2] = True
    run(srv.spd_timer(2, False, Ctx()))
    assert not fake.out[2] and not fake.timer[2]


def test_spd_ocp_sets_the_channel_asked_for(fake):  # noqa: F811  kills X13
    run(srv.spd_ocp(2, 0.2, Ctx()))
    assert fake.ocp == {1: 3.5, 2: 0.2}


def test_spd_timer_set_stores_on_the_channel_asked_for(fake):  # noqa: F811  kills X14
    run(srv.spd_timer_set(2, 1, 3, 0.1, 3, Ctx()))
    assert fake.steps[2][0] == [3, 0.1, 3] and fake.steps[1][0] == [0, 0, 0]


def test_spd_set_without_a_value_does_not_open_the_supply(monkeypatch):  # kills M35
    monkeypatch.setattr(srv, "connect", lambda *a, **k: pytest.fail("opened the supply"))
    with pytest.raises(srv.ToolError, match="give volts and/or amps"):
        run(srv.spd_set(1, Ctx()))


# ---- what the other tools return -----------------------------------------

def test_spd_identify(fake):  # noqa: F811  kills M37
    answer = srv.spd_identify()
    assert answer["model"] == "SPD3303X" and answer["serial"] == "SPDTEST"


def test_spd_firmware_check_compares_the_supplys_firmware(fake, monkeypatch):  # noqa: F811  kills M38
    monkeypatch.setattr(srv, "fetch_page", lambda: "the page")
    monkeypatch.setattr(srv, "compare", lambda model, field, page: {"got": (model, field, page)})
    assert srv.spd_firmware_check() == {"got": ("SPD3303X", "1.01.01.03.12R2 V6.3", "the page")}


def test_spd_timer_get_reads_the_channel_asked_for(fake):  # noqa: F811  kills M30
    fake.steps[2][0] = [3, 0.1, 3]
    assert srv.spd_timer_get(2)["steps"][0]["volts"] == 3


def test_spd_lan_config_passes_each_address_to_its_own_setting(fake, clock):  # noqa: F811  kills M31
    answer = srv.spd_lan_config(False, "10.0.0.5", "255.255.255.0", "10.0.0.1")
    assert (answer["ip"], answer["mask"], answer["gateway"]) == ("10.0.0.5", "255.255.255.0", "10.0.0.1")


def test_spd_lan_status(fake):  # noqa: F811  kills M36
    assert srv.spd_lan_status()["ip"] == "169.254.100.10"


def test_spd_status_shows_cap_overrides_and_limits_apart(fake):  # noqa: F811  kills M32
    run(srv.spd_set(1, Ctx(True), volts=12))
    status = srv.spd_status()
    assert status["cap"]["ch1_volts"] == 5
    assert status["overrides"] == {"ch1_volts": 12}
    assert status["limits"]["ch1_volts"] == 12


def test_spd_errors_returns_the_queue(fake):  # noqa: F811  kills M33
    fake.errors = ["-113,x"]
    assert srv.spd_errors() == {"errors": ["-113,x"]}


# ---- the output state that is reported -----------------------------------

@pytest.mark.parametrize("live", [1, 2])
def test_set_and_ocp_report_the_channels_own_output(fake, live):  # noqa: F811  kills X17
    fake.out[live] = True
    for ch in (1, 2):
        assert run(srv.spd_set(ch, Ctx(), volts=3))["output"] is (ch == live)
        assert run(srv.spd_ocp(ch, 1, Ctx()))["output"] is (ch == live)


def test_status_shows_each_channels_own_output_and_setpoint(fake):  # noqa: F811
    fake.out[2], fake.sp = True, {1: [1.0, 0.1], 2: [4.0, 0.2]}
    channels = srv.spd_status()["channels"]
    assert [channels[c]["output"] for c in ("CH1", "CH2")] == [False, True]
    assert [channels[c]["set_volts"] for c in ("CH1", "CH2")] == [1.0, 4.0]


@pytest.mark.parametrize("live", [1, 2])
def test_timer_get_reports_the_channels_own_state(fake, live):  # noqa: F811
    fake.timer[live] = fake.out[live] = True
    for ch in (1, 2):
        assert srv.spd_timer_get(ch)["timer"] == ("running" if ch == live else "off")
