"""The approval prompt over the real protocol: the real server object, the SDK's
client session and in-memory streams, against the simulated supply. Both ways of
asking: elicitation/create (2025-11-25) and InputRequiredResult (2026-07-28)."""

import asyncio
import copy
import threading
import time
from contextlib import asynccontextmanager

import pytest
from mcp.client import Client, ClientSession
from mcp.client._memory import InMemoryTransport
from mcp.server.request_state import AESGCMRequestStateCodec
from mcp.shared.exceptions import MCPError
from mcp.server.elicitation import render_elicitation_schema
from mcp.types import ElicitationCapability, ElicitResult, UrlElicitationCapability

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X

from test_ramp import clock  # noqa: F401 (fixture)
from test_supply import FakeSupply

OLD, NEW = "2025-11-25", "2026-07-28"
BOTH = pytest.mark.parametrize("version", [OLD, NEW])
YES = ElicitResult(action="accept", content={"allow": True})


@pytest.fixture
def fake(monkeypatch):
    fake = FakeSupply()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "5")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "0.5")
    for name in ("SPD3303X_MAX_OCP", "SPD3303X_CH1_MAX_OCP", "SPD3303X_CH2_MAX_OCP", "SPD3303X_CH3_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    srv._clear_overrides()
    srv._pending.clear()
    yield fake
    srv._clear_overrides()
    srv._pending.clear()


class User:
    """The person at the client: answers prompts from a script."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked: list[str] = []
        self.meanwhile = None  # called while the prompt is open

    async def __call__(self, context, params):
        self.asked.append(params.message)
        assert params.requested_schema["properties"]["allow"]["type"] == "boolean"
        if self.meanwhile:
            self.meanwhile(len(self.asked))
        answer = self.answers.pop(0)
        if isinstance(answer, ElicitResult):
            return answer
        if answer in ("decline", "cancel"):
            return ElicitResult(action=answer)
        return ElicitResult(action="accept", content={"allow": answer})


@asynccontextmanager
async def client(version, user=None):
    mode = "legacy" if version == OLD else version
    async with Client(InMemoryTransport(srv.mcp), mode=mode, elicitation_callback=user) as c:
        assert c.protocol_version == version
        yield c


def call(version, user, tool, **arguments):
    """One tool call, with any retries the client makes: (is_error, text)."""
    async def go():
        async with client(version, user) as c:
            r = await c.call_tool(tool, arguments)
            return r.is_error, r.content[0].text
    return asyncio.run(go())


WRITES = ("CH1:VOLT ", "CH1:CURR ", "CH2:VOLT ", "CH2:CURR ", "CH1:OCP ", "CH2:OCP ", "OUTP ", "TIME ",
          "TIME:SET ")


def writes(fake):
    return [line for line in fake.sent if line.startswith(WRITES) and "?" not in line]


def state(fake):
    """What a request could change on the supply."""
    return copy.deepcopy((fake.sp, fake.out, fake.ocp, fake.steps, fake.timer, fake.track))


def _timer_program(fake):
    fake.steps[1][0] = [12.0, 0.1, 3]


def _high_setpoint(fake):
    fake.sp[1] = [9.0, 0.2]


# one over-cap request per tool that can ask: (tool, arguments, preparation, did it happen)
TOOLS = [
    ("spd_set", {"channel": 1, "volts": 12}, None, lambda f: f.sp[1][0] == 12.0),
    ("spd_output", {"channel": 1, "on": True}, _high_setpoint, lambda f: f.out[1]),
    ("spd_ramp", {"channel": 1, "volts": 6, "amps": 0.1, "seconds": 2}, None, lambda f: f.out[1]),
    ("spd_ocp", {"channel": 1, "amps": 2.0}, "ocp", lambda f: f.ocp[1] == 2.0),
    ("spd_timer_set", {"channel": 1, "step": 1, "volts": 12, "amps": 0.1, "seconds": 3}, None,
     lambda f: f.steps[1][0] == [12.0, 0.1, 3]),
    ("spd_timer", {"channel": 1, "on": True}, _timer_program, lambda f: f.timer[1]),
]


@BOTH
@pytest.mark.parametrize("tool, arguments, prepare, done", TOOLS, ids=[t[0] for t in TOOLS])
@pytest.mark.parametrize("answer", [True, "decline", "cancel", False])
def test_every_tool_asks_before_changing_anything(fake, clock, monkeypatch, version, tool, arguments,  # noqa: F811
                                                  prepare, done, answer):
    if prepare == "ocp":  # a required OCP, raised while the output is on
        monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
        fake.ocp[1], fake.sp[1], fake.out[1] = 0.5, [3.0, 0.1], True
    elif prepare:
        prepare(fake)
    user = User(answer)
    user.meanwhile = lambda n: before.append(writes(fake))
    before: list = []
    found = state(fake)
    is_error, text = call(version, user, tool, **arguments)
    assert before == [[]] and len(user.asked) == 1
    if answer is True:
        assert not is_error, text
        assert done(fake)
    else:
        assert is_error and "did not approve" in text
        assert not writes(fake) and not srv._overrides and not done(fake)
        assert state(fake) == found


@BOTH
def test_approval_is_the_same_and_lasts(fake, version):
    user = User(True)
    assert not call(version, user, "spd_set", channel=1, volts=12, amps=1.5)[0]
    assert srv._overrides == {"ch1_volts": 12.0, "ch1_amps": 1.5}
    assert "12 V" in user.asked[0] and "1.5 A" in user.asked[0] and "until the outputs" in user.asked[0]
    assert not call(version, User(), "spd_set", channel=1, volts=11)[0]  # within it: no question


def test_prompt_text_is_identical_on_both(fake):
    asked = []
    for version in (OLD, NEW):
        user = User("decline")
        call(version, user, "spd_set", channel=1, volts=12)
        asked.append(user.asked)
    assert asked[0] == asked[1]


@BOTH
def test_within_cap_does_not_ask(fake, version):
    user = User()
    assert not call(version, user, "spd_set", channel=1, volts=3)[0]
    assert not user.asked


@BOTH
@pytest.mark.parametrize("answer", [ElicitResult(action="accept"), ElicitResult(action="accept", content={}),
                                    ElicitResult(action="accept", content={"allow": "perhaps"})],
                         ids=["no content", "no allow", "not a boolean"])
def test_malformed_answer_is_refused(fake, version, answer):
    is_error, text = call(version, User(answer), "spd_set", channel=1, volts=12)
    assert is_error and "could not be read" in text and "nothing was changed on the supply" in text
    assert "must be a JSON true or false" in text and "stop retrying and tell the user" in text
    assert "could not ask" not in text and "claude mcp" not in text
    assert not writes(fake) and not srv._overrides


@BOTH
def test_client_without_elicitation_is_told_what_the_user_can_do(fake, version):
    is_error, text = call(version, None, "spd_set", channel=1, volts=13.2)
    assert is_error
    for part in ("CH1 voltage 13.2 V is above the limit of 5 V", "could not ask",
                 "nothing was changed on the supply", "In the way: SPD3303X_MAX_VOLTS (this request needs at least 13.2 V).",
                 "Only the user can raise", "-s local", "replaces the user-scope one",
                 "claude mcp remove spd3303x -s local", "serial or host, OCP requirement, CH3 lock", "/mcp",
                 "docs/mcp-tools.md", "Claude must not run these commands"):
        assert part in text
    assert "approvals already given" not in text and "-e " not in text and "spd_ocp" not in text
    assert ("Elicitation not supported" if version == OLD else "did not declare") in text
    assert not writes(fake) and not srv._overrides and not srv._pending


@BOTH
def test_second_cap_asks_again(fake, version):
    def change(n):
        if n == 1:
            fake.sp[1] = [9.0, 1.0]  # turned up at the front panel while the prompt is open

    fake.sp[1] = [9.0, 0.2]
    user = User(True, True)
    user.meanwhile = change
    assert not call(version, user, "spd_output", channel=1, on=True)[0]
    assert len(user.asked) == 2 and "1 A" not in user.asked[0].split("Allow")[0]
    assert "current setpoint 1 A" in user.asked[1]
    assert srv._overrides == {"ch1_volts": 9.0, "ch1_amps": 1.0} and fake.out[1]


@BOTH
def test_grants_what_was_shown_not_what_is_there_now(fake, version):
    def change(n):
        if n == 1:
            fake.sp[1] = [30.0, 0.2]

    fake.sp[1] = [9.0, 0.2]
    user = User(True, "decline")
    user.meanwhile = change
    assert call(version, user, "spd_output", channel=1, on=True)[0]
    assert srv._overrides == {"ch1_volts": 9.0} and len(user.asked) == 2 and not fake.out[1]


@BOTH
def test_at_most_four_questions(fake, version):
    def change(n):
        fake.sp[1] = [9.0 + n, 0.2]

    fake.sp[1] = [9.0, 0.2]
    user = User(True, True, True, True, True)
    user.meanwhile = change
    is_error, text = call(version, user, "spd_output", channel=1, on=True)
    assert is_error and "still above the cap" in text
    assert len(user.asked) == 4 and not fake.out[1]


@BOTH
def test_one_call_approval_is_not_kept(fake, version):
    user = User(True)
    assert not call(version, user, "spd_timer_set", channel=1, step=1, volts=12, amps=1, seconds=3)[0]
    assert fake.steps[1][0] == [12.0, 1.0, 3] and "will ask again" in user.asked[0]
    assert srv._overrides == {}


@BOTH
def test_mode_change_while_the_prompt_is_open(fake, version):
    def change(n):
        if n == 1:
            fake.track = 0

    fake.track = 1
    user = User(True, "decline")
    user.meanwhile = change
    is_error, text = call(version, user, "spd_set", channel=1, volts=12)
    assert is_error and "did not approve" in text
    assert len(user.asked) == 2 and "series" in user.asked[0] and "series" not in user.asked[1]
    assert not srv._overrides and fake.sp[1][0] == 0.0


# ---- 2026-07-28: what the client sends back -------------------------------------

SET = {"channel": 1, "volts": 12.0}


def retry(state, responses, arguments=SET, tool="spd_set", again=1):
    """A hand-made retry: (is_error, text) of each of `again` identical sends."""
    async def go():
        async with client(NEW, User()) as c:
            out = []
            for _ in range(again):
                r = await c.session.call_tool(tool, arguments, input_responses=responses, request_state=state,
                                              allow_input_required=True)
                out.append((r.is_error, r.content[0].text))
            return out
    return asyncio.run(go())


def question(arguments=SET, tool="spd_set"):
    """The first round only: the request_state the server hands out."""
    async def go():
        async with client(NEW, User()) as c:
            r = await c.session.call_tool(tool, arguments, allow_input_required=True)
            assert list(r.input_requests) == ["approval"]
            return r.request_state
    return asyncio.run(go())


def unchanged(fake):
    return not writes(fake) and not srv._overrides


def test_request_state_is_sealed(fake):
    state = question()
    assert state.startswith("v1.") and "ch1_volts" not in state and unchanged(fake)


def test_answer_without_state_is_refused(fake):
    [(is_error, text)] = retry(None, {"approval": YES})
    assert is_error and "nothing was changed" in text and unchanged(fake)


def test_state_without_answer_is_refused(fake):
    [(is_error, text)] = retry(question(), None)
    assert is_error and "no answer" in text and unchanged(fake)


@pytest.mark.parametrize("spoil", [lambda s: s[:-6] + ("AAAAAA" if s[-6:] != "AAAAAA" else "BBBBBB"),
                                   lambda s: '{"why": "", "raises": {"ch1_volts": 32}, "asks": 0}'],
                         ids=["tampered", "made up"])
def test_forged_state_is_refused(fake, spoil):
    [(is_error, text)] = retry(spoil(question()), {"approval": YES})
    assert is_error and "Nothing was changed" in text and unchanged(fake)


def test_expired_state_is_refused(fake, monkeypatch):
    state = question()
    import mcp.server.request_state as rs
    now = rs.time.time()
    monkeypatch.setattr(rs.time, "time", lambda: now + 3601)
    [(is_error, text)] = retry(state, {"approval": YES})
    assert is_error and "expired" in text and "Nothing was changed" in text and unchanged(fake)


def test_state_from_before_a_restart_is_refused(fake, monkeypatch):
    state = question()
    boundary = next(m for m in srv.mcp.middleware if type(m).__name__ == "RequestStateBoundary")
    monkeypatch.setattr(boundary._security, "codec", AESGCMRequestStateCodec([b"k" * 32]))  # a new process's key
    [(is_error, text)] = retry(state, {"approval": YES})
    assert is_error and "restarted" in text and unchanged(fake)


@pytest.mark.parametrize("tool, arguments", [("spd_set", {"channel": 1, "volts": 30.0}),
                                             ("spd_set", {"channel": 2, "volts": 12.0}),
                                             ("spd_timer_set", {"channel": 1, "step": 1, "volts": 12.0,
                                                                "amps": 0.1, "seconds": 3})],
                         ids=["other value", "other channel", "other tool"])
def test_answer_for_another_call_is_refused(fake, tool, arguments):
    [(is_error, text)] = retry(question(), {"approval": YES}, arguments=arguments, tool=tool)
    assert is_error and "different request" in text and unchanged(fake)


def test_answer_counts_once(fake):
    state = question()
    first, second = retry(state, {"approval": YES}, again=2)
    assert not first[0] and fake.sp[1][0] == 12.0
    assert second[0] and "nothing was changed" in second[1]
    srv._clear_overrides()  # the approval ended; the old answer must not bring it back
    [(is_error, _)] = retry(state, {"approval": YES})
    assert is_error and not srv._overrides


def test_arguments_cannot_carry_an_answer(fake):
    async def go():
        async with client(NEW, User()) as c:
            for tool in (await c.list_tools()).tools:
                assert not {"request_state", "requestState", "input_responses",
                            "inputResponses", "ctx"} & set(tool.input_schema["properties"])
            r = await c.session.call_tool(
                "spd_set", {**SET, "input_responses": {"approval": {"action": "accept", "content": {"allow": True}}},
                            "request_state": "x"}, allow_input_required=True)
            text = r.content[0].text
            assert r.is_error and "input_responses" in text and "request_state" in text
    asyncio.run(go())
    assert unchanged(fake)


def test_unrelated_protocol_errors_pass_through(fake):
    async def go():
        async with client(NEW) as c:
            with pytest.raises(MCPError):
                await c.read_resource("nothing://here")
    asyncio.run(go())


@BOTH
def test_ramp_with_required_ocp_asks_before_changing_anything(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    fake.sp[1] = [3.3, 0.2]
    user = User("decline")
    call(version, user, "spd_ramp", channel=1, volts=4, amps=0.1, seconds=2)
    assert len(user.asked) == 1 and "over-current protection" in user.asked[0]
    assert fake.sp[1] == [3.3, 0.2] and not writes(fake)


@BOTH
def test_ramp_asks_once_for_volts_and_ocp(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    user = User("decline")
    call(version, user, "spd_ramp", channel=1, volts=12, amps=0.1, seconds=2)
    assert len(user.asked) == 1 and not writes(fake)
    assert "voltage 12 V" in user.asked[0] and "over-current protection" in user.asked[0]


@BOTH
@pytest.mark.parametrize("track", [1, 2], ids=["series", "parallel"])
def test_ramp_refuses_a_paused_timer_on_the_coupled_channel(fake, version, track):
    fake.track, fake.timer[2], fake.steps[2][0] = track, True, [12.0, 0.1, 3]
    fake.sp[1] = [3.3, 0.2]
    found = state(fake)
    user = User()
    is_error, text = call(version, user, "spd_ramp", channel=1, volts=4, amps=0.1, seconds=2)
    assert is_error and "CH2 has a paused timer program" in text
    assert not user.asked and not writes(fake) and state(fake) == found


@BOTH
def test_ramp_does_not_ask_after_it_has_written(fake, monkeypatch, version):
    """The OCP requirement is broken at the front panel between ramp's check and
    the switch-on: a refusal, not a question."""
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    fake.ocp[1] = 0.5
    write = fake.write

    def turned_up(line):
        write(line)
        if line.startswith("CH1:VOLT "):
            fake.ocp[1] = 3.5

    monkeypatch.setattr(fake, "write", turned_up)
    user = User()
    is_error, text = call(version, user, "spd_ramp", channel=1, volts=4, amps=0.1, seconds=2)
    assert is_error and "stopped before switching on" in text and "0 V and 0.1 A" in text
    assert not user.asked and not fake.out[1]


# ---- spd_all_off cancels open questions ------------------------------------------

OPEN = [("spd_output", {"channel": 1, "on": True}, _high_setpoint),  # an approval that lasts
        ("spd_ramp", {"channel": 1, "volts": 6, "amps": 0.1, "seconds": 2}, None),
        ("spd_timer_set", {"channel": 1, "step": 1, "volts": 12, "amps": 0.1, "seconds": 3}, None),  # one call
        ("spd_set", {"channel": 1, "volts": 12}, None)]


@BOTH
@pytest.mark.parametrize("tool, arguments, prepare", OPEN, ids=[t[0] for t in OPEN])
def test_all_off_cancels_an_open_question(fake, clock, version, tool, arguments, prepare):  # noqa: F811
    if prepare:
        prepare(fake)
    found = state(fake)
    user = User(True)
    user.meanwhile = lambda n: srv.spd_all_off()
    is_error, text = call(version, user, tool, **arguments)
    assert is_error and "cancelled by spd_all_off" in text and "again" in text
    assert state(fake) == found and not any(fake.out.values()) and not srv._overrides
    assert not [w for w in writes(fake) if not w.endswith("OFF")]
    # the next request is asked afresh and works
    assert not call(version, User(True), tool, **arguments)[0]


@BOTH
@pytest.mark.parametrize("lasting", [True, False], ids=["lasting", "one call"])
def test_all_off_between_the_yes_and_the_action(fake, monkeypatch, version, lasting):
    allow = srv._allow

    async def then_all_off(*args):
        await allow(*args)
        srv.spd_all_off()

    monkeypatch.setattr(srv, "_allow", then_all_off)
    tool, arguments = (("spd_set", SET) if lasting else
                       ("spd_timer_set", {"channel": 1, "step": 1, "volts": 12, "amps": 0.1, "seconds": 3}))
    found = state(fake)
    is_error, text = call(version, User(True), tool, **arguments)
    assert is_error and "cancelled by spd_all_off" in text
    assert state(fake) == found and not srv._overrides


@BOTH
def test_all_off_that_cannot_reach_the_supply_still_cancels(fake, monkeypatch, version):
    connect = srv.connect

    def all_off_fails(n):
        def unplugged(**_):
            raise srv.TransportError("unplugged")

        monkeypatch.setattr(srv, "connect", unplugged)
        with pytest.raises(srv.ToolError):
            srv.spd_all_off()
        monkeypatch.setattr(srv, "connect", connect)

    user = User(True)
    user.meanwhile = all_off_fails
    is_error, text = call(version, user, "spd_set", channel=1, volts=12)
    assert is_error and "cancelled by spd_all_off" in text and unchanged(fake)


def test_all_off_moves_the_epoch_again_once_it_has_the_supply(fake, monkeypatch):
    """A question worked out while spd_all_off waited for the supply dies too."""
    connect, seen = srv.connect, []

    def connected(**kwargs):
        seen.append(srv._epoch)
        return connect(**kwargs)

    monkeypatch.setattr(srv, "connect", connected)
    srv.spd_all_off()
    assert srv._epoch != seen[0]


@BOTH
def test_a_failing_all_off_cancels_questions_asked_while_it_waited(fake, monkeypatch, version):
    """spd_all_off bumps the epoch, then waits for the supply; a question worked
    out in that wait must still die if the all-off then fails."""
    fake.sp[1] = [9.0, 0.2]
    assert not call(version, User(True), "spd_set", channel=2, volts=10)[0]
    assert srv._overrides == {"ch2_volts": 10.0}
    connect, lock = srv.connect, srv._lock
    waiting, go, failed = threading.Event(), threading.Event(), []

    def all_off():
        try:
            srv.spd_all_off()
        except srv.ToolError as e:
            failed.append(str(e))

    off = threading.Thread(target=all_off, daemon=True)

    class HeldBack:
        """_lock, except that spd_all_off's wait for it lasts until `go`."""

        def acquire(self, timeout):
            if threading.current_thread() is off:
                waiting.set()
                assert go.wait(10)
            return lock.acquire(timeout=timeout)

        def release(self):
            lock.release()

        def __enter__(self):
            lock.acquire()

        def __exit__(self, *exc):
            lock.release()

    def unplugged(**kwargs):
        if threading.current_thread() is off:
            raise srv.TransportError("unplugged")
        return connect(**kwargs)

    monkeypatch.setattr(srv, "_lock", HeldBack())
    monkeypatch.setattr(srv, "connect", unplugged)
    off.start()
    assert waiting.wait(10)

    def all_off_fails(n):
        go.set()
        off.join(10)

    user = User(True)
    user.meanwhile = all_off_fails
    found = state(fake)
    is_error, text = call(version, user, "spd_output", channel=1, on=True)
    assert failed == ["unplugged"] and len(user.asked) == 1
    assert is_error and "cancelled by spd_all_off" in text
    assert state(fake) == found and not fake.out[1] and not srv._overrides


@BOTH
def test_the_epoch_is_taken_when_the_question_is_worked_out(fake, monkeypatch, version):
    """spd_all_off after the supply was read (under _lock) but before the
    question is put: the question is already stale."""
    run, ran = srv._run, []

    def then_all_off(*args):
        try:
            return run(*args)
        except srv.LimitError:
            if not ran:
                ran.append(True)
                srv.spd_all_off()
            raise

    monkeypatch.setattr(srv, "_run", then_all_off)
    user = User(True)
    is_error, text = call(version, user, "spd_set", channel=1, volts=12)
    assert ran and len(user.asked) == 1
    assert is_error and "cancelled by spd_all_off" in text
    assert fake.sp[1][0] == 0.0 and not srv._overrides


def test_a_yes_while_all_off_waits_behind_another_call(fake, monkeypatch):
    """The three as real concurrent tool calls: one holds the supply, spd_all_off
    waits for it, and the yes to an earlier question arrives meanwhile."""
    fake.sp[1] = [9.0, 0.2]
    arguments = {"channel": 1, "on": True}
    handed_out = question(arguments, "spd_output")
    connect = srv.connect
    busy, release, calls = threading.Event(), threading.Event(), []

    def slow_first(**kwargs):
        calls.append(None)
        if len(calls) == 1:
            busy.set()
            assert release.wait(10)
        return connect(**kwargs)

    monkeypatch.setattr(srv, "connect", slow_first)

    async def until(condition):
        deadline = time.monotonic() + 10
        while not condition():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)

    async def go():
        async with client(NEW, User()) as c:
            other = asyncio.create_task(c.call_tool("spd_status", {}))
            await until(busy.is_set)
            before = srv._epoch
            off = asyncio.create_task(c.call_tool("spd_all_off", {}))
            await until(lambda: srv._epoch != before)
            answer = asyncio.create_task(c.session.call_tool(
                "spd_output", arguments, input_responses={"approval": YES}, request_state=handed_out,
                allow_input_required=True))
            await until(lambda: not srv._pending)  # the answer has been read
            assert not off.done() and not answer.done()
            release.set()
            return await asyncio.gather(other, off, answer)

    other, off, answer = asyncio.run(go())
    assert not other.is_error and not off.is_error
    assert answer.is_error and "cancelled by spd_all_off" in answer.content[0].text
    assert not any(fake.out.values()) and not srv._overrides


# ---- the answer, the refusals ------------------------------------------------------

@BOTH
@pytest.mark.parametrize("allow", ["yes", "true", 1])
def test_only_a_json_true_allows(fake, version, allow):
    user = User(ElicitResult(action="accept", content={"allow": allow}))
    is_error, text = call(version, user, "spd_set", channel=1, volts=12)
    assert is_error and "could not be read" in text and unchanged(fake)


def test_the_form_the_client_sees():
    assert render_elicitation_schema(srv.Approval) == {
        "type": "object", "title": "Approval", "required": ["allow"],
        "properties": {"allow": {"type": "boolean", "title": "Allow",
                                 "description": "Allow going above this project's cap"}}}


@BOTH
def test_a_later_refusal_says_earlier_approvals_still_apply(fake, version):
    def change(n):
        if n == 1:
            fake.sp[1] = [9.0, 1.0]

    fake.sp[1] = [9.0, 0.2]
    user = User(True, ElicitResult(action="accept"))
    user.meanwhile = change
    is_error, text = call(version, user, "spd_output", channel=1, on=True)
    assert is_error and "nothing was changed on the supply (approvals already given still apply" in text
    assert srv._overrides == {"ch1_volts": 9.0} and not fake.out[1]


@BOTH
def test_the_fourth_yes_runs_the_action(fake, version):
    def change(n):
        if n < 4:
            fake.sp[1] = [9.0 + n, 0.2]

    fake.sp[1] = [9.0, 0.2]
    user = User(True, True, True, True)
    user.meanwhile = change
    is_error, text = call(version, user, "spd_output", channel=1, on=True)
    assert not is_error, text
    assert len(user.asked) == 4 and fake.out[1]


@BOTH
def test_ch3(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH3_ENABLED", "0")
    assert call(version, User("decline"), "spd_output", channel=3, on=True)[0] and unchanged(fake)
    is_error, text = call(version, None, "spd_output", channel=3, on=True)
    assert is_error and "In the way: SPD3303X_CH3_ENABLED." in text and unchanged(fake)
    assert not call(version, User(True), "spd_output", channel=3, on=True)[0]
    assert fake.out[3] and not srv._overrides


def needs(name, value):
    return f"SPD3303X_{name} (this request needs at least {value})"


@pytest.mark.parametrize("env, raises, names", [
    ({}, {"ch1_volts": 12, "ch1_amps": 1}, f"{needs('MAX_VOLTS', '12 V')}, {needs('MAX_AMPS', '1 A')}"),
    ({"SPD3303X_CH2_MAX_VOLTS": "3"}, {"ch2_volts": 12}, needs("CH2_MAX_VOLTS", "12 V")),
    ({"SPD3303X_MAX_OCP": "1"}, {"ch1_ocp": 2, "ch2_ocp": 2}, "SPD3303X_MAX_OCP"),
    ({"SPD3303X_CH1_MAX_OCP": "1"}, {"ch1_ocp": 2}, "SPD3303X_CH1_MAX_OCP"),
    ({}, {"series_total": 12}, needs("MAX_VOLTS", "12 V")),
    ({}, {"ch1_volts": 12, "ch2_volts": 12, "series_total": 24}, needs("MAX_VOLTS", "24 V")),
    ({}, {"series_total": 40}, needs("MAX_VOLTS", "32 V")),  # at the hardware maximum the total is unbounded
    ({"SPD3303X_CH2_MAX_AMPS": "0.2"}, {"parallel_total": 0.4}, needs("CH2_MAX_AMPS", "0.4 A")),
    # a channel with room is not in the way
    ({"SPD3303X_MAX_VOLTS": None, "SPD3303X_CH1_MAX_VOLTS": "5"},
     {"ch1_volts": 12, "ch2_volts": 12, "series_total": 24}, needs("CH1_MAX_VOLTS", "24 V")),
    ({"SPD3303X_CH1_MAX_OCP": "1", "SPD3303X_CH2_MAX_OCP": "3"}, {"ch1_ocp": 2, "ch2_ocp": 2},
     "SPD3303X_CH1_MAX_OCP"),
])
def test_settings_named_in_the_refusal(fake, monkeypatch, env, raises, names):
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key)
        else:
            monkeypatch.setenv(key, value)
    assert srv._settings_in_the_way(raises) == names


@BOTH
def test_refusal_for_a_required_ocp_points_at_spd_ocp(fake, monkeypatch, version):
    monkeypatch.setenv("SPD3303X_CH1_MAX_OCP", "1")
    fake.sp[1] = [3.0, 0.1]
    is_error, text = call(version, None, "spd_output", channel=1, on=True)
    assert is_error and "set OCP at or below the required level with spd_ocp and ask again" in text
    assert "loosening the requirement is the user's decision" in text and unchanged(fake)


@pytest.mark.parametrize("method, data", [("resources/read", {"reason": "invalid_request_state"}),
                                          ("tools/call", {"reason": "something else"}),
                                          ("tools/call", None)])
def test_middleware_only_rewrites_a_rejected_state_on_a_tool_call(method, data):
    async def call_next(ctx):
        raise MCPError(code=-32602, message="no", data=data)

    with pytest.raises(MCPError):
        asyncio.run(srv._explain_rejected_state(type("C", (), {"method": method})(), call_next))


def test_url_only_client_is_refused(fake, monkeypatch):
    build = ClientSession._build_capabilities

    def url_only(self, *args, **kwargs):
        caps = build(self, *args, **kwargs)
        return caps.model_copy(update={"elicitation": ElicitationCapability(url=UrlElicitationCapability())})

    monkeypatch.setattr(ClientSession, "_build_capabilities", url_only)
    user = User()
    is_error, text = call(NEW, user, "spd_set", channel=1, volts=12)
    assert is_error and "did not declare form elicitation" in text
    assert not user.asked and unchanged(fake) and not srv._pending


# ---- several questions and answers -------------------------------------------------

def test_concurrent_answers_to_one_question(fake):
    handed_out = question()

    async def go():
        async with client(NEW, User()) as c:
            return await asyncio.gather(*[
                c.session.call_tool("spd_set", SET, input_responses={"approval": YES},
                                    request_state=handed_out, allow_input_required=True) for _ in range(10)])

    assert [r.is_error for r in asyncio.run(go())].count(False) == 1
    assert writes(fake) == ["CH1:VOLT 12.000"]


def test_two_open_questions_are_answered_separately(fake):
    other = {"channel": 2, "volts": 11.0}
    first, second = question(), question(other)
    [(is_error, _)] = retry(first, {"approval": ElicitResult(action="decline")})
    assert is_error and unchanged(fake)
    [(is_error, text)] = retry(second, {"approval": YES}, arguments=other)
    assert not is_error, text
    assert srv._overrides == {"ch2_volts": 11.0} and fake.sp[1][0] == 0.0
    # a yes replayed after the decline
    [(is_error, text)] = retry(first, {"approval": YES})
    assert is_error and "nothing was changed on the supply" in text and fake.sp[1][0] == 0.0


def test_old_questions_are_forgotten(fake):
    srv._pending["old"] = time.monotonic() - srv.APPROVAL_TTL_S - 1
    question()
    question()
    assert "old" not in srv._pending and len(srv._pending) == 2


def test_the_time_limit_is_ours():
    boundary = next(m for m in srv.mcp.middleware if type(m).__name__ == "RequestStateBoundary")
    assert boundary._security.ttl == srv.APPROVAL_TTL_S == 3600
