"""The identity check after a reconnect, switch-offs when the identity cannot
be confirmed, and the connection settings' validation. No hardware: the LAN
"supply" is a server on 127.0.0.1, USB is faked."""

import asyncio
import threading

import pytest

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.transport as T
from siglent_spd3303x import cli
from siglent_spd3303x.supply import SPD3303X, SupplyError, connect

from test_auto_transport import (SERIAL, FakeUsb, Lan, assert_lock_free, lan, no_usb_listing,  # noqa: F401
                                 server, settings, tool, usb)
from test_fix_w4 import Dev, usbdev  # noqa: F401 (fixture)
from test_mcp_protocol import NEW, User

GOOD = f"Siglent Technologies,SPD3303X,{SERIAL},1.01 V6.3"
OTHER = "Siglent Technologies,SPD3303X,UNIT-B,1.01 V6.3"
UNUSABLE = {
    "silent": None,
    "truncated": "Siglent Technologies,SPD3303X",
    "cut in the serial": "Siglent Technologies,SPD3303X,UNI",
    "stale line first": "12.000\n" + GOOD,
    "empty serial": "Siglent Technologies,SPD3303X,,1.01",
    "noise": "hello",
}
unusable = pytest.mark.parametrize("idn", UNUSABLE.values(), ids=UNUSABLE.keys())


@pytest.fixture(autouse=True)
def quick_timeout(monkeypatch):
    monkeypatch.setattr(T.TcpTransport.__init__, "__defaults__", (T.SCPI_PORT, 0.3, 10.0))


@pytest.fixture
def unit(lan, settings):
    """The simulated supply on the LAN, configured, with CH1 and CH2 on."""
    settings(serial=SERIAL, host=lan.host, transport="lan")
    lan.supply.out[1] = lan.supply.out[2] = True
    return lan


def quick():
    psu = connect()
    psu.settle_s = 0
    return psu


def offs(lan):
    return [x for x in lan.lines if x.endswith(",OFF")]


def commands(lan):
    """What the unit was sent besides the connection and identity checks."""
    return [x for x in lan.lines if x not in ("*OPC?", "*IDN?")]


def drop_on(lan, monkeypatch, line, then_idn):
    """When `line` arrives it is carried out, the connection is closed, and
    *IDN? answers `then_idn` from then on. Returns the lines received after."""
    after: list[str] = []
    dropped = threading.Event()
    real = lan.supply.write

    def write(cmd):
        real(cmd)
        if cmd == line and not dropped.is_set():
            dropped.set()
            lan.idn = then_idn
            raise OSError("gone")  # Lan.serve closes the connection

    monkeypatch.setattr(lan.supply, "write", write)

    class Lines(list):
        def append(self, x):
            if dropped.is_set():
                after.append(x)
            super().append(x)

    lan.lines = Lines(lan.lines)
    return after


# ---- A1: identity after a reconnect ----------------------------------------

def test_another_unit_after_a_reconnect_gets_nothing(unit, monkeypatch):
    unit.supply.out[1] = unit.supply.out[2] = False
    after = drop_on(unit, monkeypatch, "CH1:VOLT 1.000", OTHER)
    with quick() as psu:
        with pytest.raises(SupplyError):
            psu.set_channel(1, 1, 0.1)
        with pytest.raises(T.WrongUnit, match="UNIT-B"):
            psu.set_channel(1, 2, 0.2)
        with pytest.raises(T.WrongUnit):
            psu.output(1, True)
    assert set(after) == {"*OPC?", "*IDN?"}


def test_an_unconfirmed_unit_after_a_reconnect_is_only_switched_off(unit, monkeypatch):
    unit.supply.out[1] = unit.supply.out[2] = False
    after = drop_on(unit, monkeypatch, "CH1:VOLT 1.000", None)
    with quick() as psu:
        with pytest.raises(SupplyError):
            psu.set_channel(1, 1, 0.1)
        with pytest.raises(T.TransportError, match="identity"):
            psu.set_channel(1, 2, 0.2)
        assert set(after) == {"*OPC?", "*IDN?"}
        psu.output(1, False)
    assert [x for x in after if x.endswith(",OFF")] == ["OUTP CH1,OFF"]
    assert "CH1:VOLT 2.000" not in after


def test_the_same_unit_after_a_reconnect_is_confirmed_again(unit, monkeypatch):
    after = drop_on(unit, monkeypatch, "CH1:VOLT 1.000", GOOD)
    unit.supply.out[1] = unit.supply.out[2] = False
    with quick() as psu:
        with pytest.raises(SupplyError):
            psu.set_channel(1, 1, 0.1)
        psu.set_channel(1, 2, 0.2)
    assert after[:2] == ["*OPC?", "*IDN?"] and after.count("*IDN?") == 1
    assert unit.supply.sp[1][0] == 2


@pytest.mark.parametrize("idn", [None, GOOD], ids=["silent", "good"])
def test_the_cleanup_off_after_a_lost_switch_on_is_sent(unit, monkeypatch, idn):
    unit.supply.out[1] = unit.supply.out[2] = False
    after = drop_on(unit, monkeypatch, "OUTP CH1,ON", idn)
    with quick() as psu, pytest.raises(SupplyError, match=r"switched off \(confirmed\)") as e:
        psu.output(1, True)
    assert not unit.supply.out[1]
    assert after.count("*IDN?") == 1
    assert ("identity could not be confirmed" in str(e.value)) == (idn is None)


def test_the_cleanup_off_is_not_sent_to_another_unit(unit, monkeypatch):
    unit.supply.out[1] = unit.supply.out[2] = False
    after = drop_on(unit, monkeypatch, "OUTP CH1,ON", OTHER)
    with quick() as psu, pytest.raises(SupplyError) as e:
        psu.output(1, True)
    assert set(after) == {"*OPC?", "*IDN?"}
    assert "OFF was NOT sent" in str(e.value) and "wrong unit" in str(e.value)


# ---- B1: switch-offs with an unconfirmed identity ---------------------------

OFF_CALLS = {
    "output 1": (lambda p: p.output(1, False), ["OUTP CH1,OFF"]),
    "output 3": (lambda p: p.output(3, False), ["OUTP CH3,OFF"]),
    "timer": (lambda p: p.timer(1, False), ["TIME CH1,OFF", "OUTP CH1,OFF"]),
    "all off": (lambda p: p.all_off(), ["OUTP CH1,OFF", "OUTP CH2,OFF", "OUTP CH3,OFF"]),
}


@unusable
@pytest.mark.parametrize("call, sent", OFF_CALLS.values(), ids=OFF_CALLS.keys())
def test_a_switch_off_is_sent_to_an_unconfirmed_unit(unit, idn, call, sent):
    unit.idn = idn
    with quick() as psu:
        result = call(psu)
    assert offs(unit) == sent
    assert "identity could not be confirmed" in str(result)
    assert unit.lines.count("*IDN?") == 1  # asked once, not before every command
    assert set(commands(unit)) <= set(sent) | {"SYST:STAT?"}


@pytest.mark.parametrize("call", [
    lambda p: p.status(), lambda p: p.output(1, True), lambda p: p.output(3, True),
    lambda p: p.set_channel(1, 1), lambda p: p.timer(1, True), lambda p: p.set_tracking("series"),
    lambda p: p.query("CH1:VOLT?"),
], ids=["status", "on", "on 3", "set", "timer on", "tracking", "query"])
@unusable
def test_nothing_else_is_done_with_an_unconfirmed_unit(unit, idn, call):
    unit.idn = idn
    unit.supply.out[1] = unit.supply.out[2] = False
    with quick() as psu, pytest.raises((T.TransportError, SupplyError), match="identity could not be confirmed"):
        call(psu)
    assert not [x for x in commands(unit) if not x.endswith(",OFF")]
    assert not any(x.endswith(",ON") for x in unit.lines)


def test_ch3_on_that_was_never_sent_is_not_reported_as_maybe_on(unit):
    unit.idn = OTHER
    with quick() as psu, pytest.raises(SupplyError, match="was not sent") as e:
        psu.output(3, True)
    assert "may be on" not in str(e.value)


@pytest.mark.parametrize("approval", [False, True], ids=["cap", "approval"])
@pytest.mark.parametrize("name, arguments", [
    ("spd_all_off", {}), ("spd_output", {"channel": 1, "on": False}), ("spd_timer", {"channel": 1, "on": False}),
])
def test_an_mcp_switch_off_with_a_silent_idn(server, name, arguments, approval):
    if approval:
        assert not tool(NEW, "spd_set", User(True), channel=1, volts=12)[0]
    server.supply.out[1] = True
    server.idn = None
    server.lines.clear()
    failed, text = tool(NEW, name, **arguments)
    assert not failed, text
    assert "identity could not be confirmed" in text
    assert not server.supply.out[1]
    assert server.lines.count("*IDN?") == 1
    first_off = next(i for i, x in enumerate(server.lines) if x.endswith(",OFF"))
    assert server.lines[:first_off].count("*IDN?") == 1


# ---- B2: unknown is not latched ---------------------------------------------

@unusable
def test_an_unconfirmed_identity_is_asked_again(unit, idn):
    unit.idn = idn
    with quick() as psu:
        with pytest.raises(T.TransportError, match="identity could not be confirmed"):
            psu.status()
        unit.idn = GOOD
        psu.status()
    assert unit.lines.count("*IDN?") == 2


def test_a_late_identity_reply_is_not_read_as_another(unit):
    unit.idn = f"hello\n{GOOD}"  # the real reply is still in the socket
    with quick() as psu:
        with pytest.raises(T.TransportError):
            psu.status()
        unit.idn = GOOD
        assert psu.status().tracking == "independent"


def test_a_status_snapshot_stops_at_an_unconfirmed_identity(unit, monkeypatch):
    after = drop_on(unit, monkeypatch, "INST?", None)
    with quick() as psu:
        snap = psu.snapshot()
    assert after.count("*IDN?") == 1
    assert any("not read" in e for e in snap["errors"])


# ---- B3: what was not sent is not said to be --------------------------------

@pytest.mark.parametrize("call", [lambda p: p.timer(1, False), lambda p: p.output(1, False),
                                  lambda p: p.output(3, False), lambda p: p.all_off()],
                         ids=["timer", "output 1", "output 3", "all off"])
def test_a_wrong_unit_switch_off_says_nothing_was_sent(unit, call):
    unit.idn = OTHER
    with quick() as psu, pytest.raises(SupplyError) as e:
        call(psu)
    text = str(e.value)
    assert "wrong unit" in text
    assert "OFF was sent" not in text and "may not have been sent" not in text
    assert not offs(unit)


def test_spd_timer_off_on_a_wrong_unit_names_it(server):
    server.idn = OTHER
    failed, text = tool(NEW, "spd_timer", channel=1, on=False)
    assert failed and "wrong unit" in text and "NOT sent" in text, text
    assert "OFF was sent" not in text


# ---- B4: settings -----------------------------------------------------------

BAD = [({"host": "192.0.2.1:99999"}, "bad port"), ({"host": "192.0.2.1:x"}, "bad port"),
       ({"host": ":5025"}, "no address"), ({"serial": "UNIT A"}, "whitespace")]


@pytest.mark.parametrize("env, message", BAD)
def test_a_bad_setting_stops_the_server(monkeypatch, usb, settings, capsys, env, message):
    usb.append(SERIAL)
    settings(**{"host": "192.0.2.1", "serial": SERIAL, **env})
    monkeypatch.setattr(srv.anyio, "run", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(SystemExit) as e:
        srv.main()
    assert e.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("env, message", BAD)
def test_a_bad_setting_is_a_cli_usage_error(no_usb_listing, settings, capsys, env, message):
    settings(**{"host": "192.0.2.1", "serial": SERIAL, **env})
    with pytest.raises(SystemExit) as e:
        cli.main(["alloff"])
    assert e.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("env, expected", [
    ({"serial": f" {SERIAL}\n", "host": " 192.0.2.1 "}, ("auto", "192.0.2.1", SERIAL, "")),
    ({"serial": "  ", "host": "192.0.2.1"}, ("lan", "192.0.2.1", None, "auto: lan (no serial set)")),
    ({"serial": SERIAL, "host": " "}, ("usb", None, SERIAL, "auto: usb (no host set)")),
])
def test_settings_are_stripped(settings, env, expected):
    settings(**env)
    assert T.choose_link() == expected


def test_a_host_that_is_not_used_is_not_checked(settings):
    settings(host="192.0.2.1:99999", transport="usb")
    assert T.choose_link()[0] == "usb"


# ---- what the mutation run found unpinned ------------------------------------

@pytest.mark.parametrize("env", [{"host": "192.0.2.1"}, {"serial": SERIAL}, {},
                                 {"host": "192.0.2.1", "transport": "lan"},
                                 {"serial": SERIAL, "transport": "usb"}],
                         ids=["plain lan", "plain usb", "nothing", "explicit lan", "explicit usb"])
def test_the_lock_timeout_reaches_every_link(monkeypatch, settings, env):
    """spd_all_off and alloff wait 90 s for the lock: it must not be lost on the way."""
    settings(**env)
    seen = []
    monkeypatch.setattr(T, "TcpTransport", lambda *a, lock_timeout=10.0, **k: seen.append(lock_timeout))
    monkeypatch.setattr(T, "UsbTransport", lambda *a, lock_timeout=10.0, **k: seen.append(lock_timeout))
    T.open_transport(lock_timeout=90.0)
    assert seen == [90.0]


@pytest.mark.parametrize("serial", ["UNIT-AB", "UNIT-", "unit-a", "XUNIT-A"])
def test_the_serial_must_match_exactly(unit, serial):
    unit.idn = f"Siglent Technologies,SPD3303X,{serial},1.01"
    with quick() as psu, pytest.raises(T.WrongUnit):
        psu.status()


def test_the_model_is_taken_from_its_own_field(unit):
    unit.idn = f"SPD3303X Inc,OTHER,{SERIAL},1.01"
    with quick() as psu, pytest.raises(T.WrongUnit):
        psu.status()


def test_an_interrupted_listing_releases_the_lock(monkeypatch, settings):
    settings(serial=SERIAL, host="192.0.2.1")

    def interrupted():
        raise KeyboardInterrupt

    monkeypatch.setattr(T, "list_usb", interrupted)
    with pytest.raises(KeyboardInterrupt):
        T.open_transport()
    assert_lock_free()


def test_an_explicit_host_checks_the_serial_of_the_environment(unit):
    unit.idn = OTHER
    with connect(host=unit.host) as psu, pytest.raises(T.WrongUnit, match="UNIT-B"):
        psu.status()


# ---- small ------------------------------------------------------------------

def test_a_listed_supply_that_will_not_open_names_the_lan(usbdev, monkeypatch, settings):  # noqa: F811
    import usb.util

    def busy(*args):
        raise ValueError("busy")

    settings(serial="A", host="192.0.2.1")
    monkeypatch.setattr(usb.util, "claim_interface", busy)
    with pytest.raises(T.TransportError, match="SPD3303X_TRANSPORT=lan"):
        connect()
    assert_lock_free()


def test_a_device_whose_strings_are_not_implemented_does_not_break_the_listing(monkeypatch):
    import usb.core

    class Odd:
        bus = address = 1

        @property
        def serial_number(self):
            raise NotImplementedError

        product = serial_number

    monkeypatch.setattr(usb.core, "find", lambda find_all=False, **_: [Odd()])
    assert [d.serial for d in T.list_usb()] == [""]


# ---- follow-up --------------------------------------------------------------

def test_after_an_unconfirmed_switch_off_other_commands_are_still_refused(unit):
    unit.idn = None
    unit.supply.out[1] = unit.supply.out[2] = False
    with quick() as psu:
        psu.output(1, False)
        for call in (lambda: psu.set_channel(1, 1), lambda: psu.output(1, True), psu.status):
            with pytest.raises((T.TransportError, SupplyError), match="identity could not be confirmed"):
                call()
        assert commands(unit) == ["SYST:STAT?", "OUTP CH1,OFF", "SYST:STAT?"]
        unit.idn = GOOD
        psu.set_channel(1, 1)
    assert unit.supply.sp[1][0] == 1


def test_without_a_serial_the_unit_may_not_change_during_a_session(lan, settings, monkeypatch):
    settings(host=lan.host)
    after = drop_on(lan, monkeypatch, "CH1:VOLT 1.000", OTHER)
    with quick() as psu:
        with pytest.raises(SupplyError):
            psu.set_channel(1, 1, 0.1)
        with pytest.raises(T.WrongUnit, match=f"'UNIT-B', not the serial '{SERIAL}'.*changed during the session"):
            psu.set_channel(1, 2, 0.2)
        for call in (lambda: psu.output(1, False), psu.all_off):
            with pytest.raises(SupplyError, match="changed during the session"):
                call()
    assert set(after) == {"*OPC?", "*IDN?"}
    with quick() as psu:  # a new session takes what it finds
        psu.status()


@pytest.mark.parametrize("argv, env, parts", [
    (["alloff"], {"host": "192.0.2.1:99999"}, ["SPD3303X_HOST", "192.0.2.1:99999"]),
    (["off", "1"], {"serial": "UNIT A", "host": "192.0.2.1"}, ["SPD3303X_SERIAL", "UNIT A"]),
    (["alloff"], {"transport": "wifi"}, ["SPD3303X_TRANSPORT", "wifi"]),
    (["--transport", "usb", "--host", "192.0.2.1", "alloff"], {}, ["--host", "192.0.2.1", "usb"]),
    (["--transport", "lan", "alloff"], {}, ["SPD3303X_HOST", "lan"]),
])
def test_a_usage_error_names_the_setting_and_its_value(no_usb_listing, settings, capsys, argv, env, parts):
    settings(**env)
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2
    message = capsys.readouterr().err.split("error: ", 1)[1]
    assert all(part in message for part in parts), message
