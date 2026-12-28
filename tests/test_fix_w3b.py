"""W3b: what the approval prompt says, how long approvals and prompts last, tool
annotations, tool results and argument schemas. Simulated supply only."""

import asyncio
import copy
import json
import threading
import time
import types

import pytest

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.transport import NoReply
from mcp.types import ElicitResult

from test_mcp_protocol import BOTH, NEW, OLD, User, call, client, fake, state, writes  # noqa: F401
from test_mcp_overrides import Ctx


def run(coro):
    return asyncio.run(coro)


def prompt(version, tool, **arguments):
    """The question a request brings up, declined."""
    user = User("decline")
    is_error, text = call(version, user, tool, **arguments)
    assert is_error and len(user.asked) == 1, text
    return user.asked[0]


def data(version, tool, user=None, **arguments):
    async def go():
        async with client(version, user) as c:
            r = await c.call_tool(tool, arguments)
            assert not r.is_error, r.content[0].text
            return json.loads(r.content[0].text)
    return asyncio.run(go())


def lose(fake, monkeypatch, wanted, after=None):
    """Lose the replies to queries `wanted`; with `after`, only once a line
    starting with it has been sent."""
    write = fake.write

    def lossy(line):
        write(line)
        if line == wanted and (after is None or any(sent.startswith(after) for sent in fake.sent)):
            fake._reply = None

    monkeypatch.setattr(fake, "write", lossy)


# ---- A7 ----------------------------------------------------------------------------

@BOTH
def test_a_ch3_approval_covers_one_switch_on(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", "0")
    user = User(True, True)
    for n in (1, 2):
        is_error, text = call(version, user, "spd_output", channel=3, on=True)
        assert not is_error and fake.out[3], text
        assert len(user.asked) == n and "ch3_enabled" not in srv._overrides
        assert not call(version, User(), "spd_output", channel=3, on=False)[0] and not fake.out[3]
    asked = user.asked[0]
    assert "This allows this one switch-on of CH3: switching it on again will ask again." in asked
    assert "CH3's state cannot be read." in asked
    assert "Allowing it opens" not in asked and "stores" not in asked and "until the outputs" not in asked


@BOTH
def test_a_ch3_approval_leaves_a_ch1_approval_alone(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", "0")
    assert not call(version, User(True), "spd_set", channel=1, volts=8)[0]
    assert not call(version, User(True), "spd_output", channel=3, on=True)[0]
    assert srv._overrides == {"ch1_volts": 8.0} and fake.out[3]
    assert not call(version, User(), "spd_set", channel=1, volts=7)[0]  # still within it


# ---- B7 ----------------------------------------------------------------------------

@BOTH
def test_prompt_says_when_the_output_is_on(fake, version):
    fake.sp[1] = [3.3, 0.5]
    off = prompt(version, "spd_set", channel=1, volts=12)
    fake.out[1] = True
    on = prompt(version, "spd_set", channel=1, volts=12)
    assert off != on
    assert "CH1 is off, set to 3.3 V with a 0.5 A limit." in off and "at once" not in off
    assert "CH1 is ON now, set to 3.3 V with a 0.5 A limit. This changes what the load gets at once." in on
    assert "CH2 is" not in on


def test_switch_on_prompt_names_both_setpoints_and_coupled_both_channels(fake):
    fake.sp[1] = [9.0, 0.2]
    asked = prompt(NEW, "spd_output", channel=1, on=True)
    assert "CH1 is off, set to 9 V with a 0.2 A limit." in asked and "at once" not in asked
    fake.track, fake.sp[2] = 1, [9.0, 0.2]
    asked = prompt(NEW, "spd_output", channel=1, on=True)
    assert "CH1 is off, set to 9 V" in asked and "CH2 is off, set to 9 V" in asked


@BOTH
def test_prompt_is_still_asked_when_the_state_cannot_be_read(fake, monkeypatch, version):
    lose(fake, monkeypatch, "CH1:VOLT?")
    asked = prompt(version, "spd_set", channel=1, volts=12)
    assert "The supply's present state could not be read." in asked and "Allow it?" in asked
    assert not writes(fake)


# ---- B8 ----------------------------------------------------------------------------

@BOTH
def test_prompt_states_the_whole_range_of_a_timer_program(fake, version):
    fake.steps[1][0], fake.steps[1][1] = [12.0, 0.1, 3], [1.0, 3.0, 3]
    asked = prompt(version, "spd_timer", channel=1, on=True)
    assert "Allowing it opens: CH1 up to 12 V and up to 3 A, in any combination." in asked


def test_prompt_includes_approvals_already_given(fake):
    assert not call(NEW, User(True), "spd_set", channel=1, volts=30, amps=0.1)[0]
    asked = prompt(NEW, "spd_set", channel=1, volts=3, amps=3)
    assert "Allowing it opens: CH1 up to 30 V and up to 3 A, in any combination." in asked


def test_prompt_leaves_out_approvals_of_another_mode(fake):
    srv._overrides["ch1_volts"], srv._overrides_mode = 30.0, "series"
    error = srv.LimitError("over", {"ch1_amps": 3.0})
    error.tracking = "independent"
    assert "CH1 up to 5 V and up to 3 A" in srv._opens(error)


def test_prompt_states_the_series_and_parallel_totals(fake):
    fake.track = 1
    asked = prompt(NEW, "spd_set", channel=1, volts=12)
    assert "the series output (CH1- to CH2+) up to 24 V, in any combination." in asked
    fake.track = 2
    asked = prompt(NEW, "spd_set", channel=1, amps=1)
    assert "the combined parallel current up to 2 A, in any combination." in asked


def test_prompt_states_the_protection_that_is_opened(fake, monkeypatch):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    fake.ocp[1], fake.sp[1], fake.out[1] = 0.5, [3.0, 0.1], True
    asked = prompt(NEW, "spd_ocp", channel=1, amps=2.0)
    assert "Allowing it opens: CH1 over-current protection up to 2 A." in asked
    assert "This changes what the load gets at once." in asked
    assert "CH1 over-current protection off (it never trips)." in prompt(NEW, "spd_ocp", channel=1, amps=3.5)


@BOTH
def test_a_timer_step_prompt_opens_nothing(fake, version):
    asked = prompt(version, "spd_timer_set", channel=1, step=1, volts=12, amps=0.1, seconds=3)
    assert "This only stores it: starting the program will ask again." in asked
    assert "Allowing it opens" not in asked and "CH1 is off" in asked


# ---- B10 ---------------------------------------------------------------------------

def later(monkeypatch, seconds, clocks=("monotonic", "time")):
    """Make the server's `clocks` (not the event loop's) read `seconds` ahead."""
    offset = [0.0]
    real = {"monotonic": time.monotonic, "time": time.time}  # before any test patches them

    def clock(name):
        return lambda: real[name]() + (offset[0] if name in clocks else 0.0)

    monkeypatch.setattr(srv, "time", types.SimpleNamespace(monotonic=clock("monotonic"), time=clock("time"),
                                                           sleep=time.sleep))
    return lambda _n: offset.__setitem__(0, seconds)


def test_prompt_states_the_time_limit(fake):
    assert prompt(OLD, "spd_set", channel=1, volts=12).endswith(
        "Allow it? Answer within 60 minutes: a later answer does not count.")


def test_a_late_yes_is_refused_on_the_older_protocol(fake, monkeypatch):
    user = User(True)
    user.meanwhile = later(monkeypatch, 3601)
    is_error, text = call(OLD, user, "spd_set", channel=1, volts=12)
    assert is_error and "more than 60 minutes after the question" in text
    assert "does not count" in text and "nothing was changed on the supply" in text
    assert "Make the request again" in text
    assert not writes(fake) and not srv._overrides


def test_a_late_yes_is_refused_on_the_newer_protocol(fake, monkeypatch):
    import mcp.server.request_state as rs
    user = User(True)
    now = rs.time.time()
    user.meanwhile = lambda _n: monkeypatch.setattr(rs.time, "time", lambda: now + 3601)
    is_error, text = call(NEW, user, "spd_set", channel=1, volts=12)
    assert is_error and "expired" in text and "60 minutes" in text
    assert not writes(fake) and not srv._overrides


@BOTH
def test_a_yes_at_59_minutes_counts(fake, monkeypatch, version):
    import mcp.server.request_state as rs
    server_later = later(monkeypatch, 3540)
    now = rs.time.time()

    def meanwhile(n):
        server_later(n)
        monkeypatch.setattr(rs.time, "time", lambda: now + 3540)

    user = User(True)
    user.meanwhile = meanwhile
    is_error, text = call(version, user, "spd_set", channel=1, volts=12)
    assert not is_error and fake.sp[1][0] == 12.0, text


# ---- B14 ---------------------------------------------------------------------------

def test_annotations(fake):
    tools = {t.name: t.annotations for t in run(srv.mcp.list_tools())}

    def hints(name):
        a = tools[name]
        return a.read_only_hint, a.destructive_hint, a.idempotent_hint, a.open_world_hint

    for name in ("spd_output", "spd_ramp", "spd_timer"):
        assert hints(name) == (False, True, False, False), name
    for name in ("spd_set", "spd_tracking", "spd_ocp"):
        assert hints(name) == (False, True, True, False), name
    for name in ("spd_output", "spd_ramp", "spd_timer", "spd_set", "spd_tracking", "spd_ocp", "spd_recall",
                 "spd_timer_set"):
        assert not tools[name].read_only_hint, name


# ---- B15 ---------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("tool, arguments, write, field, value", [
    ("spd_set", {"channel": 1, "volts": 3}, "CH1:VOLT ", "set_volts", 3.0),
    ("spd_ocp", {"channel": 1, "amps": 1.0}, "CH1:OCP ", "ocp_amps", 1.0),
], ids=["set", "ocp"])
def test_a_lost_status_after_a_change_is_not_an_error(fake, monkeypatch, version, tool, arguments, write,
                                                      field, value):
    lose(fake, monkeypatch, "SYST:STAT?", after=write)
    result = data(version, tool, **arguments)
    assert result[field] == value and result["output"] is None
    assert "applied and confirmed" in result["warning"] and "could not be read" in result["warning"]


# ---- B18 and approvals at a recall ------------------------------------------------

def slot(fake, number, volts, track):
    fake.mem[number] = {"sp": {1: [volts, 0.2], 2: [0.0, 0.0]}, "ocp": {1: 3.5, 2: 3.5},
                        "steps": copy.deepcopy(fake.steps), "track": track}


@BOTH
def test_recall_warns_against_the_cap_once_the_approvals_end(fake, version):
    fake.track = 1
    assert not call(version, User(True), "spd_set", channel=1, volts=6)[0]
    assert srv._overrides
    slot(fake, 2, 6.0, 0)
    result = data(version, "spd_recall", slot=2)
    assert not srv._overrides and result["overrides"] == "cleared (the tracking mode changed)"
    assert "CH1 voltage setpoint" in result["warning"] and "above the limit of 5 V" in result["warning"]
    assert "approvals ended" in result["warning"] and "switching on will be refused, or ask for approval" in result["warning"]


def test_recall_in_the_same_mode_keeps_approvals(fake):
    run(srv.spd_set(1, Ctx(True), volts=6))
    slot(fake, 2, 6.0, 0)
    result = srv.spd_recall(2)
    assert srv._overrides == {"ch1_volts": 6.0} and "overrides" not in result
    assert "warning" not in result  # the approval still applies to the recalled value


def test_recall_within_the_cap_has_no_warning(fake):
    run(srv.spd_set(1, Ctx(True), volts=6))
    slot(fake, 2, 3.0, 0)
    assert "warning" not in srv.spd_recall(2)


@pytest.mark.parametrize("failing", ["*RCL 2", "SYST:STAT?"])
def test_a_recall_that_fails_ends_approvals(fake, monkeypatch, failing):
    run(srv.spd_set(1, Ctx(True), volts=6))
    slot(fake, 2, 3.0, 1)
    write = fake.write

    def fail(line):
        write(line)
        if line == failing and any(sent.startswith("*RCL") for sent in fake.sent):
            raise NoReply("lost")

    monkeypatch.setattr(fake, "write", fail)
    with pytest.raises(srv.ToolError):
        srv.spd_recall(2)
    assert not srv._overrides


def test_recall_still_succeeds_when_the_second_check_cannot_be_made(fake, monkeypatch):
    fake.track = 1  # the recall changes the mode, so the approvals end and it checks again
    run(srv.spd_set(1, Ctx(True), volts=6))
    slot(fake, 2, 3.0, 0)

    def broken(self, st):
        if self.limits.ch1_volts == 5:
            raise NoReply("lost")
        return []

    monkeypatch.setattr(srv.SPD3303X, "recall_warnings", broken)
    result = srv.spd_recall(2)
    assert "could not be checked" in result["note"] and result["slot"] == 2


# ---- C1 ----------------------------------------------------------------------------

def test_an_approval_does_not_count_when_its_status_read_fails(fake, monkeypatch):
    assert not call(NEW, User(True), "spd_set", channel=1, volts=8)[0]
    write, lost = fake.write, []

    def once(line):
        write(line)
        if line == "SYST:STAT?" and not lost:
            lost.append(line)
            fake._reply = None

    monkeypatch.setattr(fake, "write", once)
    user = User("decline")
    is_error, text = call(NEW, user, "spd_set", channel=1, volts=7)
    assert is_error and len(user.asked) == 1 and fake.sp[1][0] == 8.0, text
    assert srv._overrides == {"ch1_volts": 8.0}  # not thrown away
    assert not call(NEW, User(), "spd_set", channel=1, volts=7)[0]


# ---- C2, B25, B26 ------------------------------------------------------------------

def test_required_ocp_is_named_without_a_value(fake, monkeypatch):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    fake.sp[1] = [3.0, 0.1]
    is_error, text = call(NEW, None, "spd_output", channel=1, on=True)
    assert is_error and "In the way: SPD3303X_CH1_MAX_OCP. " in text and "at least" not in text


def test_the_refusal_speaks_to_any_client_first(fake):
    is_error, text = call(NEW, None, "spd_set", channel=1, volts=12)
    assert is_error
    first = text.index("environment settings in this client's MCP server configuration")
    assert first < text.index("In Claude Code: ") < text.index("claude mcp add")


def test_instructions(fake):
    text = srv.mcp.instructions
    assert "CH1 and CH2 only switch on with OCP armed" in text and "CH3 is not covered" in text
    assert "have been on and are all off again, at spd_all_off, when the tracking mode changes" in text


# ---- C8, C9 ------------------------------------------------------------------------

@BOTH
@pytest.mark.parametrize("interval", [0, 0.01], ids=["at once", "spaced"])
def test_measure_says_whether_the_output_is_on(fake, version, interval):
    fake.sp[2] = [3.0, 0.1]
    off = data(version, "spd_measure", channel=2, count=2, interval_s=interval)
    assert off["output"] is False and off["mode"] is None
    assert off["note"] == "the output is off: these are readings of an output that is switched off"
    fake.out[2] = True
    on = data(version, "spd_measure", channel=2, count=2, interval_s=interval)
    assert on["output"] is True and on["mode"] == "CV" and "note" not in on
    assert on["summary"]["volts"]["mean"] == 3.0


def test_measure_without_a_status(fake, monkeypatch):
    lose(fake, monkeypatch, "SYST:STAT?")
    result = srv.spd_measure(1)
    assert result["output"] is None and result["mode"] is None and "note" not in result


def test_save_is_reported_as_unconfirmed(fake):
    assert srv.spd_save(2) == {"saved": 2,
                               "note": "sent; the supply does not acknowledge a save, so it is unconfirmed"}
    assert list(fake.mem) == [2]


def test_tracking_says_when_it_ended_approvals(fake):
    assert "overrides" not in srv.spd_tracking("independent")
    run(srv.spd_set(1, Ctx(True), volts=8))
    assert srv.spd_tracking("series")["overrides"] == "cleared" and not srv._overrides


def test_a_refused_tracking_change_keeps_approvals(fake):
    run(srv.spd_set(1, Ctx(True), volts=8))
    fake.out[1] = True
    with pytest.raises(srv.ToolError):
        srv.spd_tracking("series")
    assert srv._overrides == {"ch1_volts": 8.0}


# ---- C10 ---------------------------------------------------------------------------

NUMBERS = [
    ("spd_set", {"channel": 1, "volts": 1}, ("channel", "volts", "amps")),
    ("spd_output", {"channel": 1, "on": True}, ("channel", "expect_volts", "expect_amps")),
    ("spd_ramp", {"channel": 1, "volts": 1, "amps": 0.1, "seconds": 2},
     ("channel", "volts", "amps", "seconds", "abort_amps", "steps")),
    ("spd_ocp", {"channel": 1, "amps": 1}, ("channel", "amps")),
    ("spd_timer_set", {"channel": 1, "step": 1, "volts": 1, "amps": 0.1, "seconds": 1},
     ("channel", "step", "volts", "amps", "seconds")),
    ("spd_timer", {"channel": 1, "on": True}, ("channel",)),
    ("spd_timer_get", {"channel": 1}, ("channel",)),
    ("spd_measure", {"channel": 1}, ("channel", "count", "interval_s")),
    ("spd_save", {"slot": 1}, ("slot",)),
    ("spd_recall", {"slot": 1}, ("slot",)),
    ("spd_display", {"channel": 1, "select": True}, ("channel",)),
]


@BOTH
def test_booleans_are_not_numbers(fake, version):
    found = state(fake)

    async def go():
        async with client(version, User()) as c:
            for tool, arguments, names in NUMBERS:
                for name in names:
                    for value in (True, False):
                        r = await c.call_tool(tool, {**arguments, name: value})
                        assert r.is_error, (tool, name, value)
    run(go())
    assert not fake.sent and state(fake) == found


@pytest.mark.parametrize("tool, name, low, high", [
    ("spd_set", "volts", 0, 32), ("spd_set", "amps", 0, 3.2),
    ("spd_ramp", "volts", 0, 32), ("spd_ramp", "amps", 0, 3.2),
    ("spd_ramp", "seconds", 1, 60), ("spd_ramp", "steps", 2, 200), ("spd_ocp", "amps", 0.001, 3.5),
    ("spd_timer_set", "volts", 0, 32), ("spd_timer_set", "amps", 0, 3.2), ("spd_timer_set", "seconds", 0, 10000),
    ("spd_measure", "count", 1, 600), ("spd_measure", "interval_s", 0, 60),
])
def test_schema_ranges(fake, tool, name, low, high):
    schema = next(t for t in run(srv.mcp.list_tools()) if t.name == tool).input_schema["properties"][name]
    number = next(s for s in schema.get("anyOf", [schema]) if s.get("type") != "null")
    assert (number["minimum"], number["maximum"]) == (low, high)


@BOTH
def test_an_integer_is_still_a_number(fake, version):
    assert not call(version, User(True), "spd_set", channel=1, volts=12, amps=0)[0]
    assert fake.sp[1] == [12.0, 0.0]


@BOTH
def test_out_of_range_is_refused_with_nothing_sent(fake, version):
    for tool, arguments in (("spd_set", {"channel": 1, "volts": 33}), ("spd_ocp", {"channel": 1, "amps": 0}),
                            ("spd_ramp", {"channel": 1, "volts": 1, "amps": 0.1, "seconds": 61})):
        assert call(version, User(), tool, **arguments)[0]
    assert not fake.sent


# ---- review F1: a coupled output is stated whole ------------------------------------

@BOTH
def test_a_second_series_prompt_states_the_approvals_in_force(fake, version):
    fake.track = 1
    assert not call(version, User(True), "spd_set", channel=1, volts=1, amps=2.0)[0]
    fake.sp = {1: [3.0, 0.1], 2: [3.0, 0.1]}  # turned up at the front panel
    asked = prompt(version, "spd_output", channel=1, on=True)
    assert ("Allowing it opens: CH1 up to 5 V and up to 2 A, CH2 up to 5 V and up to 2 A, "
            "the series output (CH1- to CH2+) up to 6 V, in any combination.") in asked


@pytest.mark.parametrize("track, first, second, total", [
    (1, {"volts": 20}, {"amps": 2}, "the series output (CH1- to CH2+) up to 40 V"),
    (2, {"amps": 2}, {"volts": 8}, "the combined parallel current up to 4 A"),
], ids=["series", "parallel"])
def test_a_coupled_prompt_states_the_total_it_did_not_raise(fake, track, first, second, total):
    fake.track = track
    assert not call(NEW, User(True), "spd_set", channel=1, **first)[0]
    assert total in prompt(NEW, "spd_set", channel=1, **second)


# ---- review F2: two prompts open at once --------------------------------------------

@BOTH
def test_two_open_prompts_cannot_add_up_to_more_than_either_said(fake, version):
    asked = []

    async def go():
        both = asyncio.Event()

        async def user(context, params):
            asked.append(params.message)
            if len(asked) == 2:
                both.set()
            if len(asked) <= 2:
                await both.wait()
            return ElicitResult(action="accept", content={"allow": True})

        async with client(version, user) as c:
            pair = await asyncio.gather(c.call_tool("spd_set", {"channel": 1, "volts": 30, "amps": 0.1}),
                                        c.call_tool("spd_set", {"channel": 1, "volts": 3, "amps": 3}))
            granted = dict(srv._overrides)
            again = await c.call_tool("spd_set", {"channel": 1, "volts": 30, "amps": 3})
            return pair, granted, again

    pair, granted, again = run(go())
    refused = [r for r in pair if r.is_error]
    assert len(refused) == 1, [r.content[0].text for r in pair]
    text = refused[0].content[0].text
    assert "another approval was given while this prompt was open" in text
    assert "nothing was changed on the supply" in text and "Make the request again" in text
    assert granted in ({"ch1_volts": 30.0}, {"ch1_amps": 3.0})
    assert len(asked) == 3 and not again.is_error  # the combination is asked about, in full
    assert "CH1 up to 30 V and up to 3 A" in asked[2]


@BOTH
def test_a_second_approval_on_top_of_a_first_still_counts(fake, version):
    assert not call(version, User(True), "spd_set", channel=1, volts=30, amps=0.1)[0]
    assert not call(version, User(True), "spd_set", channel=1, volts=3, amps=3)[0]
    assert srv._overrides == {"ch1_volts": 30.0, "ch1_amps": 3.0} and fake.sp[1] == [3.0, 3.0]


# ---- review F3: time asleep counts --------------------------------------------------

@pytest.mark.parametrize("clock", ["time", "monotonic"])
def test_either_clock_makes_a_yes_late_on_the_older_protocol(fake, monkeypatch, clock):
    user = User(True)
    user.meanwhile = later(monkeypatch, 8 * 3600, clocks=(clock,))
    is_error, text = call(OLD, user, "spd_set", channel=1, volts=12)
    assert is_error and "more than 60 minutes after the question" in text, text
    assert not writes(fake) and not srv._overrides


# ---- review F6a, F8 ------------------------------------------------------------------

def test_a_parallel_prompt_names_the_protection_that_guards(fake, monkeypatch):
    monkeypatch.setenv("SPD3303X_CH2_MAX_OCP", "1")
    fake.track, fake.ocp[1], fake.out[1], fake.out[2] = 2, 0.5, True, True
    fake.sp = {1: [3.0, 0.1], 2: [3.0, 0.1]}
    asked = prompt(NEW, "spd_ocp", channel=1, amps=2.0)
    assert "Allowing it opens: CH1 over-current protection up to 2 A." in asked


def test_measure_in_parallel_mode_says_the_cc_flag_means_nothing(fake):
    fake.track, fake.out[1], fake.out[2] = 2, True, True
    assert "parallel mode" in srv.spd_measure(1)["note"]
    fake.track = 0
    assert "note" not in srv.spd_measure(1)


# ---- fix pass 2: lead's decisions at G1 --------------------------------------------

@pytest.mark.parametrize("why", ["output on", "bad slot", "status lost"])
def test_a_recall_refused_before_it_is_sent_keeps_approvals(fake, monkeypatch, why):
    run(srv.spd_set(1, Ctx(True), volts=6))
    if why == "output on":
        run(srv.spd_output(1, True, Ctx(True), 6))
    if why == "status lost":
        calls = []
        write = fake.write

        def lossy(line):
            write(line)
            if line == "SYST:STAT?":
                calls.append(line)
                if len(calls) == 2:  # the recall's own first read, after supply()'s
                    fake._reply = None

        monkeypatch.setattr(fake, "write", lossy)
    with pytest.raises(srv.ToolError):
        srv.spd_recall(9 if why == "bad slot" else 2)
    assert not any(line.startswith("*RCL") for line in fake.sent)
    assert srv._overrides == {"ch1_volts": 6.0}


class Busy:
    """_lock as another call leaves it: free only to one that waits over a minute."""

    def __init__(self):
        self.lock = threading.Lock()

    def acquire(self, blocking=True, timeout=-1):
        return timeout >= 60 and self.lock.acquire(timeout=timeout)

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *exc):
        self.lock.release()


@pytest.mark.parametrize("tool, channel", [("spd_output", 1), ("spd_output", 2), ("spd_output", 3),
                                           ("spd_timer", 1), ("spd_timer", 2)])
def test_a_switch_off_waits_as_long_as_all_off(fake, monkeypatch, tool, channel):
    monkeypatch.setattr(srv, "_lock", Busy())
    is_error, text = call(NEW, User(), tool, channel=channel, on=False)
    assert not is_error, text


def test_a_switch_on_does_not_wait_longer(fake, monkeypatch):
    monkeypatch.setattr(srv, "_lock", Busy())
    is_error, text = call(NEW, User(), "spd_output", channel=1, on=True)
    assert is_error and "busy" in text


UNUSABLE = [{"expect_volts": 33}, {"expect_volts": -1}, {"expect_amps": 3.3}, {"expect_volts": True},
            {"expect_amps": False}, {"expect_volts": 33, "expect_amps": True}]


@BOTH
@pytest.mark.parametrize("arguments", UNUSABLE, ids=str)
def test_a_switch_off_is_not_refused_over_expect_arguments(fake, version, arguments):
    fake.out[1] = True
    result = data(version, "spd_output", channel=1, on=False, **arguments)
    assert result["output"] is False and not fake.out[1]
    assert all(name in result["note"] for name in arguments) and "ignored" in result["note"]


def test_a_plain_switch_off_has_no_ignored_note(fake):
    fake.out[1] = True
    assert "ignored" not in str(data(NEW, "spd_output", channel=1, on=False))


@BOTH
@pytest.mark.parametrize("arguments, message", [
    ({"expect_volts": 33}, "Input should be less than or equal to 32"),
    ({"expect_volts": -1}, "Input should be greater than or equal to 0"),
    ({"expect_amps": 3.3}, "Input should be less than or equal to 3.2"),
    ({"expect_volts": True}, "a number is needed here, not true or false"),
    ({"expect_amps": False}, "a number is needed here, not true or false"),
], ids=str)
def test_a_switch_on_still_refuses_them(fake, version, arguments, message):
    is_error, text = call(version, User(), "spd_output", channel=1, on=True, **arguments)
    assert is_error and message in text and next(iter(arguments)) in text
    assert not fake.sent
