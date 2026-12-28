"""Choosing the link: USB if the configured supply is listed there, else LAN,
and the identity check on every LAN session. No hardware: USB is faked at
usb.core (see conftest.py) or as a whole transport, and the LAN "supply" is a
server on 127.0.0.1 backed by the simulated supply."""

import asyncio
import json
import socket
import threading

import pytest
import usb.core as usb_core

import siglent_spd3303x.mcp_server as srv
import siglent_spd3303x.transport as T
from siglent_spd3303x import cli
from siglent_spd3303x.supply import ENV_VARS, SPD3303X, SupplyError, connect

from test_fix_w4 import Dev, usbdev  # noqa: F401 (fixture)
from test_mcp_protocol import BOTH, NEW, User, client
from test_supply import FakeSupply

SERIAL = "UNIT-A"
SET_VOLTS = "CH1:VOLT 12.000"


class Lan:
    """A simulated supply behind a socket on 127.0.0.1."""

    def __init__(self):
        self.supply = FakeSupply()
        self.idn: str | None = f"Siglent Technologies,SPD3303X,{SERIAL},1.01 V6.3"  # None: no reply
        self.lines: list[str] = []
        self.connections = 0
        self.server = socket.create_server(("127.0.0.1", 0))
        self.host = f"127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self.serve, args=(conn,), daemon=True).start()

    def serve(self, conn):
        with conn, conn.makefile("rb") as lines:
            try:
                for raw in lines:
                    line = raw.decode().strip()
                    self.lines.append(line)
                    if line == "*OPC?":
                        reply = "1"
                    elif line == "*IDN?":
                        reply = self.idn
                    else:
                        self.supply.write(line)
                        reply, self.supply._reply = self.supply._reply, None
                    if reply is not None:
                        conn.sendall(f"{reply}\n".encode())
            except OSError:
                pass

    def close(self):
        self.server.close()


@pytest.fixture
def lan():
    server = Lan()
    yield server
    server.close()


class FakeUsb(FakeSupply):
    """Stands in for UsbTransport as a whole: a supply that answers."""

    opened: list = []

    def __init__(self, serial=None, lock_timeout=10.0, *, lock=None, selected_by="explicit usb", **_):
        super().__init__()
        self.serial, self.selected_by, self.held = serial, selected_by, lock
        self.name = f"usb:{serial}"
        type(self).opened.append(self)

    def write(self, line):
        if line == "*IDN?":
            self.sent.append(line)
            self._reply = f"Siglent Technologies,SPD3303X,{self.serial},1.01 V6.3"
        else:
            super().write(line)

    def close(self):
        if self.held is not None:
            self.held.release()


@pytest.fixture
def usb(monkeypatch):
    """What USB lists (append serials); opening one gives a FakeUsb."""
    listed: list[str] = []
    FakeUsb.opened = []
    monkeypatch.setattr(T, "list_usb", lambda: [T.UsbDevice(s, 1, i, "SPD3000") for i, s in enumerate(listed)])
    monkeypatch.setattr(T, "UsbTransport", FakeUsb)
    return listed


@pytest.fixture
def no_usb_listing(monkeypatch):
    monkeypatch.setattr(T, "list_usb", lambda: pytest.fail("listed USB"))


@pytest.fixture
def settings(monkeypatch):
    def put(**values):
        for name, value in values.items():
            monkeypatch.setenv(f"SPD3303X_{name.upper()}", value)

    return put


def assert_lock_free():
    lock = T._FileLock(0)
    lock.acquire()
    lock.release()


def link(**arguments):
    with connect(**arguments) as psu:
        return psu.idn()["connection"].split(":")[0], psu.transport.selected_by


# ---- the selection table ---------------------------------------------------

def test_the_variable_is_known():
    assert "SPD3303X_TRANSPORT" in ENV_VARS


@pytest.mark.parametrize("env, listed, expected", [
    ({"transport": "usb", "serial": SERIAL, "host": "HOST"}, [SERIAL], ("usb", "explicit usb")),
    ({"transport": "lan", "serial": SERIAL, "host": "HOST"}, [SERIAL], ("tcp", "explicit lan")),
    ({"transport": "lan", "host": "HOST"}, [SERIAL], ("tcp", "explicit lan")),
    ({}, [SERIAL], ("usb", "auto: usb (no host set)")),
    ({"serial": SERIAL}, [SERIAL], ("usb", "auto: usb (no host set)")),
    ({"host": "HOST"}, [SERIAL], ("tcp", "auto: lan (no serial set)")),
    ({"serial": SERIAL, "host": "HOST"}, [SERIAL], ("usb", "auto: usb")),
    ({"serial": SERIAL, "host": "HOST"}, ["OTHER", SERIAL], ("usb", "auto: usb")),
    ({"serial": SERIAL, "host": "HOST"}, [], ("tcp", "auto: lan (not on USB)")),
    ({"serial": SERIAL, "host": "HOST"}, ["OTHER"], ("tcp", "auto: lan (not on USB)")),
    ({"serial": SERIAL, "host": "HOST"}, [""], ("tcp", "auto: lan (not on USB)")),  # unreadable serial
    ({"transport": "auto", "serial": SERIAL, "host": "HOST"}, [], ("tcp", "auto: lan (not on USB)")),
    ({"transport": "", "serial": SERIAL, "host": "HOST"}, [SERIAL], ("usb", "auto: usb")),
])
def test_selection_from_the_variables(lan, usb, settings, env, listed, expected):
    usb += listed
    settings(**{k: lan.host if v == "HOST" else v for k, v in env.items()})
    assert link() == expected
    assert_lock_free()


@pytest.mark.parametrize("arguments, env, listed, expected", [
    ({"host": "HOST"}, {"serial": SERIAL}, [SERIAL], ("tcp", "explicit host")),
    ({"host": "HOST"}, {"transport": "usb"}, [SERIAL], ("tcp", "explicit host")),
    ({"serial": SERIAL}, {"host": "HOST"}, [SERIAL], ("usb", "explicit usb")),
    ({"serial": SERIAL}, {"host": "HOST", "transport": "lan"}, [SERIAL], ("usb", "explicit usb")),
    ({"host": "HOST", "serial": SERIAL}, {}, [SERIAL], ("usb", "auto: usb")),
    ({"host": "HOST", "serial": SERIAL}, {}, [], ("tcp", "auto: lan (not on USB)")),
    ({"host": "HOST", "serial": SERIAL}, {"transport": "lan"}, [SERIAL], ("tcp", "explicit host")),
    ({"transport": "lan", "serial": SERIAL}, {"host": "HOST"}, [SERIAL], ("tcp", "explicit lan")),
    ({"transport": "lan", "host": "HOST"}, {"transport": "usb"}, [SERIAL], ("tcp", "explicit host")),
    ({"transport": "usb"}, {"host": "HOST", "transport": "lan"}, [SERIAL], ("usb", "explicit usb")),
    ({"transport": "auto", "serial": SERIAL}, {"host": "HOST", "transport": "lan"}, [SERIAL], ("usb", "auto: usb")),
    ({"transport": "auto", "host": "HOST"}, {"serial": SERIAL}, [SERIAL], ("usb", "auto: usb")),
])
def test_selection_with_arguments(lan, usb, settings, arguments, env, listed, expected):
    usb += listed
    settings(**{k: lan.host if v == "HOST" else v for k, v in env.items()})
    assert link(**{k: lan.host if v == "HOST" else v for k, v in arguments.items()}) == expected


@pytest.mark.parametrize("env", [{}, {"host": "192.0.2.1"}, {"serial": SERIAL},
                                 {"transport": "usb", "serial": SERIAL, "host": "192.0.2.1"}])
def test_usb_is_not_listed_unless_the_link_depends_on_it(monkeypatch, settings, env):
    settings(**env)
    monkeypatch.setattr(T, "list_usb", lambda: pytest.fail("listed USB"))
    monkeypatch.setattr(T, "UsbTransport", lambda *a, **k: None)
    monkeypatch.setattr(T, "TcpTransport", lambda *a, **k: None)
    T.open_transport()


@pytest.mark.parametrize("arguments, env, message", [
    ({}, {"transport": "serial"}, "must be one of auto, usb, lan"),
    ({}, {"transport": "USB"}, "must be one of auto, usb, lan"),
    ({"host": "192.0.2.1"}, {"transport": "x"}, "must be one of auto, usb, lan"),
    ({"transport": "x"}, {}, "must be one of auto, usb, lan"),
    ({"transport": "usb", "host": "192.0.2.1"}, {}, "contradictory"),
    ({}, {"transport": "lan"}, "no LAN address"),
    ({"transport": "lan"}, {}, "no LAN address"),
])
def test_bad_settings(no_usb_listing, settings, arguments, env, message):
    settings(**env)
    with pytest.raises(T.SettingsError, match=message):
        T.open_transport(**arguments)
    assert_lock_free()


# ---- failures, and the lock -------------------------------------------------

def test_a_failed_listing_does_not_fall_through_to_the_lan(monkeypatch, lan, settings):
    settings(serial=SERIAL, host=lan.host)

    def broken():
        raise ValueError("no backend")

    monkeypatch.setattr(T, "list_usb", broken)
    with pytest.raises(T.TransportError, match="cannot list USB devices: no backend"):
        connect()
    assert lan.connections == 0
    assert_lock_free()


def test_a_listed_supply_that_fails_to_open_does_not_fall_through(usbdev, monkeypatch, lan, settings):  # noqa: F811
    import usb.util

    def busy(*args):
        raise ValueError("busy")

    settings(serial="A", host=lan.host)
    monkeypatch.setattr(usb.util, "claim_interface", busy)
    with pytest.raises(T.TransportError, match="cannot open the supply on USB"):
        connect()
    assert lan.connections == 0
    assert_lock_free()


def test_a_supply_that_fails_mid_session_does_not_fall_through(usb, lan, settings):
    usb.append(SERIAL)
    settings(serial=SERIAL, host=lan.host)
    with connect() as psu:
        def unplugged(line):
            raise T.TransportError("USB write failed")

        psu.transport.write = unplugged
        with pytest.raises(SupplyError):
            psu.all_off()
    assert lan.connections == 0
    usb.clear()  # the next session chooses again
    assert link() == ("tcp", "auto: lan (not on USB)")


def test_usb_is_listed_and_opened_through_the_real_transport(usbdev, settings):  # noqa: F811
    settings(serial="A", host="192.0.2.1")
    with connect() as psu:
        assert psu.link() == {"connection": "usb:A", "selected_by": "auto: usb"}
        with pytest.raises(T.TransportError, match="in use"):
            T._FileLock(0).acquire()
    assert_lock_free()


@pytest.mark.parametrize("listed", [True, False])
def test_the_lock_is_held_from_the_listing_on(monkeypatch, lan, usb, settings, listed):
    settings(serial=SERIAL, host=lan.host)
    held = []

    def look():
        with pytest.raises(T.TransportError, match="in use"):
            T._FileLock(0).acquire()
        held.append(True)
        return [T.UsbDevice(SERIAL, 1, 1, "")] if listed else []

    monkeypatch.setattr(T, "list_usb", look)
    with connect() as psu:
        assert held == [True]
        with pytest.raises(T.TransportError, match="in use"):
            T._FileLock(0).acquire()
        psu.status()
    assert_lock_free()


def test_nothing_is_listed_while_another_process_holds_the_supply(no_usb_listing, settings):
    settings(serial=SERIAL, host="192.0.2.1")
    other = T._FileLock(0)
    other.acquire()
    with pytest.raises(T.TransportError, match="in use"):
        T.open_transport(lock_timeout=0.1)
    other.release()


def test_the_lock_timeout_is_passed_on(monkeypatch, settings):
    settings(serial=SERIAL, host="192.0.2.1")
    seen = []

    class Lock(T._FileLock):
        def __init__(self, timeout):
            seen.append(timeout)
            super().__init__(timeout)

    monkeypatch.setattr(T, "_FileLock", Lock)
    T.open_transport(lock_timeout=90.0).close()
    assert seen == [90.0]


# ---- the identity check ------------------------------------------------------

@pytest.mark.parametrize("env", [{"serial": SERIAL}, {}, {"transport": "lan", "serial": SERIAL}])
def test_the_first_exchange_is_idn_on_one_connection(lan, usb, settings, env):
    settings(host=lan.host, **env)
    with connect() as psu:
        psu.status()
        psu.status()
    assert lan.lines == ["*OPC?", "*IDN?", "SYST:STAT?", "SYST:STAT?"]
    assert lan.connections == 1


@pytest.mark.parametrize("model", ["SPD3303X", "SPD3303X-E"])
def test_the_family_is_accepted(lan, usb, settings, model):
    lan.idn = f"Siglent Technologies,{model},{SERIAL},1.01"
    settings(host=lan.host, serial=SERIAL)
    assert link()[0] == "tcp"


def test_without_a_serial_any_unit_of_the_family_is_accepted(lan, settings):
    lan.idn = "Siglent Technologies,SPD3303X,SOMETHING-ELSE,1.01"
    settings(host=lan.host)
    assert link()[0] == "tcp"


WRONG = [
    (f"Siglent Technologies,SPD1168X,{SERIAL},1.01", "not an SPD3303X.*SPD1168X"),
    ("Acme,hello,X,1", "not an SPD3303X.*hello"),
    ("Siglent Technologies,SPD3303X,UNIT-B,1.01", "serial 'UNIT-B', not the configured serial 'UNIT-A'"),
]


@pytest.mark.parametrize("idn, message", WRONG)
@pytest.mark.parametrize("env", [{}, {"transport": "lan"}], ids=["auto", "lan"])
def test_the_wrong_unit_gets_nothing_more(lan, usb, settings, env, idn, message):
    lan.idn = idn
    lan.supply.out[1] = True
    settings(host=lan.host, serial=SERIAL, **env)
    with connect() as psu:
        with pytest.raises(T.WrongUnit, match=message):
            psu.status()
        with pytest.raises(T.WrongUnit):
            psu.output(1, True)
        with pytest.raises(SupplyError, match="wrong unit"):
            psu.output(1, False)
        with pytest.raises(SupplyError, match="wrong unit"):
            psu.all_off()
    assert lan.lines == ["*OPC?", "*IDN?"] and lan.connections == 1
    assert lan.supply.out[1]
    assert_lock_free()


def test_an_explicit_host_is_checked_too(lan):
    lan.idn = "Siglent Technologies,SPD1168X,X,1"
    with connect(host=lan.host) as psu, pytest.raises(T.WrongUnit):
        psu.set_channel(1, volts=1)
    assert lan.lines == ["*OPC?", "*IDN?"]


def test_no_reply_to_idn_sends_nothing_else(monkeypatch, lan, settings):
    monkeypatch.setattr(T.TcpTransport.__init__, "__defaults__", (T.SCPI_PORT, 0.2, 10.0))
    lan.idn = None
    settings(host=lan.host)
    with connect() as psu:
        with pytest.raises(T.TransportError, match="identity check") as e:
            psu.status()
        assert not isinstance(e.value, T.NoReply)
        assert lan.lines == ["*OPC?", "*IDN?"]
        lan.idn = f"Siglent Technologies,SPD3303X,{SERIAL},1.01"
        psu.status()  # checked again, on a new connection
    assert lan.lines == ["*OPC?", "*IDN?", "*OPC?", "*IDN?", "SYST:STAT?"]


# ---- through the MCP server --------------------------------------------------

@pytest.fixture
def server(monkeypatch, lan, usb, settings):
    settings(serial=SERIAL, host=lan.host, max_volts="5", max_amps="0.5")
    real = srv.connect

    def quick(**kwargs):
        psu = real(**kwargs)
        psu.settle_s = 0
        return psu

    monkeypatch.setattr(srv, "connect", quick)
    srv._clear_overrides()
    srv._pending.clear()
    yield lan
    srv._clear_overrides()
    srv._pending.clear()


def tool(version, name, user=None, **arguments):
    async def go():
        async with client(version, user) as c:
            r = await c.call_tool(name, arguments)
            return r.is_error, r.content[0].text

    return asyncio.run(go())


@BOTH
def test_identify_and_status_say_which_link(server, usb, version):
    for listed, connection, how in (([], f"tcp:{server.host}", "auto: lan (not on USB)"),
                                    ([SERIAL], f"usb:{SERIAL}", "auto: usb")):
        usb[:] = listed
        failed, text = tool(version, "spd_identify")
        assert not failed, text
        assert (json.loads(text)["connection"], json.loads(text)["selected_by"]) == (connection, how)
        failed, text = tool(version, "spd_status")
        assert not failed, text
        assert json.loads(text)["link"] == {"connection": connection, "selected_by": how}


@BOTH
def test_an_approval_stays_across_a_link_change(server, usb, version):
    user = User(True)
    failed, text = tool(version, "spd_set", user, channel=1, volts=12)
    assert not failed, text
    assert server.supply.sp[1][0] == 12 and len(user.asked) == 1
    usb.append(SERIAL)
    failed, text = tool(version, "spd_set", user, channel=1, volts=11)
    assert not failed, text
    assert len(user.asked) == 1 and FakeUsb.opened[-1].sp[1][0] == 11
    assert json.loads(tool(version, "spd_status")[1])["overrides"] == {"ch1_volts": 12.0}


@BOTH
@pytest.mark.parametrize("name, arguments", [
    ("spd_set", {"channel": 1, "volts": 3.0}), ("spd_output", {"channel": 1, "on": True}),
    ("spd_output", {"channel": 3, "on": True}), ("spd_output", {"channel": 1, "on": False}),
    ("spd_all_off", {}), ("spd_tracking", {"mode": "series"}), ("spd_status", {}),
])
def test_an_identity_mismatch_runs_nothing(server, version, name, arguments):
    server.idn = "Siglent Technologies,SPD3303X,UNIT-B,1.01"
    failed, text = tool(version, name, **arguments)
    assert failed and "wrong unit" in text and "UNIT-B" in text, text
    assert set(server.lines) == {"*OPC?", "*IDN?"} and not server.supply.sent


def test_an_approval_for_a_mismatched_unit_runs_nothing(server):
    user = User(True)
    assert not tool(NEW, "spd_set", user, channel=1, volts=12)[0]
    sent = list(server.supply.sent)
    server.idn = "Siglent Technologies,SPD3303X,UNIT-B,1.01"
    failed, text = tool(NEW, "spd_set", user, channel=1, volts=11)
    assert failed and "wrong unit" in text
    assert server.supply.sent == sent


@pytest.mark.parametrize("env", [{"transport": "wifi"}, {"transport": "lan"}])
def test_the_server_does_not_start_with_a_bad_link_setting(monkeypatch, settings, capsys, env):
    settings(**env)
    monkeypatch.setattr(srv.anyio, "run", lambda *a, **k: pytest.fail("started"))
    with pytest.raises(SystemExit) as e:
        srv.main()
    assert e.value.code == 2
    assert "transport" in capsys.readouterr().err.lower()


# ---- the command line ---------------------------------------------------------

@pytest.mark.parametrize("argv, env, message", [
    (["--transport", "wifi", "status"], {}, "invalid choice"),
    (["--transport", "usb", "--host", "192.0.2.1", "status"], {}, "contradictory"),
    (["--transport", "usb", "--host", "192.0.2.1", "alloff"], {}, "contradictory"),
    (["status"], {"transport": "wifi"}, "must be one of auto, usb, lan"),
    (["--transport", "lan", "idn"], {}, "no LAN address"),
])
def test_cli_usage_errors(no_usb_listing, settings, capsys, argv, env, message):
    settings(**env)
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("argv, listed, how", [
    (["status"], [], "auto: lan (not on USB)"),
    (["status"], [SERIAL], "auto: usb"),
    (["--transport", "lan", "status"], [SERIAL], "explicit lan"),
    (["--transport", "usb", "status"], [], "explicit usb"),
    (["--serial", SERIAL, "status"], [], "explicit usb"),
])
def test_cli_status_says_which_link(lan, usb, settings, capsys, argv, listed, how):
    usb += listed
    settings(host=lan.host, serial=SERIAL)
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["link"]["selected_by"] == how


def test_cli_host_and_serial_switch(lan, usb, capsys):
    argv = ["--host", lan.host, "--serial", SERIAL, "idn"]
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["selected_by"] == "auto: lan (not on USB)"
    usb.append(SERIAL)
    assert cli.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["selected_by"] == "auto: usb"


def test_cli_reports_the_wrong_unit(lan, settings, capsys):
    lan.idn = "Siglent Technologies,SPD3303X,UNIT-B,1.01"
    settings(host=lan.host, serial=SERIAL, transport="lan")
    assert cli.main(["set", "1", "-v", "1"]) == 1
    assert "wrong unit" in capsys.readouterr().err
    assert lan.lines == ["*OPC?", "*IDN?"]


def test_devices_ignores_the_link_settings(settings, capsys):
    settings(transport="wifi")
    assert cli.main(["devices"]) == 0


def test_the_suite_sees_no_usb_device():
    assert usb_core.find(find_all=True) == []
