"""Byte transports for the SPD3303X: USBTMC over libusb, and raw SCPI over TCP.

Both take an exclusive, cross-process file lock for as long as they are open,
so the CLI and the MCP server can share one supply without interleaving
commands or reading each other's replies.
"""

from __future__ import annotations

import fcntl
import os
import socket
import struct
import time
from dataclasses import dataclass
from pathlib import Path

SIGLENT_VID = 0xF4EC
SPD3000_PID = 0x1430
SCPI_PORT = 5025

# USBTMC message IDs (USBTMC 1.0, table 2)
_DEV_DEP_MSG_OUT = 1
_REQUEST_DEV_DEP_MSG_IN = 2
_HEADER = 12


class TransportError(Exception):
    """The supply could not be reached, or did not answer in time."""


class NoReply(TransportError):
    """A query got no answer. The SPD3303X stays silent on queries it does not
    recognise (it only logs -113 in SYST:ERR? for some of them)."""


@dataclass
class UsbDevice:
    serial: str
    bus: int
    address: int
    product: str


def _backend():
    import libusb_package

    return libusb_package.get_libusb1_backend()


def _clean(s: str | None) -> str:
    # The SPD3303X pads its string descriptors with spaces and NULs.
    return (s or "").replace("\x00", "").strip()


def list_usb() -> list[UsbDevice]:
    """Siglent SPD3000-series supplies on USB, without opening or claiming any."""
    import usb.core

    found = []
    for dev in usb.core.find(find_all=True, idVendor=SIGLENT_VID, idProduct=SPD3000_PID, backend=_backend()):
        try:
            serial = _clean(dev.serial_number)
            product = _clean(dev.product)
        except (ValueError, usb.core.USBError):
            serial, product = "", ""
        found.append(UsbDevice(serial, dev.bus, dev.address, product))
    return found


class _FileLock:
    """One lock for the supply, whichever transport reaches it, at a fixed
    path ($SPD3303X_LOCK_FILE, default /tmp/spd3303x.lock) so that processes
    with different temp directories still exclude each other. With several
    supplies on one machine, give each a different SPD3303X_LOCK_FILE or accept
    that they are used one at a time."""

    def __init__(self, timeout: float):
        self.path = Path(os.environ.get("SPD3303X_LOCK_FILE") or "/tmp/spd3303x.lock")
        self.timeout = timeout
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return
            except BlockingIOError:
                if time.monotonic() > deadline:
                    os.close(fd)
                    raise TransportError(f"the supply is in use by another process (lock {self.path})")
                time.sleep(0.05)

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None


class Transport:
    """Sends one SCPI line and reads one reply line."""

    name = "transport"

    def write(self, line: str) -> None:
        raise NotImplementedError

    def read(self, timeout: float | None = None) -> str:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def query(self, line: str, timeout: float | None = None) -> str:
        self.write(line)
        return self.read(timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class UsbTransport(Transport):
    """USBTMC (class FE/03/01) over the bulk endpoints. The SPD3303X has no
    interrupt endpoint, so there is no SRQ and no READ_STATUS_BYTE use here."""

    def __init__(self, serial: str | None = None, timeout: float = 2.0, lock_timeout: float = 10.0):
        import usb.core
        import usb.util

        self._usb, self._util = usb.core, usb.util
        devs = list_usb()
        if serial:
            devs = [d for d in devs if d.serial == serial]
            if not devs:
                raise TransportError(f"no SPD3303X with USB serial {serial!r} on USB "
                                     "(run `spd3303x devices`)")
        elif not devs:
            raise TransportError("no Siglent SPD3000-series supply found on USB")
        elif len(devs) > 1:
            raise TransportError("several Siglent supplies on USB: set SPD3303X_SERIAL to one of "
                                 + ", ".join(d.serial for d in devs))
        self.serial = devs[0].serial
        self.name = f"usb:{self.serial}"
        self.timeout_ms = int(timeout * 1000)
        self._lock = _FileLock(lock_timeout)
        self._lock.acquire()
        try:
            self._dev = usb.core.find(idVendor=SIGLENT_VID, idProduct=SPD3000_PID, backend=_backend(),
                                      custom_match=lambda d: _clean(d.serial_number) == self.serial)
            if self._dev is None:
                raise TransportError("the supply disappeared from USB")
            try:
                self._dev.set_configuration()
            except usb.core.USBError:
                pass  # already configured (e.g. by another libusb user that released it)
            usb.util.claim_interface(self._dev, 0)
        except Exception as e:
            self._lock.release()
            if isinstance(e, TransportError):
                raise
            raise TransportError(f"cannot open the supply on USB: {e}") from e
        self._tag = 0
        self._ep_out, self._ep_in = 0x01, 0x81

    def _next_tag(self) -> int:
        self._tag = self._tag % 255 + 1
        return self._tag

    def write(self, line: str) -> None:
        data = line.encode("ascii") + b"\n"
        tag = self._next_tag()
        header = struct.pack("<BBBxIBxxx", _DEV_DEP_MSG_OUT, tag, 0xFF ^ tag, len(data), 0x01)
        pad = b"\0" * (-len(data) % 4)
        try:
            self._dev.write(self._ep_out, header + data + pad, timeout=self.timeout_ms)
        except self._usb.USBError as e:
            raise TransportError(f"USB write failed: {e}") from e

    def read(self, timeout: float | None = None) -> str:
        timeout_ms = int(timeout * 1000) if timeout else self.timeout_ms
        chunks = []
        while True:
            tag = self._next_tag()
            req = struct.pack("<BBBxIBBxx", _REQUEST_DEV_DEP_MSG_IN, tag, 0xFF ^ tag, 4096, 0, 0)
            try:
                self._dev.write(self._ep_out, req, timeout=timeout_ms)
                raw = bytes(self._dev.read(self._ep_in, 4096 + _HEADER + 64, timeout=timeout_ms))
            except self._usb.USBTimeoutError as e:
                raise NoReply("no reply from the supply") from e
            except self._usb.USBError as e:
                if getattr(e, "errno", None) == 60 or "timed out" in str(e).lower():
                    raise NoReply("no reply from the supply") from e
                raise TransportError(f"USB read failed: {e}") from e
            if len(raw) < _HEADER:
                raise TransportError(f"short USBTMC reply ({len(raw)} bytes)")
            msg_id, btag, _inv, size, attr = struct.unpack("<BBBxIBxxx", raw[:_HEADER])
            stale = 0
            while msg_id != _REQUEST_DEV_DEP_MSG_IN or btag != tag:
                # A late answer to an earlier request that timed out: drop it and
                # read the answer to this one, so replies never shift by one.
                stale += 1
                if stale > 4:
                    raise TransportError(f"USBTMC replies out of step (tag {btag}, wanted {tag})")
                try:
                    raw = bytes(self._dev.read(self._ep_in, 4096 + _HEADER + 64, timeout=timeout_ms))
                except self._usb.USBError as e:
                    raise NoReply("no reply from the supply") from e
                if len(raw) < _HEADER:
                    raise TransportError(f"short USBTMC reply ({len(raw)} bytes)")
                msg_id, btag, _inv, size, attr = struct.unpack("<BBBxIBxxx", raw[:_HEADER])
            chunks.append(raw[_HEADER:_HEADER + size])
            if attr & 0x01:  # EOM
                break
        return b"".join(chunks).decode("ascii", errors="replace").strip()

    def close(self) -> None:
        try:
            self._util.release_interface(self._dev, 0)
            self._util.dispose_resources(self._dev)
        except Exception:
            pass
        finally:
            self._lock.release()


class TcpTransport(Transport):
    """Raw SCPI socket (port 5025) on the supply's LAN port."""

    def __init__(self, host: str, port: int = SCPI_PORT, timeout: float = 3.0, lock_timeout: float = 10.0):
        self.name = f"tcp:{host}:{port}"
        self.timeout = timeout
        self._lock = _FileLock(lock_timeout)
        self._lock.acquire()
        try:
            self._sock = socket.create_connection((host, port), timeout=timeout)
        except OSError as e:
            self._lock.release()
            raise TransportError(f"cannot connect to {host}:{port}: {e}") from e
        self._buf = b""

    def write(self, line: str) -> None:
        try:
            self._sock.sendall(line.encode("ascii") + b"\n")
        except OSError as e:
            raise TransportError(f"LAN write failed: {e}") from e

    def read(self, timeout: float | None = None) -> str:
        # Skip blank lines: an error-queue entry quotes the offending command with
        # its newline ("-113,Undefined header,X\n\n"), and that empty line would
        # otherwise be taken as the reply to the next query.
        self._sock.settimeout(timeout or self.timeout)
        while True:
            while b"\n" not in self._buf:
                try:
                    chunk = self._sock.recv(4096)
                except TimeoutError as e:
                    self._buf = b""  # a partial line must not prefix the next reply
                    raise NoReply("no reply from the supply") from e
                except OSError as e:
                    raise TransportError(f"LAN read failed: {e}") from e
                if not chunk:
                    raise TransportError("the supply closed the connection")
                self._buf += chunk
            line, self._buf = self._buf.split(b"\n", 1)
            text = line.decode("ascii", errors="replace").strip()
            if text:
                return text

    def close(self) -> None:
        try:
            self._sock.close()
        finally:
            self._lock.release()


def open_transport(host: str | None = None, serial: str | None = None) -> Transport:
    """Open the supply. Precedence: a host argument (LAN), a serial argument
    (USB), $SPD3303X_HOST (LAN, "addr" or "addr:port"), $SPD3303X_SERIAL (USB),
    then the only SPD3000-series supply on USB."""
    if not host and not serial:
        host = os.environ.get("SPD3303X_HOST") or None
        serial = None if host else (os.environ.get("SPD3303X_SERIAL") or None)
    if host:
        h, port = parse_host(host)
        return TcpTransport(h, port)
    return UsbTransport(serial)


def parse_host(host: str) -> tuple[str, int]:
    """'addr', 'addr:port', '[v6addr]' or '[v6addr]:port' -> (addr, port)."""
    h, port = host.strip(), ""
    if h.startswith("["):
        h, _, rest = h[1:].partition("]")
        port = rest.removeprefix(":")
    elif h.count(":") == 1:
        h, port = h.split(":")
    if not h:
        raise TransportError(f"no address in {host!r}")
    if not port:
        return h, SCPI_PORT
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise TransportError(f"bad port in {host!r}")
    return h, int(port)
