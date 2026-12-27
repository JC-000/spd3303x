"""Regression tests for the second adversarial review: approvals tied to the
tracking mode, combined limits in coupled modes, CH2's OCP requirement in
parallel mode, ramp time bounds, Ctrl-C at switch-on, the CLI under Claude
Code. No hardware."""

import asyncio
import time

import pytest

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.supply as supply_mod
from siglent_spd3303x import cli
from siglent_spd3303x.supply import SPD3303X, Limits, LimitError, SupplyError
from test_mcp_overrides import Ctx
from test_ramp import clock  # noqa: F401 (fixture)
from test_supply import FakeSupply


def psu(fake, **lim):
    return SPD3303X(fake, Limits(**lim), settle_s=0, confirm_s=0.2, slow_write_s=0.05)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeSupply()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "5")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "0.5")
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    yield fake
    srv._clear_overrides()


def run(c):
    return asyncio.run(c)


# ---- approvals belong to the tracking mode they were given in ------------

def test_approval_given_while_mode_changes_during_prompt_is_not_reused(fake):
    fake.track = 1  # series

    class RacingCtx(Ctx):
        async def elicit(self, message, schema):
            srv.spd_tracking("independent")  # in parallel, while the prompt is open
            return await super().elicit(message, schema)

    ctx = RacingCtx(True, True)
    run(srv.spd_set(1, ctx, volts=12))  # the retry runs in independent mode: asked again
    assert len(ctx.asked) == 2 and "series" in ctx.asked[0] and "series" not in ctx.asked[1]
    ctx2 = Ctx(False)
    with pytest.raises(Exception):
        run(srv.spd_set(1, ctx2, volts=24))
    assert ctx2.asked and fake.sp[1][0] == 12.0


def test_mode_changed_outside_the_server_ends_approvals(fake):
    fake.track = 1
    run(srv.spd_set(1, Ctx(True), volts=12))
    assert srv._overrides
    fake.track = 0  # the CLI or the front panel
    ctx = Ctx(False)
    with pytest.raises(Exception):
        run(srv.spd_set(1, ctx, volts=24))
    assert ctx.asked and fake.sp[1][0] == 12.0
    assert not srv._overrides


def test_series_prompt_says_what_the_output_gets(fake):
    fake.track = 1
    ctx = Ctx(True)
    run(srv.spd_set(1, ctx, volts=12))
    assert "24 V" in ctx.asked[0]


# ---- combined limits in coupled modes ------------------------------------

def test_series_approval_does_not_open_up_64_volts(fake, monkeypatch):
    monkeypatch.delenv("SPD3303X_MAX_VOLTS")
    monkeypatch.setenv("SPD3303X_CH1_MAX_VOLTS", "5")
    fake.track = 1
    run(srv.spd_set(1, Ctx(True), volts=16))  # 32 V across the output, approved
    ctx = Ctx(False)
    with pytest.raises(Exception, match="30 V per channel the supply allows in series mode"):
        run(srv.spd_set(1, ctx, volts=32))  # 64 V: beyond the supply, nothing to approve
    assert not ctx.asked and fake.sp[1][0] == 16.0


def test_parallel_approval_covers_the_combined_current(fake):
    fake.track = 2
    run(srv.spd_set(1, Ctx(True), amps=1))  # 2 A combined, approved
    assert srv._effective_limits().parallel_amps() == pytest.approx(2.0)
    run(srv.spd_output(1, True, Ctx(), expect_volts=0, expect_amps=1))
    assert fake.out[1]


def test_ch2_amps_cap_bounds_the_parallel_current(fake):
    fake.track = 2
    p = psu(fake, ch2_amps=0.1)
    with pytest.raises(LimitError) as e:
        p.set_channel(1, 5, 0.1)  # 0.2 A combined, CH2's terminals carry it
    assert e.value.raises.get("parallel_total") == pytest.approx(0.2)
    p.set_channel(1, 5, 0.05)


def test_limits_raised_keeps_combined_bounds():
    lim = Limits(ch1_volts=5).raised({"ch1_volts": 16, "ch2_volts": 16, "series_total": 32})
    assert lim.series_volts() == 32
    assert Limits().series_volts() == 60 and Limits(ch2_volts=10).series_volts() == 10
    assert Limits(ch2_amps=1).parallel_amps() == 1


# ---- over-current protection in parallel mode ----------------------------

def test_ch2_ocp_requirement_applies_to_ch1_in_parallel(fake):
    fake.track = 2
    p = psu(fake, ch2_ocp=0.1)
    p.set_channel(1, 5, 0.05)
    with pytest.raises(LimitError) as e:
        p.output(1, True)
    assert "ch2_ocp" in e.value.raises and not fake.out[1]
    p.set_ocp(1, 0.1)
    p.output(1, True)
    assert fake.out[1]
    with pytest.raises(LimitError):
        p.set_ocp(1, 0.5)  # raising CH1's while powered, past CH2's requirement


def test_recall_warns_about_ch2_requirement_in_parallel(fake):
    p = psu(fake, ch2_ocp=0.1)
    fake.track = 2
    p.save(1)
    r = p.recall(1)
    assert "over-current protection" in r.get("warning", "")


# ---- ramp ------------------------------------------------------------------

def test_ramp_stops_when_running_late(fake, monkeypatch, clock):  # noqa: F811
    monkeypatch.setattr(supply_mod, "RAMP_GRACE_S", 0.5)
    p = psu(fake)
    real = fake.write

    def slow(line):
        real(line)
        if line.startswith("CH1:VOLT ") and not line.startswith("CH1:VOLT 0.000"):
            clock.sleep(2.0)

    fake.write = slow
    r = p.ramp(1, 3, 0.1, seconds=3, steps=3)
    assert r["completed"] is False and "too slowly" in r["stopped"]
    assert not fake.out[1]


def test_ramp_refuses_while_ocp_message_shows(fake):
    p = psu(fake)
    real = fake.write

    def slow(line):
        real(line)
        if line.startswith("INST "):
            time.sleep(0.1)  # slow_write_s is 0.05 here

    fake.write = slow
    with pytest.raises(SupplyError, match="Over current protect"):
        p.ramp(1, 4, 0.1, seconds=2)
    assert not fake.out[1]


# ---- output() ---------------------------------------------------------------

def test_ctrl_c_during_switch_on_switches_off(fake):
    p = psu(fake)
    p.set_channel(1, 1, 0.1)
    real = fake.write

    def interrupt(line):
        real(line)
        if line == "SYST:STAT?" and fake.out[1]:
            raise KeyboardInterrupt

    fake.write = interrupt
    with pytest.raises(KeyboardInterrupt):
        p.output(1, True)
    fake.write = real
    assert not fake.out[1]


def test_failed_report_after_switch_on_says_it_is_on(fake):
    p = psu(fake)
    p.set_channel(1, 1, 0.1)
    real = fake.write
    calls = {"n": 0}

    def flaky(line):
        if line == "CH1:OCP?":
            calls["n"] += 1
            if calls["n"] == 1:
                raise supply_mod.SupplyError("no reply")
        real(line)

    fake.write = flaky
    r = p.output(1, True)
    assert fake.out[1] and r["output"] is True and "confirmed" in r["warning"]


def test_unknown_tracking_mode_refuses_switch_on(fake):
    p = psu(fake)
    fake.stat = lambda: 0  # tracking bits 00: not a mode the supply reports
    with pytest.raises(SupplyError, match="tracking mode"):
        p.output(1, True)
    assert not fake.out[1]


# ---- CLI inside Claude Code ---------------------------------------------------

@pytest.mark.parametrize("argv", [["set", "1", "-v", "5"], ["on", "1"], ["ramp", "1", "-v", "5", "-a", "0.1"],
                                  ["track", "series"], ["recall", "1"], ["timer", "1", "on"],
                                  ["ocp", "1", "1"], ["raw", "OUTP CH1,ON"]])
def test_cli_refuses_power_commands_under_claude_code(monkeypatch, capsys, argv):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(cli, "connect", lambda *a, **k: pytest.fail("must not open the supply"))
    assert cli.main(argv) == 1
    assert "MCP" in capsys.readouterr().err


def test_cli_reads_and_switches_off_under_claude_code(monkeypatch):
    monkeypatch.setenv("CLAUDECODE", "1")
    fake = FakeSupply()
    monkeypatch.setattr(cli, "connect", lambda *a, **k: SPD3303X(fake, Limits(), settle_s=0, confirm_s=0.2))
    assert cli.main(["measure", "1"]) == 0
    assert cli.main(["alloff"]) == 0
    assert cli.main(["raw", "SYST:STAT?"]) == 0


# ---- second review pass ---------------------------------------------------------

def test_ch3_approval_asks_once(fake, monkeypatch):
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", "0")
    ctx = Ctx(True)
    run(srv.spd_output(3, True, ctx))
    assert len(ctx.asked) == 1


@pytest.mark.parametrize("line", ["MEAS:VOLT? CH1\nOUTP CH1,ON", "*IDN? ;OUTP CH1,ON"])
def test_cli_raw_query_cannot_carry_a_command(monkeypatch, line):
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(cli, "connect", lambda *a, **k: pytest.fail("must not open the supply"))
    assert cli.main(["raw", line]) == 1


def test_limits_raised_totals_do_not_depend_on_key_order():
    a = Limits().raised({"ch1_volts": 32, "ch2_volts": 32, "series_total": 40})
    b = Limits().raised({"series_total": 40, "ch1_volts": 32, "ch2_volts": 32})
    assert a.series_volts() == b.series_volts() == 60
