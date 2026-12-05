"""TCP transport framing against a local socket server (no hardware)."""

import socket
import threading

from siglent_spd3303x.transport import TcpTransport


def serve(replies: dict[bytes, bytes]):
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
