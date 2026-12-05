"""TCP transport framing against a local socket server (no hardware)."""

import socket
import threading

import pytest

from siglent_spd3303x.cli import _is_query
from siglent_spd3303x.transport import TcpTransport, TransportError, parse_host


def serve(replies: dict[bytes, bytes]):
    replies = {b"*OPC?": b"1\n", **replies}  # every new connection is checked with *OPC?
    srv = socket.create_server(("127.0.0.1", 0))

    def run():
        conn, _ = srv.accept()
        buf = b""
        with conn:
            while chunk := conn.recv(4096):
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line in replies:
                        conn.sendall(replies[line])
        srv.close()

    threading.Thread(target=run, daemon=True).start()
    return srv.getsockname()[1]


def test_error_reply_double_newline_does_not_desync():
    # Real supply: the error entry ends in "\n\n" because it quotes the command.
    port = serve({b"SYST:ERR?": b"-113,Undefined header,BOGUS:CMD\n\n", b"*IDN?": b"Siglent,SPD3303X,X,1\n"})
    t = TcpTransport("127.0.0.1", port, timeout=2, lock_timeout=1)
    try:
        assert t.query("SYST:ERR?") == "-113,Undefined header,BOGUS:CMD"
        assert t.query("*IDN?") == "Siglent,SPD3303X,X,1"
    finally:
        t.close()


@pytest.mark.parametrize("host,expected", [
    ("10.0.0.5", ("10.0.0.5", 5025)), ("10.0.0.5:5024", ("10.0.0.5", 5024)),
    ("[::1]", ("::1", 5025)), ("[fe80::1]:5025", ("fe80::1", 5025)), ("::1", ("::1", 5025)),
])
def test_parse_host(host, expected):
    assert parse_host(host) == expected


@pytest.mark.parametrize("host", ["10.0.0.5:abc", "10.0.0.5:0", ":5025", "[::1]:99999"])
def test_parse_host_rejects(host):
    with pytest.raises(TransportError):
        parse_host(host)


def test_raw_query_detection():
    assert _is_query("*IDN?") and _is_query("MEAS:VOLT? CH1") and _is_query("  SYST:ERR?  ")
    assert not _is_query("CH1:VOLT 5") and not _is_query("")
