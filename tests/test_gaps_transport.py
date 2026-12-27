"""B34: the USB and LAN transports, the lock, choosing the supply. No hardware:
USB is a fake device, the LAN a fake socket or a server on 127.0.0.1."""

import socket
import threading

import pytest

import siglent_spd3303x.transport as T

from test_fix_w4 import Dev, usbdev  # noqa: F401 (fixture)
from test_ramp import Clock


def test_the_lock_excludes_a_second_holder():  # kills T08, T09
    first, second = T._FileLock(0.1), T._FileLock(0.1)
    first.acquire()
    errors = []

    def try_it():
        try:
            second.acquire()
        except T.TransportError as e:
            errors.append(str(e))

    thread = threading.Thread(target=try_it, daemon=True)
    thread.start()
    thread.join(5)  # a lock that never times out would hang here
    assert not thread.is_alive() and errors and "in use" in errors[0]
    first.release()


def test_a_released_lock_can_be_taken_again():  # kills T10
    first, second = T._FileLock(0.1), T._FileLock(0.1)
    first.acquire()
    first.release()
    second.acquire()
    second.release()


@pytest.fixture
def opened(monkeypatch):
    got = []
    monkeypatch.setattr(T, "TcpTransport", lambda host, port, **k: got.append(("tcp", host)))
    monkeypatch.setattr(T, "UsbTransport", lambda serial, **k: got.append(("usb", serial)))
    return got


@pytest.mark.parametrize("arguments, env_host, expected", [
    ({}, "10.0.0.5", ("tcp", "10.0.0.5")),  # the variable for LAN before the one for USB; kills T11
    ({"serial": "A"}, "10.0.0.5", ("usb", "A")),  # an argument before the variables; kills T12
    ({"host": "h", "serial": "A"}, "10.0.0.5", ("tcp", "h")),
    ({}, None, ("usb", "E")),
])
def test_which_supply_is_opened(monkeypatch, opened, arguments, env_host, expected):
    if env_host:
        monkeypatch.setenv("SPD3303X_HOST", env_host)
    monkeypatch.setenv("SPD3303X_SERIAL", "E")
    T.open_transport(**arguments)
    assert opened == [expected]


# ---- USB -------------------------------------------------------------------

def test_several_supplies_need_a_serial(usbdev):  # noqa: F811  kills T15
    usbdev.append(Dev("B"))
    with pytest.raises(T.TransportError, match="several"):
        T.UsbTransport(lock_timeout=0.1)


def test_the_serial_picks_the_supply(usbdev):  # noqa: F811  kills T16
    usbdev.append(Dev("B"))
    t = T.UsbTransport("B", lock_timeout=0.1)
    assert t._dev is usbdev[1]
    t.close()


def test_a_serial_that_is_not_there_is_an_error(usbdev):  # noqa: F811  kills T16
    with pytest.raises(T.TransportError, match="no SPD3303X with USB serial 'C'"):
        T.UsbTransport("C", lock_timeout=0.1)


def test_a_failed_open_releases_the_lock(usbdev, monkeypatch):  # noqa: F811  kills T17
    import usb.util

    def busy(*args):
        raise ValueError("busy")

    monkeypatch.setattr(usb.util, "claim_interface", busy)
    with pytest.raises(T.TransportError, match="cannot open"):
        T.UsbTransport(lock_timeout=0.1)
    monkeypatch.setattr(usb.util, "claim_interface", lambda *args: None)
    T.UsbTransport(lock_timeout=0.1).close()


# ---- LAN -------------------------------------------------------------------

def test_tcp_reconnects_after_the_supply_closes_the_connection():  # kills T03
    server = socket.create_server(("127.0.0.1", 0))
    server.settimeout(5)

    def serve():
        for _ in range(2):
            connection, _ = server.accept()
            with connection, connection.makefile("rb") as lines:
                for line in lines:
                    if line == b"*OPC?\n":
                        connection.sendall(b"1\n")
                    elif line == b"*IDN?\n":
                        connection.sendall(b"idn\n")
                    elif line == b"BYE?\n":
                        connection.shutdown(socket.SHUT_RDWR)
                        break

    threading.Thread(target=serve, daemon=True).start()
    t = T.TcpTransport("127.0.0.1", server.getsockname()[1], lock_timeout=1)
    try:
        with pytest.raises(T.TransportError, match="closed the connection"):
            t.query("BYE?")
        assert t.query("*IDN?") == "idn"
    finally:
        t.close()
        server.close()


class Sock:
    """A socket that answers from a script: bytes, or an exception to raise."""

    def __init__(self, *answers, broken=False):
        self.answers, self.broken = list(answers), broken

    def sendall(self, data):
        if self.broken:
            raise BrokenPipeError("gone")

    def recv(self, size):
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def settimeout(self, value):
        pass

    def close(self):
        pass


@pytest.fixture
def tcp(monkeypatch):
    """A TcpTransport whose connections are the items of `tcp.script`: a Sock,
    or an exception create_connection raises. Time is faked."""
    monkeypatch.setattr(T, "time", Clock())
    script = []
    attempts = []

    def create_connection(address, timeout=None):
        attempts.append(address)
        item = script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(T.socket, "create_connection", create_connection)
    t = T.TcpTransport("192.0.2.1", lock_timeout=1)
    t.script, t.attempts = script, attempts
    yield t
    t.close()


def test_tcp_opens_a_new_connection_after_a_failed_write(tcp):  # kills T04
    broken = Sock(b"1\n")
    tcp.script += [broken, Sock(b"1\n", b"idn\n")]
    tcp.write("*CLS")
    broken.broken = True
    with pytest.raises(T.TransportError, match="LAN write failed"):
        tcp.write("*CLS")
    assert tcp.query("*IDN?") == "idn"
    assert len(tcp.attempts) == 2


def test_tcp_tries_a_connection_again(tcp):  # kills T05
    tcp.script += [ConnectionResetError(), ConnectionResetError(), Sock(b"1\n")]
    tcp.write("*CLS")
    assert len(tcp.attempts) == 3


def test_tcp_gives_up_after_four_attempts(tcp):
    tcp.script += [ConnectionRefusedError()] * 4
    with pytest.raises(T.Unreachable):
        tcp.write("*CLS")
    assert len(tcp.attempts) == 4


def test_tcp_drops_half_a_reply_with_its_connection(tcp):
    # T07 (the buffer kept by _drop) is not observable: write() empties it too
    tcp.script += [Sock(b"1\n", b"ha", TimeoutError()), Sock(b"1\n", b"idn\n")]
    with pytest.raises(T.NoReply):
        tcp.query("SLOW?")
    assert tcp.query("*IDN?") == "idn"
