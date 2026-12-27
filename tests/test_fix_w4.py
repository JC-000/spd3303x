"""Transport, CLI and firmware-check fixes. No hardware: fakes, and servers on
127.0.0.1 that the tests start."""

import os
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest
from test_ramp import LoadFake, clock  # noqa: F401
from test_supply import FakeSupply  # noqa: F401

import siglent_spd3303x.firmware as firmware
import siglent_spd3303x.transport as T
from siglent_spd3303x import cli
from siglent_spd3303x.supply import SPD3303X, Limits, Reading

# ---- B3, B21: the LAN connection -----------------------------------------


def lan_server(first_replies):
    """Answers each connection's first *OPC? with the next entry of
    first_replies (a list of pieces, sent apart), then behaves."""
    server = socket.create_server(("127.0.0.1", 0))
    accepted = []

    def serve(conn, pieces):
        buf, opening = b"", True
        with conn:
            try:
                while chunk := conn.recv(4096):
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if line == b"*OPC?" and opening:
                            opening = False
                            for piece in pieces:
                                conn.sendall(piece)
                                time.sleep(0.05)
                        elif line == b"*OPC?":
                            conn.sendall(b"1\n")
                        elif line == b"SYST:STAT?":
                            conn.sendall(b"0x14\n")
            except OSError:
                pass

    def run():
        while True:
            conn, _ = server.accept()
            pieces = first_replies[min(len(accepted), len(first_replies) - 1)]
            accepted.append(conn)
            threading.Thread(target=serve, args=(conn, pieces), daemon=True).start()

    threading.Thread(target=run, daemon=True).start()
    return server.getsockname()[1], accepted


@pytest.mark.parametrize("pieces", [[b"5.001\n1\n"], [b"5.001\n", b"1\n"], [b"1", b"\n"], [b"1\n5.001\n"]])
def test_stale_lines_are_dropped_by_the_connection_check(pieces):
    port, accepted = lan_server([pieces])
    t = T.TcpTransport("127.0.0.1", port, timeout=1, lock_timeout=1)
    try:
        assert t.query("SYST:STAT?") == "0x14"
        assert len(accepted) == 1
    finally:
        t.close()


@pytest.mark.parametrize("bad", [b"5.001\n", b"11\n", b"1"])
def test_a_reply_that_is_not_a_line_of_1_fails_the_attempt(bad, monkeypatch):
    port, accepted = lan_server([[bad], [b"1\n"]])
    t = T.TcpTransport("127.0.0.1", port, timeout=0.3, lock_timeout=1)
    monkeypatch.setattr(T, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: None))
    try:
        assert t.query("SYST:STAT?") == "0x14"
        assert len(accepted) == 2
    finally:
        t.close()


def test_stale_lines_cannot_hold_the_check_open():
    port, _ = lan_server([[b"5.0\n"] * 20])  # one every 0.05 s, never a "1"
    t = T.TcpTransport("127.0.0.1", port, timeout=0.3, lock_timeout=1)
    try:
        start = time.monotonic()
        with pytest.raises(T.Unreachable, match="cannot connect to"):
            t._connect(attempts=1, timeout=0.3)
        assert time.monotonic() - start < 0.8
    finally:
        t.close()


def test_the_socket_timeout_is_restored_after_the_check():
    port, _ = lan_server([[b"1", b"\n"]])
    t = T.TcpTransport("127.0.0.1", port, timeout=1, lock_timeout=1)
    try:
        sock = t._connect()
        assert sock.gettimeout() == 1
        sock.close()
    finally:
        t.close()


def test_a_bad_host_name_is_an_error_at_once():
    t = T.TcpTransport("a" * 300, lock_timeout=1)
    try:
        with pytest.raises(T.TransportError, match="bad host name") as e:
            t.write("*IDN?")
        assert not isinstance(e.value, T.Unreachable)
    finally:
        t.close()


# ---- B4, B21, C12: USB ----------------------------------------------------


class Dev:
    product = "SPD3000"
    bus = 1
    address = 2

    def __init__(self, serial):
        self._serial, self.q, self.mode, self.n, self.tags = serial, [], "ok", 0, []

    @property
    def serial_number(self):
        if isinstance(self._serial, Exception):
            raise self._serial
        return self._serial

    def set_configuration(self):
        pass

    def is_kernel_driver_active(self, i):
        return False

    def reply(self, tag, payload, eom=1, size=None):
        size = len(payload) if size is None else size
        return struct.pack("<BBBxIBxxx", 2, tag, 255 ^ tag, size, eom) + payload

    def write(self, ep, data, timeout=None):
        assert len(data) % 4 == 0
        tag = data[1]
        self.tags.append(tag)
        if data[0] != 2:
            return
        self.n += 1
        if self.mode == "stale":
            self.q.append(self.reply((tag - 2) % 255 + 1, b"old\n"))
        if self.mode == "split":
            first = self.n == 1
            self.q.append(self.reply(tag, b"ne" if first else b"w\n", 0 if first else 1))
        elif self.mode == "truncated":
            self.q.append(self.reply(tag, b"ne", size=4))
        else:
            self.q.append(self.reply(tag, b"new\n"))

    def read(self, ep, n, timeout=None):
        return self.q.pop(0)


@pytest.fixture
def usbdev(monkeypatch):
    import usb.core
    import usb.util

    devices = [Dev("A")]

    def find(find_all=False, custom_match=None, **kwargs):
        return devices if find_all else next((d for d in devices if custom_match(d)), None)

    monkeypatch.setattr(T, "_backend", lambda: None)
    monkeypatch.setattr(usb.core, "find", find)
    for name in ("claim_interface", "release_interface", "dispose_resources"):
        monkeypatch.setattr(usb.util, name, lambda *a: None)
    return devices


@pytest.mark.parametrize("mode", ["ok", "stale", "split"])
def test_usb_replies(usbdev, mode):
    t = T.UsbTransport(lock_timeout=0.1)
    usbdev[0].mode = mode
    assert t.query("X?") == "new"
    t.close()


def test_two_connections_do_not_start_with_the_same_tag(usbdev, monkeypatch):
    starts = iter([7, 100])

    def randrange(n):
        assert n == 255
        return next(starts)

    monkeypatch.setattr(T, "random", types.SimpleNamespace(randrange=randrange))
    for _ in range(2):
        t = T.UsbTransport(lock_timeout=0.1)
        t.write("*CLS")
        t.close()
    assert usbdev[0].tags == [8, 101]


@pytest.mark.parametrize("start,expected", [(0, [1, 2, 3]), (253, [254, 255, 1]), (254, [255, 1, 2])])
def test_the_tag_wraps_past_zero(usbdev, monkeypatch, start, expected):
    monkeypatch.setattr(T, "random", types.SimpleNamespace(randrange=lambda n: start))
    t = T.UsbTransport(lock_timeout=0.1)
    assert [t._next_tag() for _ in range(3)] == expected
    t.close()


def test_a_truncated_usb_reply_is_an_error(usbdev):
    t = T.UsbTransport(lock_timeout=0.1)
    usbdev[0].mode = "truncated"
    with pytest.raises(T.TransportError, match=r"truncated USBTMC reply \(2 of 4 bytes\)"):
        t.query("X?")
    t.close()


def test_an_unreadable_serial_does_not_block_another_supply(usbdev):
    usbdev.insert(0, Dev(ValueError("no langid")))
    t = T.UsbTransport("A", lock_timeout=0.1)
    assert t._dev is usbdev[1]
    t.close()


def test_a_listing_failure_is_a_transport_error(monkeypatch):
    def broken():
        raise ValueError("No backend available")

    monkeypatch.setattr(T, "list_usb", broken)
    with pytest.raises(T.TransportError, match="cannot list USB devices: No backend available"):
        T.UsbTransport(lock_timeout=0.1)


# ---- the CLI --------------------------------------------------------------

SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


@pytest.fixture
def cl(monkeypatch):
    fake = LoadFake()
    fake.opened = []

    def connect(host=None, serial=None, limits=None, lock_timeout=10.0):
        fake.opened.append(lock_timeout)
        return SPD3303X(fake, limits or Limits.from_env(), settle_s=0, confirm_s=0.2)

    monkeypatch.setattr(cli, "connect", connect)
    return fake


@pytest.fixture
def handlers():
    """The signal handlers as they were, put back whatever a test leaves."""
    before = {s: signal.getsignal(s) for s in SIGNALS}
    yield before
    for s, h in before.items():
        signal.signal(s, h)


@pytest.mark.parametrize("argv", [["off", "1"], ["timer", "1", "off"], ["alloff"]])
def test_switching_off_ignores_a_bad_setting(cl, monkeypatch, argv):
    monkeypatch.setenv("SPD3303X_MAX_VOLT", "5")
    cl.out[1] = True
    cl.timer[1] = argv[0] == "timer"
    assert cli.main(argv) == 0
    assert not cl.out[1] and not cl.timer[1]
    assert cl.opened == [90.0 if argv == ["alloff"] else 10.0]


@pytest.mark.parametrize("argv", [["on", "1"], ["timer", "1", "on"]])
def test_switching_on_still_refuses_a_bad_setting(cl, monkeypatch, capsys, argv):
    monkeypatch.setenv("SPD3303X_MAX_VOLT", "5")
    assert cli.main(argv) == 1
    assert "unknown setting" in capsys.readouterr().err
    assert cl.sent == [] and not cl.out[1]


RAMP = ["ramp", "1", "-v", "5", "-a", "0.1", "-s", "5"]


def test_handlers_are_restored(cl, clock, handlers):  # noqa: F811
    assert cli.main(RAMP) == 0
    assert {s: signal.getsignal(s) for s in SIGNALS} == handlers


@pytest.mark.parametrize("first", SIGNALS)
@pytest.mark.parametrize("second", [None, *SIGNALS])
def test_a_signal_during_a_ramp_switches_off(cl, clock, handlers, capsys, first, second):  # noqa: F811
    write = cl.write
    raised = []

    def signalling_write(line):
        if line == "CH1:VOLT 3.000" and not raised:
            raised.append(first)
            # if the handler were missing, the signal would kill the test run
            assert signal.getsignal(first) != handlers[first]
            signal.raise_signal(first)
        if line == "OUTP CH1,OFF" and second is not None:
            assert signal.getsignal(second) == signal.SIG_IGN
            signal.raise_signal(second)
        write(line)

    cl.write = signalling_write
    assert cli.main(RAMP) == 130
    assert raised and not cl.out[1] and "OUTP CH1,OFF" in cl.sent
    assert "interrupted: the output may still be ON" in capsys.readouterr().err
    assert {s: signal.getsignal(s) for s in SIGNALS} == handlers


@pytest.mark.parametrize("argv,at", [(["on", "1"], "OUTP CH1,ON"), (["timer", "1", "on"], "TIME CH1,ON")])
def test_on_and_timer_on_install_the_handler(cl, handlers, argv, at):
    cl.steps[1][0] = [3, 0.1, 3]
    write = cl.write
    seen = []

    def looking_write(line):
        if line == at:
            seen.append(signal.getsignal(signal.SIGTERM))
        write(line)

    cl.write = looking_write
    assert cli.main(argv) == 0
    assert seen and seen[0] != handlers[signal.SIGTERM]
    assert signal.getsignal(signal.SIGTERM) == handlers[signal.SIGTERM]


def test_other_commands_keep_the_handlers(cl, handlers):
    write = cl.write
    seen = []

    def looking_write(line):
        seen.append(signal.getsignal(signal.SIGTERM))
        write(line)

    cl.write = looking_write
    assert cli.main(["status"]) == 0
    assert set(seen) == {handlers[signal.SIGTERM]}


def test_a_power_command_runs_off_the_main_thread(cl, clock):  # noqa: F811
    result = []
    thread = threading.Thread(target=lambda: result.append(cli.main(RAMP)))
    thread.start()
    thread.join(10)
    assert result == [0]


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGHUP])
def test_a_signalled_cli_process_switches_off(tmp_path, how):
    log = tmp_path / "log"
    log.write_text("")
    helper = Path(__file__).with_name("fake_cli.py")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    p = subprocess.Popen([sys.executable, str(helper), str(log), "ramp", "1", "-v", "12", "-a", "0.1", "-s", "8"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
    try:
        deadline = time.monotonic() + 10
        while "OUTP CH1,ON" not in log.read_text():
            assert p.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        time.sleep(2)
        p.send_signal(how)
        err = p.communicate(timeout=20)[1]
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()
    assert p.returncode == 130, err
    assert [x for x in log.read_text().splitlines() if x.startswith("OUTP ")][-1] == "OUTP CH1,OFF"
    assert "interrupted" in err


# ---- C13, C15 --------------------------------------------------------------


@pytest.mark.parametrize("interval", ["-1", "nan", "inf"])
def test_a_bad_interval_is_a_usage_error(cl, capsys, interval):
    with pytest.raises(SystemExit) as e:
        cli.main(["measure", "1", "-n", "2", "-i", interval])
    assert e.value.code == 2 and cl.opened == []
    assert "must be 0 or more" in capsys.readouterr().err


@pytest.mark.parametrize("count,opens", [(1, 1), (100, 1), (101, 2), (250, 3)])
def test_a_long_measure_releases_the_supply(cl, clock, monkeypatch, capsys, count, opens):  # noqa: F811
    monkeypatch.setattr(cli, "time", clock)
    reads = []
    monkeypatch.setattr(SPD3303X, "measure", lambda self, ch: reads.append(ch) or Reading(0.0, 1.0, 0.0, 0.0))
    assert cli.main(["measure", "1", "-n", str(count)]) == 0
    assert len(cl.opened) == opens and len(reads) == count
    assert clock.now == pytest.approx(1000 + 0.2 * (opens - 1))
    if count > 1:
        assert f'"count": {count}' in capsys.readouterr().out


@pytest.mark.parametrize("command", ["save", "recall"])
def test_memory_help_says_what_a_slot_holds(capsys, command):
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert f"{command} setpoints, OCP, timer steps and tracking mode" in out


def test_mcp_main_without_the_extra(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "siglent_spd3303x.mcp_server", None)
    assert cli.mcp_main() == 1
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "siglent_spd3303x.mcp_server" in err and "`mcp` extra" in err


def test_mcp_main_starts_the_server(monkeypatch):
    called = []
    fake = types.ModuleType("siglent_spd3303x.mcp_server")
    fake.main = lambda: called.append(True)
    monkeypatch.setitem(sys.modules, "siglent_spd3303x.mcp_server", fake)
    assert cli.mcp_main() is None and called == [True]


# ---- B20: the firmware check ----------------------------------------------


def test_a_long_run_of_spaces_parses_quickly():
    start = time.perf_counter()
    assert firmware.parse_listing("<strong>" + " " * 100_000 + "x<b>", "SPD3303X") == []
    assert time.perf_counter() - start < 0.5


def test_the_label_is_stripped():
    page = '<strong>\n  SPD3303X Firmware_V1.2 \n</strong> <a href="https://example.test/f">x</a>'
    assert [r.version for r in firmware.parse_listing(page, "SPD3303X")] == ["1.2"]


@pytest.fixture
def web(monkeypatch):
    """serve(head, pieces, pause): one HTTP reply from 127.0.0.1."""
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("no_proxy", "*")
    servers = []

    def serve(head, pieces, pause=0.0):
        server = socket.create_server(("127.0.0.1", 0))
        servers.append(server)

        def run():
            conn, _ = server.accept()
            with conn:
                conn.recv(9999)
                try:
                    conn.sendall(b"HTTP/1.1 200 OK\r\n" + head + b"Connection: close\r\n\r\n")
                    for piece in pieces:
                        conn.sendall(piece)
                        time.sleep(pause)
                except OSError:
                    pass

        threading.Thread(target=run, daemon=True).start()
        monkeypatch.setattr(firmware, "FIRMWARE_PAGE", f"http://127.0.0.1:{server.getsockname()[1]}/")

    yield serve
    for server in servers:
        server.close()


CHUNKED = b"Transfer-Encoding: chunked\r\n"


@pytest.mark.parametrize("head,pieces", [
    (b"Content-Length: 5\r\n", [b"he", b"llo"]), (b"", [b"hello"]), (CHUNKED, [b"5\r\nhello\r\n0\r\n\r\n"]),
])
def test_a_whole_page_is_returned(web, head, pieces):
    web(head, pieces)
    assert firmware.fetch_page(timeout=5) == "hello"


@pytest.mark.parametrize("head", [b"Content-Length: 1000\r\n", b""])
def test_a_slow_page_stops_at_the_deadline(web, head):
    web(head, [b"x"] * 40, pause=0.1)
    start = time.monotonic()
    with pytest.raises(firmware.FirmwareCheckError, match="not done after"):
        firmware.fetch_page(timeout=0.5)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("head,body", [
    (b"Content-Length: 1000\r\n", b"abc"), (CHUNKED, b"10\r\nabc"), (CHUNKED, b"3\r\nabc\r\n"),
])
def test_a_truncated_page_is_an_error(web, head, body):
    web(head, [body])
    with pytest.raises(firmware.FirmwareCheckError, match="could not read"):
        firmware.fetch_page(timeout=5)


def test_an_oversized_page_is_an_error(web):
    web(b"", [b"x" * 65536] * 40)
    with pytest.raises(firmware.FirmwareCheckError, match="larger than"):
        firmware.fetch_page(timeout=5)


# ---- review fixes ----------------------------------------------------------


def test_an_interrupt_that_sends_no_off_does_not_claim_it(cl, handlers, capsys):
    cl.out[1] = True  # already on, and interrupted before anything is written
    write = cl.write

    def signalling_write(line):
        write(line)
        if line == "SYST:STAT?":
            assert signal.getsignal(signal.SIGTERM) != handlers[signal.SIGTERM]
            signal.raise_signal(signal.SIGTERM)

    cl.write = signalling_write
    assert cli.main(["on", "1"]) == 130
    assert cl.out[1] and "OUTP CH1,OFF" not in cl.sent
    err = capsys.readouterr().err
    assert "may still be ON" in err and "spd3303x off 1" in err and "was sent OFF" not in err


def test_ctrl_c_in_another_command_is_not_caught(cl):
    def interrupt(line):
        raise KeyboardInterrupt

    cl.write = interrupt
    with pytest.raises(KeyboardInterrupt):
        cli.main(["status"])


@pytest.mark.parametrize("error", [ValueError("The device has no langid"), NotImplementedError("no langid")])
def test_a_lone_unreadable_supply_reports_why(usbdev, error):
    usbdev[0]._serial = error
    # list_usb() itself does not catch NotImplementedError
    with pytest.raises(T.TransportError, match="no langid") as e:
        T.UsbTransport(lock_timeout=0.1)
    assert "disappeared" not in str(e.value)


def test_a_usb_reply_one_byte_short_is_an_error(usbdev):
    t = T.UsbTransport(lock_timeout=0.1)
    usbdev[0].reply = lambda tag, payload: struct.pack("<BBBxIBxxx", 2, tag, 255 ^ tag, len(payload) + 1, 1) + payload
    with pytest.raises(T.TransportError, match=r"truncated USBTMC reply \(4 of 5 bytes\)"):
        t.query("X?")
    t.close()


def test_a_stale_line_does_not_restart_the_wait_for_the_check():
    server = socket.create_server(("127.0.0.1", 0))
    held = []

    def run():
        conn, _ = server.accept()
        held.append(conn)
        conn.recv(64)
        time.sleep(0.8)
        conn.sendall(b"5.0\n")

    threading.Thread(target=run, daemon=True).start()
    t = T.TcpTransport("127.0.0.1", server.getsockname()[1], timeout=1, lock_timeout=1)
    try:
        start = time.monotonic()
        with pytest.raises(T.Unreachable):
            t._connect(attempts=1, timeout=1)
        assert time.monotonic() - start < 1.5
    finally:
        t.close()
        server.close()
        for conn in held:
            conn.close()


def test_devices_without_a_usb_backend_is_an_error_line(monkeypatch, capsys):
    def broken():
        raise ValueError("No backend available")

    monkeypatch.setattr(cli, "list_usb", broken)
    assert cli.main(["devices"]) == 1
    assert capsys.readouterr().err == "error: cannot list USB devices: No backend available\n"


def test_a_measure_that_loses_the_supply_prints_what_it_read(cl, clock, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(SPD3303X, "measure", lambda self, ch: Reading(0.0, 1.0, 0.0, 0.0))
    connect = cli.connect

    def once(*args, **kwargs):
        if cl.opened:
            raise T.TransportError("the supply is in use by another process")
        return connect(*args, **kwargs)

    monkeypatch.setattr(cli, "connect", once)
    assert cli.main(["measure", "1", "-n", "250"]) == 1
    out, err = capsys.readouterr()
    assert '"count": 100' in out and "in use by another process" in err


@pytest.mark.parametrize("interval,message", [("1e12", "must be at most"), ("x", "must be a number")])
def test_an_unusable_interval_is_a_usage_error(cl, capsys, interval, message):
    with pytest.raises(SystemExit) as e:
        cli.main(["measure", "1", "-n", "2", "-i", interval])
    assert e.value.code == 2 and cl.opened == []
    assert message in capsys.readouterr().err


def test_mcp_main_gives_the_reason(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "siglent_spd3303x.mcp_server", types.ModuleType("empty"))
    assert cli.mcp_main() == 1
    assert "cannot import name 'main'" in capsys.readouterr().err


def test_slow_chunk_trailers_count_against_the_deadline(web):
    web(CHUNKED, [b"5\r\nhello\r\n0\r\n", *[b"X: y\r\n"] * 8, b"\r\n"], pause=0.1)
    with pytest.raises(firmware.FirmwareCheckError, match="not done after"):
        firmware.fetch_page(timeout=0.5)


def test_an_overlong_version_is_an_error():
    page = f'<strong>SPD3303X Firmware_V1.{"9" * 5000}</strong> <a href="https://example.test/f">x</a>'
    with pytest.raises(firmware.FirmwareCheckError, match="cannot read a firmware version"):
        firmware.compare("SPD3303X", "1.0 V6.3", page)
