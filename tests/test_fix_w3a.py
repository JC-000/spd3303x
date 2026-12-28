"""Stopping and ordering in the MCP server: a soft start stops on cancel,
disconnect, shutdown or spd_all_off; a switch-on does not run after an
overlapping spd_all_off; unknown tool arguments are refused. Real time, against
the simulated supply."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp.client import Client
from mcp.client._memory import InMemoryTransport
from mcp.types import ElicitResult

import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X

from test_ramp import LoadFake

OLD, NEW = "2025-11-25", "2026-07-28"
BOTH = pytest.mark.parametrize("version", [OLD, NEW])
RAMP = {"channel": 1, "volts": 12, "amps": 0.1, "seconds": 8}
RAMPS = pytest.mark.parametrize("ramp", [RAMP, {**RAMP, "steps": 2}], ids=["8 steps", "2 steps"])


@pytest.fixture(autouse=True)
def _server_state():
    def reset():
        srv._stopping.clear()
        srv._clear_overrides()
        srv._pending.clear()

    reset()
    yield
    reset()


@pytest.fixture
def fake(monkeypatch):
    fake = LoadFake()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "15")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "1")
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    return fake


@asynccontextmanager
async def client(version, user=None):
    mode = "legacy" if version == OLD else version
    async with Client(InMemoryTransport(srv.mcp), mode=mode, elicitation_callback=user) as c:
        assert c.protocol_version == version
        yield c


def writes(fake):
    return [line for line in fake.sent if "?" not in line]


async def cancel(task):
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def until(condition, within=2.0):
    end = time.monotonic() + within
    while not condition():
        assert time.monotonic() < end, "timed out"
        await asyncio.sleep(0.02)


async def released():
    """Wait for the call that holds the supply to let it go."""
    assert await asyncio.to_thread(srv._lock.acquire, True, 3)
    srv._lock.release()


# ---- A1: cancel ---------------------------------------------------------

@BOTH
@pytest.mark.parametrize("ramp, after", [(RAMP, 2.5), ({**RAMP, "steps": 2}, 1.0)], ids=["8 steps", "2 steps"])
def test_cancel_stops_a_ramp(fake, version, ramp, after):
    async def go():
        async with client(version) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", ramp))
            await asyncio.sleep(after)
            assert fake.out[1]
            sent = len(fake.sent)
            await cancel(task)
            await until(lambda: not fake.out[1])
            await released()
            assert not [w for w in fake.sent[sent:] if w.startswith("CH1:VOLT ") and "?" not in w]
            assert not (await c.call_tool("spd_status", {})).is_error

    asyncio.run(go())


@BOTH
def test_cancel_while_queued_runs_nothing(fake, version):
    fake.sp[1] = [5.0, 0.1]

    async def go():
        async with client(version) as c:
            srv._lock.acquire()
            try:
                task = asyncio.create_task(c.call_tool("spd_output", {"channel": 1, "on": True}))
                await asyncio.sleep(0.3)
                await cancel(task)
                await asyncio.sleep(0.3)
            finally:
                srv._lock.release()
            await asyncio.sleep(0.3)
            await released()

    asyncio.run(go())
    assert not fake.out[1] and not writes(fake)


@pytest.mark.parametrize("cancellable", [True, False])
def test_run_of_a_cancelled_call(fake, cancellable):
    """A switch-off (cancellable=False) still runs; anything else does not."""
    ran = []

    def action(psu):
        ran.append(True)
        return {}

    async def go():
        srv._lock.acquire()
        held = True
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(partial(anyio.to_thread.run_sync, srv._run, action, None, None, cancellable))
                await anyio.sleep(0.2)
                tg.cancel_scope.cancel()
                srv._lock.release()
                held = False
        finally:
            if held:
                srv._lock.release()

    anyio.run(go)
    assert bool(ran) is not cancellable


@BOTH
@pytest.mark.parametrize("tool", ["spd_output", "spd_timer"])
def test_cancelled_switch_off_still_runs(fake, version, tool):
    fake.out[1] = True

    async def go():
        async with client(version) as c:
            srv._lock.acquire()
            try:
                task = asyncio.create_task(c.call_tool(tool, {"channel": 1, "on": False}))
                await asyncio.sleep(0.3)
                await cancel(task)
                await asyncio.sleep(0.3)
            finally:
                srv._lock.release()
            await until(lambda: not fake.out[1])
            await released()

    asyncio.run(go())


# ---- A1: shutting down --------------------------------------------------

def test_stopping_refuses_new_work_but_still_switches_off(fake):
    fake.out[1] = True
    srv._stopping.set()

    async def go():
        async with client(OLD) as c:
            r = await c.call_tool("spd_set", {"channel": 1, "volts": 3})
            assert r.is_error and "shutting down" in r.content[0].text and not writes(fake)
            assert not (await c.call_tool("spd_output", {"channel": 1, "on": False})).is_error

    asyncio.run(go())
    assert not fake.out[1]


def test_stopping_stops_a_running_ramp(fake):
    async def go():
        async with client(OLD) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", RAMP))
            await asyncio.sleep(1.5)
            srv._stopping.set()
            r = await asyncio.wait_for(task, 2)
            assert r.is_error and "shutting down" in r.content[0].text

    asyncio.run(go())
    assert not fake.out[1]


def test_a_second_signal_during_the_first(monkeypatch):
    """It must not re-enter Event.set, whose lock is not reentrant."""
    sets, threads = [], []

    class Stopping:
        def set(self):
            sets.append(True)
            if len(sets) == 1:
                srv._stop(signal.SIGTERM, None)

        def clear(self):
            pass  # the autouse fixture's reset

    class Thread:
        def __init__(self, **_):
            threads.append(self)

        def start(self):
            pass  # never the real one: it ends the process

    monkeypatch.setattr(srv, "_stop_seen", False)
    monkeypatch.setattr(srv, "_stopping", Stopping())
    monkeypatch.setattr(srv, "threading", SimpleNamespace(Thread=Thread))
    srv._stop(signal.SIGTERM, None)
    assert len(sets) == 1 and len(threads) == 1


class Server:
    """tests/fake_mcp_server.py, spoken to in JSON-RPC over stdio."""

    def __init__(self, tmp_path):
        self.log = tmp_path / "writes.log"
        self.log.touch()
        env = {**os.environ, "SPD3303X_MAX_VOLTS": "15", "SPD3303X_MAX_AMPS": "1"}
        script = Path(__file__).with_name("fake_mcp_server.py")
        self.p = subprocess.Popen([sys.executable, "-B", str(script), str(self.log)], env=env, text=True,
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.id = 0
        self.request("initialize", protocolVersion=OLD, capabilities={},
                     clientInfo={"name": "test", "version": "1"})
        assert self.p.stdout.readline()
        self.send(method="notifications/initialized")

    def send(self, **message):
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self.p.stdin.flush()

    def request(self, method, **params):
        self.id += 1
        self.send(id=self.id, method=method, params=params)

    def lines(self):
        return self.log.read_text().splitlines()

    def wait_for(self, text, within=8):
        end = time.monotonic() + within
        while not any(line.startswith(text) for line in self.lines()):
            assert time.monotonic() < end and self.p.poll() is None, f"no {text!r} in the log"
            time.sleep(0.05)


@pytest.fixture
def server(tmp_path):
    s = Server(tmp_path)
    yield s
    s.p.kill()  # only this test's own child
    s.p.wait()


@pytest.mark.parametrize("how, status", [("eof", None), (signal.SIGTERM, 143), (signal.SIGINT, 130)],
                         ids=["stdin closed", "SIGTERM", "SIGINT"])
def test_the_server_going_away_stops_a_ramp(server, how, status):
    server.request("tools/call", name="spd_ramp", arguments=RAMP)
    server.wait_for("OUTP CH1,ON")
    time.sleep(2.5)
    if how == "eof":
        server.p.stdin.close()
    else:
        server.p.send_signal(how)
    code = server.p.wait(8)
    assert [line for line in server.lines() if line.startswith("OUTP ")][-1].startswith("OUTP CH1,OFF")
    assert status is None or code == status


def test_shutdown_leaves_an_earlier_output_on(server):
    server.request("tools/call", name="spd_set", arguments={"channel": 2, "volts": 3, "amps": 0.1})
    server.wait_for("CH2:VOLT ")
    server.request("tools/call", name="spd_output", arguments={"channel": 2, "on": True})
    server.wait_for("OUTP CH2,ON")
    server.request("tools/call", name="spd_ramp", arguments=RAMP)
    server.wait_for("OUTP CH1,ON")
    time.sleep(1.5)
    server.p.send_signal(signal.SIGTERM)
    assert server.p.wait(8) == 143
    assert server.lines()[-1].endswith("ch1=False ch2=True")
    assert not [line for line in server.lines() if line.startswith("OUTP CH2,OFF")]


# ---- A2: spd_all_off and a running ramp -----------------------------------

def assert_stopped_by_all_off(fake, reply):
    assert reply.is_error and "spd_all_off" in reply.content[0].text
    after = fake.sent[fake.sent.index("OUTP CH1,OFF"):]
    assert not [w for w in after if w.startswith("CH1:VOLT ") and "?" not in w]
    assert not fake.out[1]


@BOTH
@RAMPS
def test_all_off_stops_a_ramp(fake, version, ramp):
    async def go():
        async with client(version) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", ramp))
            await asyncio.sleep(2.5)
            start = time.monotonic()
            assert not (await c.call_tool("spd_all_off", {})).is_error
            assert time.monotonic() - start < 2
            assert_stopped_by_all_off(fake, await task)

    asyncio.run(go())


@BOTH
def test_two_all_offs_during_a_ramp_and_a_new_ramp_afterwards(fake, version):
    async def go():
        async with client(version) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", RAMP))
            await asyncio.sleep(1.5)
            offs = await asyncio.wait_for(asyncio.gather(c.call_tool("spd_all_off", {}),
                                                         c.call_tool("spd_all_off", {})), 3)
            assert not any(r.is_error for r in offs)
            assert_stopped_by_all_off(fake, await task)
            r = await c.call_tool("spd_ramp", {**RAMP, "seconds": 2})
            assert not r.is_error and fake.out[1] and fake.sp[1][0] == 12.0

    asyncio.run(go())


@BOTH
def test_all_off_just_as_a_ramp_starts(fake, version, monkeypatch):
    """spd_all_off between _run's epoch check and the ramp's first check."""
    real = anyio.from_thread.check_cancelled
    offs = []

    def all_off_first():
        if not offs:
            epoch = srv._epoch
            offs.append(threading.Thread(target=srv.spd_all_off))
            offs[0].start()
            while srv._epoch == epoch:  # it then waits for the supply
                time.sleep(0.01)
        real()

    monkeypatch.setattr(anyio.from_thread, "check_cancelled", all_off_first)

    async def go():
        async with client(version) as c:
            r = await c.call_tool("spd_ramp", {**RAMP, "seconds": 2})
            assert r.is_error and "spd_all_off" in r.content[0].text

    asyncio.run(go())
    offs[0].join(5)
    assert not fake.out[1] and not [w for w in writes(fake) if w.startswith("CH1:VOLT ")]


# ---- B9: a switch-on that overlapped spd_all_off --------------------------

@BOTH
@pytest.mark.parametrize("first", ["output", "all off"])
def test_no_switch_on_survives_an_overlapping_all_off(fake, version, first, monkeypatch):
    held, tried = srv._lock, [0]

    class Lock:  # counts the calls that have reached the lock
        def acquire(self, *a, **k):
            tried[0] += 1
            return held.acquire(*a, **k)

        def release(self):
            held.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *exc):
            self.release()

    monkeypatch.setattr(srv, "_lock", Lock())
    waiting = lambda: tried[0]

    async def go():
        async with client(version) as c:
            for _ in range(20):
                fake.sp[1], fake.out[1] = [5.0, 0.1], False
                calls = [("spd_output", {"channel": 1, "on": True}), ("spd_all_off", {})]
                if first == "all off":
                    calls.reverse()
                srv._lock.acquire()
                try:
                    tasks = []
                    for name, arguments in calls:
                        taken = waiting()
                        tasks.append(asyncio.create_task(c.call_tool(name, arguments)))
                        await until(lambda: waiting() > taken)
                finally:
                    srv._lock.release()
                await asyncio.gather(*tasks)
                assert not fake.out[1]
            # once spd_all_off has returned, a new request runs
            assert not (await c.call_tool("spd_set", {"channel": 1, "volts": 3})).is_error
            assert fake.sp[1][0] == 3.0

    asyncio.run(go())


# ---- A8: unknown arguments ------------------------------------------------

MISSPELLED = [("spd_output", {"channel": 1, "on": True, "expected_volts": 3.3}, "expected_volts"),
              ("spd_ramp", {**RAMP, "abort_amp": 0.01}, "abort_amp"),
              ("spd_set", {"channel": 1, "volts": 3, "amp": 0.1}, "amp")]


@BOTH
@pytest.mark.parametrize("tool, arguments, wrong", MISSPELLED, ids=[m[0] for m in MISSPELLED])
def test_unknown_arguments_are_refused(fake, version, tool, arguments, wrong):
    async def go():
        async with client(version) as c:
            r = await c.call_tool(tool, arguments)
            text = r.content[0].text
            assert r.is_error and tool in text and repr(wrong) in text
            assert "nothing was sent to the supply" in text and "channel" in text

    asyncio.run(go())
    assert not writes(fake)


@BOTH
def test_correct_calls_still_work_and_still_ask(fake, version):
    asked = []

    async def yes(context, params):
        asked.append(params.message)
        return ElicitResult(action="accept", content={"allow": True})

    async def go():
        async with client(version, yes) as c:
            assert not (await c.call_tool("spd_set", {"channel": 1, "volts": 3, "amps": 0.1})).is_error
            assert not asked
            assert not (await c.call_tool("spd_set", {"channel": 1, "volts": 20})).is_error

    asyncio.run(go())
    assert len(asked) == 1 and fake.sp[1] == [20.0, 0.1]


# ---- a switch-off request and a running ramp ------------------------------

OFF_TOOLS = pytest.mark.parametrize("tool", ["spd_output", "spd_timer"])


def off(c, tool="spd_output", channel=1):
    return c.call_tool(tool, {"channel": channel, "on": False})


@BOTH
@OFF_TOOLS
def test_a_switch_off_stops_a_running_ramp(fake, version, tool):
    async def go():
        async with client(version) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", RAMP))
            await asyncio.sleep(1.5)
            assert fake.out[1]
            epoch = srv._epoch
            r = await asyncio.wait_for(off(c, tool), 3)
            assert not r.is_error, r.content[0].text
            ramp = await task
            text = ramp.content[0].text
            assert ramp.is_error and "a switch-off request for CH1" in text and "switched off" in text
            assert srv._epoch == epoch  # open prompts stay
            # nothing stays set: the next ramp runs
            r = await c.call_tool("spd_ramp", {**RAMP, "seconds": 2})
            assert not r.is_error and fake.out[1] and fake.sp[1][0] == 12.0

    asyncio.run(go())


@pytest.mark.parametrize("channel", [2, 3])
def test_a_switch_off_of_another_channel_leaves_a_ramp_alone(fake, channel):
    async def go():
        async with client(OLD) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", {**RAMP, "seconds": 2}))
            await asyncio.sleep(0.5)
            await off(c, channel=channel)  # waits for the ramp, as before
            assert not (await task).is_error

    asyncio.run(go())
    assert fake.out[1] and fake.sp[1][0] == 12.0


@pytest.mark.parametrize("mode", ["1", "2"], ids=["series", "parallel"])
@pytest.mark.parametrize("tool", ["spd_output", "spd_timer"])
def test_a_switch_off_of_ch2_stops_a_coupled_ramp(fake, mode, tool):
    fake.write(f"OUTP:TRACK {mode}")

    async def go():
        async with client(OLD) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", {**RAMP, "volts": 6}))  # within the series cap
            await asyncio.sleep(1.5)
            assert fake.out[1]
            r = await asyncio.wait_for(off(c, tool, 2), 3)
            assert not r.is_error, r.content[0].text
            ramp = await task
            assert ramp.is_error and "a switch-off request for CH2" in ramp.content[0].text

    asyncio.run(go())
    assert not fake.out[1] and not fake.out[2]


def test_a_switch_off_stops_a_ramp_that_is_still_waiting(fake):
    async def go():
        async with client(OLD) as c:
            srv._lock.acquire()
            try:
                ramp = asyncio.create_task(c.call_tool("spd_ramp", RAMP))
                await asyncio.sleep(0.2)
                stop = asyncio.create_task(off(c))
                await asyncio.sleep(0.2)
            finally:
                srv._lock.release()
            assert not (await stop).is_error
            r = await asyncio.wait_for(ramp, 3)
            assert r.is_error and "a switch-off request for CH1" in r.content[0].text

    asyncio.run(go())
    assert not fake.out[1]


@BOTH
def test_a_switch_off_does_not_cancel_an_open_prompt(fake, version):
    async def go():
        answer = asyncio.Event()

        async def user(context, params):
            await answer.wait()
            return ElicitResult(action="accept", content={"allow": True})

        async with client(version, user) as c:
            task = asyncio.create_task(c.call_tool("spd_ramp", {**RAMP, "volts": 20, "seconds": 2}))
            await asyncio.sleep(0.4)
            assert not (await off(c)).is_error
            answer.set()
            r = await task
            assert not r.is_error, r.content[0].text

    asyncio.run(go())
    assert fake.out[1] and fake.sp[1][0] == 20.0


# ---- spd_recall and spd_tracking queued before spd_all_off ----------------

QUEUED = [("spd_recall", {"slot": 3}, "*RCL"), ("spd_tracking", {"mode": "series"}, "OUTP:TRACK")]


async def queued_before_all_off(c, tool, arguments):
    srv._lock.acquire()
    try:
        task = asyncio.create_task(c.call_tool(tool, arguments))
        await asyncio.sleep(0.2)
        stop = asyncio.create_task(c.call_tool("spd_all_off", {}))
        await asyncio.sleep(0.2)
    finally:
        srv._lock.release()
    assert not (await stop).is_error
    return await task


@BOTH
@pytest.mark.parametrize("tool, arguments, command", QUEUED, ids=[q[0] for q in QUEUED])
def test_a_queued_recall_or_tracking_does_not_run_after_all_off(fake, version, tool, arguments, command):
    async def go():
        async with client(version) as c:
            r = await queued_before_all_off(c, tool, arguments)
            assert r.is_error and "cancelled by spd_all_off" in r.content[0].text
            assert not [w for w in writes(fake) if w.startswith(command)]
            # a new request afterwards runs
            fake.sent.clear()
            assert not (await c.call_tool(tool, arguments)).is_error
            assert [w for w in writes(fake) if w.startswith(command)]

    asyncio.run(go())


@pytest.mark.parametrize("tool, arguments", [("spd_recall", {"slot": 3}), ("spd_tracking", {"mode": "series"})])
def test_recall_and_tracking_check_the_epoch_under_the_lock(fake, monkeypatch, tool, arguments):
    """The order forced: all-off's bump arrives while the call waits for the supply."""
    errors = []

    def call():
        try:
            getattr(srv, tool)(**arguments)
        except Exception as e:
            errors.append(str(e))

    srv._lock.acquire()
    try:
        thread = threading.Thread(target=call)
        thread.start()
        time.sleep(0.2)
        srv._cancel_questions()
    finally:
        srv._lock.release()
    thread.join(5)
    assert errors and "cancelled by spd_all_off" in errors[0]
    assert not writes(fake)


# ---- spd_all_off and the switch-offs with no worker thread to spare -------

@asynccontextmanager
async def no_spare_thread():
    """Every thread of AnyIO's default limiter taken by a blocked call."""
    release = threading.Event()
    limiter = anyio.to_thread.current_default_thread_limiter()
    async with anyio.create_task_group() as tg:
        for _ in range(int(limiter.total_tokens)):
            tg.start_soon(anyio.to_thread.run_sync, release.wait)
        await asyncio.sleep(0.2)
        assert not limiter.available_tokens
        try:
            yield
        finally:
            release.set()


@BOTH
@pytest.mark.parametrize("tool, arguments", [("spd_all_off", {}), ("spd_output", {"channel": 1, "on": False}),
                                             ("spd_timer", {"channel": 1, "on": False})],
                         ids=["all off", "output off", "timer off"])
def test_stopping_a_ramp_needs_no_default_worker_thread(fake, version, tool, arguments):
    async def go():
        async with client(version) as c:
            ramp = asyncio.create_task(c.call_tool("spd_ramp", RAMP))
            await asyncio.sleep(1.5)
            assert fake.out[1]
            async with no_spare_thread():
                r = await asyncio.wait_for(c.call_tool(tool, arguments), 3)
                assert not r.is_error, r.content[0].text
                assert (await asyncio.wait_for(ramp, 3)).is_error
                assert not fake.out[1]

    asyncio.run(go())


def test_all_off_is_read_over_stdio_with_many_slow_calls_running(server):
    """The SDK reads stdin in a worker thread of the default limiter too."""
    server.request("tools/call", name="spd_ramp", arguments=RAMP)
    server.wait_for("OUTP CH1,ON")
    for _ in range(45):  # more than the default 40 threads, each asleep for 6 s
        server.request("tools/call", name="spd_measure", arguments={"channel": 2, "count": 2, "interval_s": 6})
    time.sleep(1)
    server.request("tools/call", name="spd_all_off", arguments={})
    server.wait_for("OUTP CH1,OFF", within=3)
