"""The stop wait against a dropped LAN link, what is not an identity, what a
failed recall says, and exactly what a unit of unknown identity is sent. No
hardware: the LAN "supply" is a server on 127.0.0.1."""

import json
import os
import signal
import subprocess
import sys
import threading
import time

import pytest

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.transport as T
from siglent_spd3303x import cli
from siglent_spd3303x.supply import SupplyError

from test_auto_identity import (GOOD, OTHER, commands, drop_on, offs, quick, quick_timeout,  # noqa: F401
                                unit)
from test_auto_transport import SERIAL, Lan, lan, server, settings, tool, usb  # noqa: F401
from test_mcp_protocol import NEW, OLD, User

NOT_CONFIRMED = "identity could not be confirmed"


# ---- B1: a shutdown during a ramp on a dropped link ------------------------

SERVE = ("import siglent_spd3303x.transport as T\n"
         "T._backend = lambda: None\n"
         "T.list_usb = lambda: []\n"
         "from siglent_spd3303x.mcp_server import main\n"
         "main()")


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGHUP], ids=["SIGTERM", "SIGHUP"])
def test_a_signal_during_a_ramp_on_a_dropped_link_still_sends_off(lan, monkeypatch, how):
    """The real server process and the real reply timeout."""
    env = {**os.environ, "SPD3303X_HOST": lan.host, "SPD3303X_SERIAL": SERIAL,
           "SPD3303X_TRANSPORT": "lan", "SPD3303X_MAX_VOLTS": "15", "SPD3303X_MAX_AMPS": "1"}
    p = subprocess.Popen([sys.executable, "-B", "-c", SERVE], env=env, text=True, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    dropped = threading.Event()
    real = lan.supply.write

    def write(cmd):
        real(cmd)
        if cmd == "CH1:VOLT 2.000" and not dropped.is_set():
            dropped.set()
            lan.idn = None
            p.send_signal(how)
            raise OSError("gone")  # Lan.serve closes the connection

    monkeypatch.setattr(lan.supply, "write", write)

    def send(**message):
        p.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        p.stdin.flush()

    try:
        send(id=1, method="initialize", params={"protocolVersion": OLD, "capabilities": {},
                                                "clientInfo": {"name": "test", "version": "1"}})
        assert p.stdout.readline()
        send(method="notifications/initialized")
        send(id=2, method="tools/call", params={"name": "spd_ramp", "arguments": {
            "channel": 1, "volts": 4, "amps": 0.1, "seconds": 4, "steps": 4}})
        assert dropped.wait(20)
        assert p.wait(20) == 128 + how
    finally:
        p.kill()  # only this test's own child
        p.wait()
    end = time.monotonic() + 2
    while lan.supply.out[1] and time.monotonic() < end:
        time.sleep(0.05)
    assert "OUTP CH1,OFF" in lan.lines
    assert not lan.supply.out[1]


# ---- B2: what is not an identity -------------------------------------------

NOT_IDENTITIES = {
    "error-queue line": "-113,Undefined header,TIME:SET? CH1,9",
    "positive error": "+100,Command error,CH1:VOLT,1",
    "number first": "12,SPD3303X,UNIT-A,1.01",
    "decimal first": "0.000,0.000,0.000,0.000",
    "five fields": f"Siglent Technologies,SPD3303X,{SERIAL},1.01,9",
    "empty maker": f",SPD3303X,{SERIAL},1.01",
}


@pytest.mark.parametrize("line", NOT_IDENTITIES.values(), ids=NOT_IDENTITIES.keys())
def test_a_reply_that_is_no_identity_does_not_hold_back_a_switch_off(unit, line):
    unit.idn = f"{line}\n{GOOD}"  # late, ahead of the real reply
    with quick() as psu:
        result = psu.all_off()
    assert offs(unit) == ["OUTP CH1,OFF", "OUTP CH2,OFF", "OUTP CH3,OFF"]
    assert NOT_CONFIRMED in result["warning"]
    assert not unit.supply.out[1] and not unit.supply.out[2]


# ---- B3: what a failed recall says ------------------------------------------

def recall_failure(unit, monkeypatch, line, then_idn):
    unit.supply.out[1] = unit.supply.out[2] = False
    after = drop_on(unit, monkeypatch, line, then_idn)
    with quick() as psu, pytest.raises(SupplyError) as e:
        psu.recall(1)
    return str(e.value), after


def test_a_recall_switch_off_on_an_unconfirmed_unit_says_so(unit, monkeypatch):
    text, after = recall_failure(unit, monkeypatch, "*RCL 1", None)
    assert "CH1 and CH2 have been switched off (confirmed)" in text
    assert NOT_CONFIRMED in text and "OFF was sent all the same" in text
    assert "OUTP CH1,OFF" in after and "OUTP CH2,OFF" in after


def test_a_recall_clean_up_on_another_unit_says_nothing_was_sent(unit, monkeypatch):
    text, after = recall_failure(unit, monkeypatch, "*RCL 1", OTHER)
    assert set(after) == {"*OPC?", "*IDN?"}
    assert "nothing was sent" in text and "NOT sent to CH1 or CH2" in text and "wrong unit" in text
    assert "OFF was sent" not in text and "may not have got there" not in text


def test_a_recall_clean_up_that_got_one_off_out_does_not_say_nothing_was_sent(unit, monkeypatch):
    unit.supply.out[1] = unit.supply.out[2] = False
    real = unit.supply.write
    seen = []

    def write(cmd):
        real(cmd)
        if cmd in ("*RCL 1", "OUTP CH2,OFF") and cmd not in seen:
            seen.append(cmd)
            if cmd == "OUTP CH2,OFF":
                unit.idn = OTHER
            raise OSError("gone")

    monkeypatch.setattr(unit.supply, "write", write)
    with quick() as psu, pytest.raises(SupplyError) as e:
        psu.recall(1)
    text = str(e.value)
    assert "nothing was sent" not in text
    assert "OFF was NOT sent to CH1" in text and "OFF for CH2 was not acknowledged" in text
    assert "OFF was sent to CH1 and CH2" not in text


def test_a_recall_that_switched_an_output_on_carries_the_warning(unit, monkeypatch):
    unit.supply.out[1] = unit.supply.out[2] = False
    real = unit.supply.write
    done = []

    def write(cmd):
        real(cmd)
        if cmd == "SYST:STAT?" and "*RCL 1" in unit.lines and not done:
            done.append(True)
            unit.supply.out[1] = True  # the next read shows it
        if cmd == "*RCL 1":
            unit.supply.out[1] = True

    monkeypatch.setattr(unit.supply, "write", write)
    with quick() as psu:
        monkeypatch.setattr(psu, "all_off", lambda: {"warning": "THE-WARNING"})
        with pytest.raises(SupplyError, match="all outputs are now off; THE-WARNING"):
            psu.recall(1)


# ---- T1: an unconfirmed unit is sent OFF and the reads that confirm it -------

WRITES = {
    "set volts": lambda p: p.set_channel(1, 1),
    "set amps": lambda p: p.set_channel(1, amps=0.1),
    "on": lambda p: p.output(1, True),
    "ramp": lambda p: p.ramp(1, 4, 0.1, 4),
    "timer on": lambda p: p.timer(1, True),
    "timer set": lambda p: p.set_timer_step(1, 1, 1.0, 0.1, 5),
    "recall": lambda p: p.recall(1),
    "save": lambda p: p.save(1),
    "tracking": lambda p: p.set_tracking("series"),
    "ocp": lambda p: p.set_ocp(1, 1.0),
    "wave": lambda p: p.waveform_display(1, True),
    "select": lambda p: p.select(2),
    "lan": lambda p: p.set_lan(True),
    "raw": lambda p: p.write("CH1:VOLT 1.000"),
}


@pytest.mark.parametrize("after_off", [False, True], ids=["fresh", "after a switch-off"])
@pytest.mark.parametrize("call", WRITES.values(), ids=WRITES.keys())
def test_no_write_reaches_an_unconfirmed_unit(unit, call, after_off):
    unit.idn = None
    unit.supply.out[1] = unit.supply.out[2] = False
    with quick() as psu:
        if after_off:
            psu.output(1, False)
        unit.lines.clear()
        with pytest.raises((T.TransportError, SupplyError)):
            call(psu)
    assert commands(unit) == []


NOT_EXEMPT = ["CH1:VOLT 12.000", "CH1:CURR 1.000", "OUTP CH1,ON", "OUTP CH3,ON", "TIME CH1,ON",
              "TIME:SET CH1,1,1.000,0.100,5", "*RCL 1", "*SAV 1", "OUTP:TRACK 1", "CH1:OCP 1.000",
              "OUTP:WAVE CH1,ON", "INST CH1", "DHCP ON", "IPaddr 192.0.2.5", "CH1:VOLT?", "INST?", "*RST",
              "OUTP CH1,OFF;OUTP CH1,ON", "TIME CH1,OFF;TIME CH1,ON", "OUTP CH1,OFF\nOUTP CH1,ON"]


@pytest.mark.parametrize("line", NOT_EXEMPT)
def test_a_switch_off_session_lets_nothing_else_through(unit, line):
    unit.idn = None
    with quick() as psu, psu.transport.switching_off():
        with pytest.raises(T.TransportError, match=NOT_CONFIRMED):
            psu.transport.write(line)
        psu.transport.write("OUTP CH1,OFF")
        with pytest.raises(T.TransportError, match=NOT_CONFIRMED):
            psu.transport.write(line)
    assert commands(unit) == ["OUTP CH1,OFF"]


def test_a_raw_off_is_confirmed_on_an_unconfirmed_unit(unit):
    unit.idn = None
    with quick() as psu:
        psu.write("OUTP CH1,OFF")
    assert unit.lines == ["*OPC?", "*IDN?", "*OPC?", "OUTP CH1,OFF", "*OPC?"]


@pytest.mark.parametrize("line, status", [("CH1:VOLT 1.000", 1), ("OUTP CH1,ON", 1), ("*RCL 1", 1),
                                          ("OUTP CH1,OFF;OUTP CH1,ON", 1), ("OUTP CH1,OFF", 0)])
def test_cli_raw_on_an_unconfirmed_unit(unit, capsys, line, status):
    unit.idn = None
    assert cli.main(["raw", line]) == status
    assert commands(unit) == ([] if status else [line])


def test_an_mcp_set_with_an_approval_reads_nothing_from_an_unconfirmed_unit(server):
    assert not tool(NEW, "spd_set", User(True), channel=1, volts=12)[0]
    server.idn = None
    server.lines.clear()
    assert tool(NEW, "spd_set", channel=1, volts=1)[0]
    assert commands(server) == []


def ignore(unit, monkeypatch, line, close=False):
    """The unit does not carry `line` out; with `close` it drops the connection."""
    real = unit.supply.write

    def write(cmd):
        if cmd != line:
            real(cmd)
        elif close:
            raise OSError("gone")

    monkeypatch.setattr(unit.supply, "write", write)


@pytest.mark.parametrize("call, line, close", [
    (lambda p: p.all_off(), "OUTP CH1,OFF", False),
    (lambda p: p.output(1, False), "OUTP CH1,OFF", False),
    (lambda p: p.output(3, False), "OUTP CH3,OFF", True),
], ids=["all off", "output 1", "output 3"])
def test_a_failed_switch_off_still_says_the_identity_was_not_confirmed(unit, monkeypatch, call, line, close):
    unit.idn = None
    ignore(unit, monkeypatch, line, close)
    with quick() as psu:
        psu.confirm_s = 0.2
        with pytest.raises(SupplyError, match="OFF was sent all the same"):
            call(psu)


def test_another_unit_found_by_the_read_back_is_named(unit, monkeypatch):
    drop_on(unit, monkeypatch, "SYST:STAT?", OTHER)
    with quick() as psu:
        psu.confirm_s = 0.5
        state, text = psu._off_and_confirm(1)
    assert state == "unconfirmed" and "wrong unit" in text


def test_a_confirmed_identity_forgets_the_earlier_silence(unit):
    """Or the next reconnect's switch-off would not ask again."""
    unit.idn = None
    with quick() as psu:
        psu.output(1, False)
        unit.idn = GOOD
        psu.status()
        psu.transport._drop()
        unit.idn = OTHER
        unit.lines.clear()
        with pytest.raises(SupplyError, match="wrong unit"):
            psu.output(1, False)
    assert offs(unit) == []


def test_an_identity_not_yet_asked_is_not_called_unknown(unit):
    with quick() as psu:
        assert not psu.transport.identity_unknown


def test_an_interrupted_identity_check_drops_the_connection(unit, monkeypatch):
    with quick() as psu:
        real = psu.transport.read

        def interrupted(*args):
            monkeypatch.setattr(psu.transport, "read", real)
            raise KeyboardInterrupt

        monkeypatch.setattr(psu.transport, "read", interrupted)
        with pytest.raises(KeyboardInterrupt):
            psu.status()
        assert psu.status().tracking == "independent"
    assert unit.connections == 2


def test_the_model_may_be_in_lower_case(unit):
    unit.idn = f"Siglent Technologies,spd3303x,{SERIAL},1.01"
    with quick() as psu:
        psu.status()


def test_the_arguments_are_stripped_and_checked(settings):
    assert T.choose_link(host=" 192.0.2.1 ")[1] == "192.0.2.1"
    assert T.choose_link(serial=f" {SERIAL} ")[2] == SERIAL
    with pytest.raises(T.SettingsError, match="bad port"):
        T.choose_link(host="192.0.2.1:99999")
    with pytest.raises(T.SettingsError, match="whitespace"):
        T.choose_link(serial="UNIT A")
