"""Over-cap approval through MCP elicitation, against the simulated supply."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X

from test_supply import FakeSupply


class Accepted:
    action = "accept"

    def __init__(self, allow):
        self.data = srv.Approval(allow=allow)


class Ctx:
    """Stands in for the MCP Context: answers each elicitation from a script."""

    protocol_version = "2025-11-25"  # asks with elicit(); see test_mcp_protocol.py

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked: list[str] = []

    async def elicit(self, message, schema):
        self.asked.append(message)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if answer in ("decline", "cancel"):
            return type("R", (), {"action": answer})()
        return Accepted(answer)


@pytest.fixture
def fake(monkeypatch):
    fake = FakeSupply()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "5")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "0.5")
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    yield fake
    srv._clear_overrides()


def run(coro):
    return asyncio.run(coro)


def test_within_cap_does_not_ask(fake):
    ctx = Ctx()
    run(srv.spd_set(1, ctx, volts=3.3, amps=0.1))
    assert fake.sp[1] == [3.3, 0.1] and not ctx.asked


def test_over_cap_declined_changes_nothing(fake):
    for answer in ("decline", "cancel", False):
        with pytest.raises(ToolError, match="did not approve"):
            run(srv.spd_set(1, Ctx(answer), volts=12))
    assert fake.sp[1] == [0.0, 0.0] and not srv._overrides


def test_client_without_elicitation_is_refused(fake):
    with pytest.raises(ToolError, match="could not ask"):
        run(srv.spd_set(1, Ctx(RuntimeError("Method not found")), volts=12))
    assert fake.sp[1] == [0.0, 0.0]


def test_approval_raises_only_what_was_asked(fake):
    ctx = Ctx(True)
    run(srv.spd_set(1, ctx, volts=12, amps=1.5))
    assert fake.sp[1] == [12.0, 1.5]
    assert len(ctx.asked) == 1 and "12 V" in ctx.asked[0] and "1.5 A" in ctx.asked[0]
    assert srv._overrides == {"ch1_volts": 12.0, "ch1_amps": 1.5}
    with pytest.raises(ToolError):
        run(srv.spd_set(1, Ctx(False), volts=13))  # beyond the approved value asks again
    with pytest.raises(ToolError):
        run(srv.spd_set(2, Ctx(False), volts=12))  # CH2 was not approved


def test_approval_lasts_until_outputs_are_off(fake):
    run(srv.spd_set(1, Ctx(True), volts=12, amps=1.5))
    run(srv.spd_output(1, True, Ctx()))  # already approved: no new question
    assert fake.out[1]
    run(srv.spd_set(1, Ctx(), volts=11))  # adjusting a live load within the approval
    run(srv.spd_output(1, False, Ctx()))
    srv.spd_status()  # sees everything off: approval ends
    assert not srv._overrides
    with pytest.raises(ToolError):
        run(srv.spd_output(1, True, Ctx(False)))  # 11 V is over the 5 V cap again


def test_all_off_clears_approvals(fake):
    run(srv.spd_set(1, Ctx(True), volts=12, amps=1))
    srv.spd_all_off()
    assert not srv._overrides


def test_front_panel_setpoint_over_cap_asks_on_switch_on(fake):
    fake.sp[1] = [9.0, 0.2]  # set at the front panel
    ctx = Ctx(False)
    with pytest.raises(ToolError, match="did not approve"):
        run(srv.spd_output(1, True, ctx))
    assert not fake.out[1] and "switch CH1 on" in ctx.asked[0]


def test_series_approval_covers_both_channels(fake):
    srv.spd_tracking("series")
    run(srv.spd_set(1, Ctx(True), volts=6))
    assert fake.sp[1][0] == fake.sp[2][0] == 6.0
    run(srv.spd_output(1, True, Ctx()))  # 12 V across the pair was part of the approval
    assert fake.out[1] and fake.out[2]


def test_hardware_maximum_is_never_offered(fake):
    ctx = Ctx(True)
    with pytest.raises(ToolError, match="maximum"):
        run(srv.spd_set(1, ctx, volts=40))
    assert not ctx.asked


# ---- timer programs go through the same approval ----------------------------

def test_timer_step_over_cap_declined_stores_nothing(fake):
    ctx = Ctx("decline")
    with pytest.raises(ToolError, match="did not approve"):
        run(srv.spd_timer_set(1, 1, 12.0, 1.0, 5, ctx))
    assert fake.steps[1][0] == [0.0, 0.0, 0] and len(ctx.asked) == 1


def test_timer_start_with_front_panel_step_over_cap_asks(fake):
    fake.steps[1][0] = [3.0, 0.1, 3]
    fake.steps[1][1] = [12.0, 0.1, 3]  # stored from the front panel, above the 5 V cap
    ctx = Ctx("decline")
    with pytest.raises(ToolError, match="did not approve"):
        run(srv.spd_timer(1, True, ctx))
    assert "step 2" in ctx.asked[0] and not fake.timer[1] and not fake.out[1]
    ctx = Ctx(True)
    run(srv.spd_timer(1, True, ctx))
    assert fake.timer[1] and fake.out[1]
    srv.spd_all_off()
    assert not fake.timer[1] and srv._overrides == {}


def test_ocp_and_display_tools(fake):
    assert run(srv.spd_ocp(1, 0.2, Ctx()))["ocp_amps"] == 0.2
    out = srv.spd_display(2, waveform=True, select=True)
    assert out == {"selected": "CH2", "waveform_display": {"CH1": False, "CH2": True}}
    with pytest.raises(ToolError, match="between"):
        run(srv.spd_ocp(1, -1, Ctx()))


def test_spd_output_passes_expected_values(fake):
    run(srv.spd_set(1, Ctx(), volts=3.3, amps=0.1))
    fake.sp[1][0] = 2.0
    with pytest.raises(ToolError, match="not the expected 3.300 V"):
        run(srv.spd_output(1, True, Ctx(), expect_volts=3.3, expect_amps=0.1))
    assert not fake.out[1]


def test_approval_ends_when_switch_on_trips_within_the_call(fake):
    run(srv.spd_set(1, Ctx(True), volts=12.0))
    assert srv._overrides == {"ch1_volts": 12.0}
    fake.trip_on_switch_on = True
    with pytest.raises(ToolError, match="over-current protection"):
        run(srv.spd_output(1, True, Ctx()))
    assert srv._overrides == {}  # powered and off again: the approval is used up


def test_stored_timer_step_approval_is_one_time(fake):
    ctx = Ctx(True)
    run(srv.spd_timer_set(1, 1, 12.0, 0.1, 3, ctx))
    assert fake.steps[1][0] == [12.0, 0.1, 3] and "starting the program will ask again" in ctx.asked[0]
    assert srv._overrides == {}
    with pytest.raises(ToolError, match="did not approve"):
        run(srv.spd_set(1, Ctx("decline"), volts=12.0))
    start = Ctx("decline")
    with pytest.raises(ToolError, match="did not approve"):
        run(srv.spd_timer(1, True, start))
    assert start.asked and not fake.timer[1]


def test_tracking_change_ends_approvals(fake):
    fake.track = 1
    run(srv.spd_set(1, Ctx(True), volts=6.0))  # series: CH1's limit covers the 12 V total
    assert srv._overrides
    srv.spd_tracking("independent")
    assert srv._overrides == {}
