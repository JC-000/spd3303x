"""The packages together: cancel, spd_all_off and switch-offs against the real
soft start over both protocol versions, and interrupted CLI commands. Real
time, against the simulated supply."""

import asyncio
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

import siglent_spd3303x.cli as cli
import siglent_spd3303x.mcp_server as srv
from siglent_spd3303x.supply import SPD3303X

from test_fix_w3a import BOTH, RAMP, _server_state, cancel, client, released, until  # noqa: F401
from test_fix_w4 import cl, handlers  # noqa: F401
from test_ramp import LoadFake


class Fake(LoadFake):
    """Notes each output's state at every command; can start ignoring OFF."""

    def __init__(self):
        super().__init__()
        self.ignore_off = False

    def write(self, line):
        if self.ignore_off and re.fullmatch(r"(OUTP|TIME) CH[123],OFF", line):
            self.sent.append(line)
            return
        super().write(line)


@pytest.fixture
def fake(monkeypatch):
    fake = Fake()
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "15")
    monkeypatch.setenv("SPD3303X_MAX_AMPS", "1")
    for name in ("SPD3303X_MAX_OCP", "SPD3303X_CH1_MAX_OCP", "SPD3303X_CH2_MAX_OCP"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(srv, "connect", lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2))
    return fake


async def timed(awaitable, within):
    start = time.monotonic()
    result = await asyncio.wait_for(awaitable, within + 5)
    took = time.monotonic() - start
    assert took < within, f"took {took:.2f} s"
    return result


async def mid_ramp(c, fake, ramp=RAMP, after=2.5):
    task = asyncio.create_task(c.call_tool("spd_ramp", ramp))
    await asyncio.sleep(after)
    assert not task.done() and fake.out[1], task.done() and task.result().content[0].text
    return task


def assert_no_voltage_after_off(fake):
    after = fake.sent[fake.sent.index("OUTP CH1,OFF") + 1:]
    assert not [line for line in after if line.startswith("CH1:VOLT ")]


@BOTH
def test_all_off_stops_a_ramp(fake, version):
    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake)
            off = await timed(c.call_tool("spd_all_off", {}), 2)
            assert not off.is_error, off.content[0].text
            r = await asyncio.wait_for(task, 2)
            text = r.content[0].text
            assert r.is_error, text
            assert "spd_all_off" in text and "has been switched off (confirmed)" in text, text

    asyncio.run(go())
    assert not fake.out[1]
    assert_no_voltage_after_off(fake)


@BOTH
def test_cancel_switches_the_ramp_off(fake, version):
    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake)
            await cancel(task)
            await until(lambda: not fake.out[1], within=2)
            await released()
            status = await c.call_tool("spd_status", {})
            assert not status.is_error, status.content[0].text

    asyncio.run(go())
    assert not fake.out[1]
    assert_no_voltage_after_off(fake)


@BOTH
def test_off_that_is_ignored_is_reported_by_both(fake, version):
    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake)
            fake.ignore_off = True
            off = await c.call_tool("spd_all_off", {})
            r = await asyncio.wait_for(task, 5)
            assert r.is_error and "STILL READS ON" in r.content[0].text, r.content[0].text
            assert off.is_error, off.content[0].text

    asyncio.run(go())
    assert fake.out[1]


@BOTH
def test_all_off_stops_a_series_ramp(fake, version, monkeypatch):
    fake.track = 1
    monkeypatch.setenv("SPD3303X_MAX_VOLTS", "24")  # 12 V a channel is 24 V across the pair

    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake)
            assert fake.out[2]
            off = await timed(c.call_tool("spd_all_off", {}), 2)
            assert not off.is_error, off.content[0].text
            r = await asyncio.wait_for(task, 2)
            text = r.content[0].text
            # the driver's wording names CH1 alone; "off" means both channels read off
            assert r.is_error and "CH1 has been switched off (confirmed)" in text, text

    asyncio.run(go())
    assert not fake.out[1] and not fake.out[2]
    assert_no_voltage_after_off(fake)


@BOTH
def test_all_off_does_not_wait_for_a_long_step(fake, version):
    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake, {**RAMP, "steps": 2}, after=1.0)
            off = await timed(c.call_tool("spd_all_off", {}), 2)
            assert not off.is_error, off.content[0].text
            assert (await asyncio.wait_for(task, 2)).is_error

    asyncio.run(go())
    assert not fake.out[1]
    assert_no_voltage_after_off(fake)


TIMER_CLI = '''\
"""`timer 1 on` on the fake, with one status reply 3 s late after TIME ON."""
import runpy
import sys
import time

from test_ramp import LoadFake

log, fake_cli = sys.argv[1:3]
write = LoadFake.write


def slow_write(self, line):
    self.steps[1][0] = [5.0, 0.1, 100]
    if line == "SYST:STAT?" and "TIME CH1,ON" in self.sent and not getattr(self, "stalled", False):
        self.stalled = True
        with open(log, "a") as f:
            f.write("stalled\\n")
        time.sleep(3)
    write(self, line)
    if "?" not in line:
        with open(log, "a") as f:
            f.write(f"{line} | ch1={self.out[1]} timer={self.timer[1]}\\n")


LoadFake.write = slow_write
sys.argv = [fake_cli, log, "timer", "1", "on"]
runpy.run_path(fake_cli, run_name="__main__")
'''


def test_sigterm_during_timer_on_switches_off(tmp_path):
    tests = Path(__file__).parent
    script, log = tmp_path / "timer_cli.py", tmp_path / "log"
    script.write_text(TIMER_CLI)
    log.write_text("")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": str(tests)}
    p = subprocess.Popen([sys.executable, str(script), str(log), str(tests / "fake_cli.py")],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
    try:
        deadline = time.monotonic() + 10
        while "stalled" not in log.read_text():
            assert p.poll() is None, p.communicate()[1]
            assert time.monotonic() < deadline
            time.sleep(0.02)
        assert "TIME CH1,ON | ch1=True timer=True" in log.read_text()
        p.send_signal(signal.SIGTERM)
        err = p.communicate(timeout=20)[1]
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    assert p.returncode == 130, err
    states = [line for line in log.read_text().splitlines() if " | " in line]
    assert states[-1].endswith("ch1=False timer=False"), log.read_text()


@BOTH
def test_switch_off_mid_ramp(fake, version):
    async def go():
        async with client(version) as c:
            task = await mid_ramp(c, fake)
            start = time.monotonic()
            off = await timed(c.call_tool("spd_output", {"channel": 1, "on": False}), 3)
            r = await asyncio.wait_for(task, 3)
            assert time.monotonic() - start < 3
            assert not off.is_error, off.content[0].text
            assert r.is_error, r.content[0].text

    asyncio.run(go())
    assert not fake.out[1]
    assert_no_voltage_after_off(fake)


def test_cli_on_interrupted_in_its_last_read_back(cl, handlers):  # noqa: F811
    cl.sp[1] = [5.0, 0.1]
    assert cli.main(["on", "1"]) == 0
    total = len(cl.sent)
    assert cl.sent[-1].endswith("?") and "OUTP CH1,ON" in cl.sent
    cl.sent.clear()
    cl.out[1] = False
    write = cl.write
    fired = []

    def signalling_write(line):
        write(line)
        if not fired and len(cl.sent) == total:
            fired.append(line)
            signal.raise_signal(signal.SIGINT)

    cl.write = signalling_write
    assert cli.main(["on", "1"]) == 130
    assert fired and cl.sent.index("OUTP CH1,ON") < cl.sent.index("OUTP CH1,OFF")
    assert not cl.out[1]
