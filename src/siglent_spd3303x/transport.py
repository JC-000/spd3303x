"""Byte transports for the SPD3303X: USBTMC over libusb, and raw SCPI over TCP.

Both take an exclusive, cross-process file lock for as long as they are open,
so the CLI and the MCP server can share one supply without interleaving
commands or reading each other's replies.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import random
import re
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path

SIGLENT_VID = 0xF4EC
SPD3000_PID = 0x1430
SCPI_PORT = 5025
# How long to wait for a reply. Normally the supply answers in milliseconds, but
# while it shows "Over current protect!" a query sent after a write takes ~2 s.
# An unsupported query never gets a reply, so it costs this long.
REPLY_TIMEOUT_S = 5.0

# USBTMC message IDs (USBTMC 1.0, table 2)
_DEV_DEP_MSG_OUT = 1
_REQUEST_DEV_DEP_MSG_IN = 2
_HEADER = 12
TRANSPORT_MODES = ("auto", "usb", "lan")
_MODEL_FAMILY = "SPD3303X"  # the *IDN? model of the SPD3303X and SPD3303X-E
# What a LAN unit whose identity cannot be confirmed is still sent: these lines,
# and during a switch-off the queries that confirm them.
OFF_LINE = re.compile(r"OUTP CH[123],OFF|TIME CH[12],OFF")
_OFF_CONFIRM = ("*OPC?", "SYST:STAT?")


def _is_number(text: str) -> bool:
    try:
        float(text)
    except ValueError:
        return False
    return True


class TransportError(Exception):
    """The supply could not be reached, or did not answer in time."""


class NoReply(TransportError):
    """A query got no answer. The SPD3303X stays silent on queries it does not
    recognise (it only logs -113 in SYST:ERR? for some of them)."""


class Unreachable(TransportError):
    """Every attempt to open a LAN connection to the supply failed."""


class SettingsError(TransportError):
    """The connection settings are invalid or contradict each other."""


class NotSent(TransportError):
    """The command was refused before it left this computer."""


class WrongUnit(NotSent):
    """What answers at the LAN address is not the supply that was asked for."""


class IdentityUnknown(NotSent):
    """*IDN? got no usable reply, so the unit at the LAN address is unconfirmed."""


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
        except (ValueError, NotImplementedError, usb.core.USBError):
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
        try:
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as e:
            raise TransportError(f"cannot open the lock file {self.path} ({e.strerror}): another user "
                                 "may own it; set SPD3303X_LOCK_FILE to a path you can write") from e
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
    selected_by = ""  # how open_transport came to this link
    # The identity of the unit, where the link checks it (TcpTransport).
    identity_unknown = False  # asked, and got no usable reply
    identity_warning = ""  # set once an OFF went to an unconfirmed unit

    @contextlib.contextmanager
    def switching_off(self):
        """Around a switch-off: the reads that confirm it are allowed to a unit
        whose identity cannot be confirmed."""
        yield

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

    def __init__(self, serial: str | None = None, timeout: float = REPLY_TIMEOUT_S, lock_timeout: float = 10.0,
                 *, lock: _FileLock | None = None, selected_by: str = "explicit usb"):
        """`lock`: the supply's lock, already held, to take over."""
        import usb.core
        import usb.util

        self._usb, self._util = usb.core, usb.util
        try:
            devs = list_usb()
        except Exception as e:  # a missing libusb backend, a USB error while listing
            raise TransportError(f"cannot list USB devices: {e}") from e
        if serial:
            unreadable = any(not d.serial for d in devs)
            devs = [d for d in devs if d.serial == serial]
            if not devs:
                hint = ("; a supply is there whose serial number cannot be read: on Linux, check "
                        "the udev rule in the README" if unreadable else " (run `spd3303x devices`)")
                raise TransportError(f"no SPD3303X with USB serial {serial!r} on USB{hint}")
        elif not devs:
            raise TransportError("no Siglent SPD3000-series supply found on USB")
        elif len(devs) > 1:
            raise TransportError("several Siglent supplies on USB: set SPD3303X_SERIAL to one of "
                                 + ", ".join(d.serial for d in devs))
        self.serial = devs[0].serial
        self.name = f"usb:{self.serial}"
        self.selected_by = selected_by
        self.timeout_ms = int(timeout * 1000)
        if lock is None:
            lock = _FileLock(lock_timeout)
            lock.acquire()
        self._lock = lock

        def is_ours(d) -> bool:
            try:
                return _clean(d.serial_number) == self.serial
            except (ValueError, NotImplementedError, usb.core.USBError):
                if not self.serial:
                    raise  # the only supply listed: report why it cannot be read
                return False  # another supply whose serial number cannot be read

        try:
            self._dev = usb.core.find(idVendor=SIGLENT_VID, idProduct=SPD3000_PID, backend=_backend(),
                                      custom_match=is_ours)
            if self._dev is None:
                raise TransportError("the supply disappeared from USB")
            try:
                self._dev.set_configuration()
            except usb.core.USBError:
                pass  # already configured (e.g. by another libusb user that released it)
            if sys.platform.startswith("linux"):
                # Linux binds its usbtmc kernel driver to the supply; libusb
                # cannot claim the interface until it lets go (untested here).
                try:
                    if self._dev.is_kernel_driver_active(0):
                        self._dev.detach_kernel_driver(0)
                except (usb.core.USBError, NotImplementedError):
                    pass  # claim_interface below reports the real problem
            usb.util.claim_interface(self._dev, 0)
        except Exception as e:
            self._lock.release()
            if isinstance(e, TransportError):
                raise
            raise TransportError(f"cannot open the supply on USB: {e}") from e
        # A random start, so that a late reply to an earlier connection's request
        # does not carry the tag of this one's.
        # BENCH X3: if a late reply survives a re-open on hardware, also drain bulk-IN here.
        self._tag = random.randrange(255)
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
            payload = raw[_HEADER:_HEADER + size]
            if len(payload) < size:
                raise TransportError(f"truncated USBTMC reply ({len(payload)} of {size} bytes)")
            chunks.append(payload)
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
    """Raw SCPI socket (port 5025) on the supply's LAN port.

    The socket is opened at the first write, not here: closing a connection
    that sent nothing makes the supply reset the next one opened within
    ~0.2 s (verified), and a tool call that is refused before reaching the
    supply would otherwise do exactly that.

    With `identify`, the first exchange on every connection (the first one, and
    each re-opened after a drop) is *IDN?, and it decides what is sent:

    - an SPD3303X (with `serial`, that unit; without, the one identified first
      on this transport): everything;
    - an identity naming another model or serial: nothing, switch-offs
      included, for the rest of the session (WrongUnit);
    - no reply, or one that is not an identity: switch-offs only (OFF lines,
      and inside switching_off() the reads that confirm them). Anything else
      raises IdentityUnknown and asks again; a switch-off does not ask again."""

    def __init__(self, host: str, port: int = SCPI_PORT, timeout: float = REPLY_TIMEOUT_S,
                 lock_timeout: float = 10.0, *, lock: _FileLock | None = None, identify: bool = False,
                 serial: str | None = None, selected_by: str = "explicit host"):
        """`lock`: the supply's lock, already held, to take over."""
        self.name = f"tcp:{host}:{port}"
        self.selected_by = selected_by
        self.timeout = timeout
        self._addr = (host, port)
        self._serial = serial
        self._seen: str | None = None  # with no serial configured: the first one identified
        self._identify_wanted = identify
        self._identified = not identify
        self._silent: str | None = None  # why the last *IDN? did not confirm the unit
        self._wrong: str | None = None  # why this is not the supply asked for
        self._switching_off = 0
        if lock is None:
            lock = _FileLock(lock_timeout)
            lock.acquire()
        self._lock = lock
        self._sock: socket.socket | None = None
        self._dropped = False
        self._buf = b""

    def _connect(self, attempts: int = 4, timeout: float = 3.0) -> socket.socket:
        """Open a connection and check it answers *OPC? before using it. The
        supply serves one connection at a time: while it is still busy with a
        dropped one, it resets new ones, so retry for a few seconds."""
        problem: Exception | None = None
        for attempt in range(attempts):
            if attempt:
                time.sleep(1.0)
            sock = None
            try:
                limit = min(timeout, self.timeout)
                sock = socket.create_connection(self._addr, timeout=limit)
                sock.sendall(b"*OPC?\n")
                # Only a line that is exactly "1" answers the check: any other is
                # a late reply to an earlier query, and is dropped. So is all
                # that was received with the "1".
                # BENCH X2: whether the supply ever delivers an old reply on a new connection has not been checked.
                deadline = time.monotonic() + limit
                partial, accepted = b"", False
                while not accepted:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("timed out")
                    sock.settimeout(left)
                    chunk = sock.recv(64)
                    if not chunk:
                        raise ConnectionResetError("closed by the supply")
                    *lines, partial = (partial + chunk).split(b"\n")
                    accepted = any(line.strip() == b"1" for line in lines)
                sock.settimeout(limit)
                return sock
            except UnicodeError as e:  # an over-long or malformed host name
                raise TransportError(f"bad host name {self._addr[0]!r}: {e}") from e
            except OSError as e:  # includes timeouts and resets
                problem = e
                if sock is not None:
                    sock.close()
        raise Unreachable(f"cannot connect to {self._addr[0]}:{self._addr[1]}: {problem}")

    def _drop(self) -> None:
        """After a missed reply, a late one may still arrive. A raw socket has no
        way to tell it from the next reply (USBTMC tags do), so the connection
        is dropped, and the next write opens a fresh one."""
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None
        self._buf = b""
        self._dropped = True
        # what answers on the next connection may not be what answered on this one
        self._identified = not self._identify_wanted

    @property
    def identity_unknown(self) -> bool:
        return not self._identified and self._silent is not None

    @contextlib.contextmanager
    def switching_off(self):
        self._switching_off += 1
        try:
            yield
        finally:
            self._switching_off -= 1

    def _open(self) -> None:
        if self._sock is None:
            if self._dropped:
                time.sleep(0.3)  # let the supply finish with the dropped connection
                self._dropped = False
            self._sock = self._connect()
            self._buf = b""

    def write(self, line: str) -> None:
        if self._wrong:
            raise WrongUnit(self._wrong)
        self._open()
        off = OFF_LINE.fullmatch(line) is not None
        if not self._identified:
            exempt = off or (bool(self._switching_off) and line in _OFF_CONFIRM)
            # a switch-off asks once: it does not wait for a silent unit twice
            if not (exempt and self._silent):
                self._identify()
                if not self._identified:
                    if not exempt:
                        raise IdentityUnknown(f"identity could not be confirmed for the unit at {self.name} "
                                              f"({self._silent}): nothing was sent")
                    self._open()  # a late reply must not be read as the next one
        self._send(line)
        if off and not self._identified:
            self.identity_warning = (f"the unit's identity could not be confirmed ({self._silent} at "
                                     f"{self.name}): OFF was sent all the same")

    def _send(self, line: str) -> None:
        try:
            self._sock.sendall(line.encode("ascii") + b"\n")
        except OSError as e:
            self._drop()  # the next write opens a fresh connection
            raise TransportError(f"LAN write failed: {e}") from e

    def _identify(self) -> None:
        """Ask *IDN?. Confirms the unit, latches a wrong one (WrongUnit), or
        leaves it unconfirmed with the reason in _silent, the connection
        dropped."""
        try:
            self._send("*IDN?")
            reply = self.read()
        except TransportError as e:
            self._drop()
            self._silent = ("no reply to the identity check *IDN?" if isinstance(e, NoReply)
                            else f"the identity check *IDN? failed: {e}")
            return
        except BaseException:
            self._drop()  # its reply must not be read as another's
            raise
        parts = [p.strip() for p in reply.split(",")]
        # truncated, or the answer to something else: an error-queue line has four
        # fields too, but starts with its number
        if len(parts) != 4 or not all(parts) or _is_number(parts[0]):
            self._drop()
            self._silent = f"the identity check *IDN? replied {reply!r}, which is not an identity"
            return
        model, serial = parts[1], parts[2]
        if not model.upper().startswith(_MODEL_FAMILY):
            found = f"what answers is not an {_MODEL_FAMILY} (*IDN? replied {reply!r})"
        elif self._serial and serial != self._serial:
            found = (f"found an {model} with serial {serial!r}, not the configured serial {self._serial!r} "
                     "(if that is the supply you mean, correct SPD3303X_SERIAL or --serial)")
        elif self._seen and serial != self._seen:
            found = (f"found an {model} with serial {serial!r}, not the serial {self._seen!r} identified "
                     "earlier: the unit changed during the session")
        else:
            if not self._serial:
                self._seen = serial
            self._identified, self._silent = True, None
            return
        self._identified = False
        self._wrong = f"wrong unit at {self.name}: {found}. Nothing else was sent to it"
        raise WrongUnit(self._wrong)

    def read(self, timeout: float | None = None) -> str:
        # Skip blank lines: an error-queue entry quotes the offending command with
        # its newline ("-113,Undefined header,X\n\n"), and that empty line would
        # otherwise be taken as the reply to the next query.
        if self._sock is None:
            raise NoReply("no reply from the supply (nothing was sent since the last missed reply)")
        self._sock.settimeout(timeout or self.timeout)
        while True:
            while b"\n" not in self._buf:
                try:
                    chunk = self._sock.recv(4096)
                except TimeoutError as e:
                    self._drop()  # a late reply must never be read as the next one
                    raise NoReply("no reply from the supply") from e
                except OSError as e:
                    self._drop()
                    raise TransportError(f"LAN read failed: {e}") from e
                if not chunk:
                    self._drop()
                    raise TransportError("the supply closed the connection")
                self._buf += chunk
            line, self._buf = self._buf.split(b"\n", 1)
            text = line.decode("ascii", errors="replace").strip()
            if text:
                return text

    def close(self) -> None:
        try:
            if self._sock is not None:
                self._sock.close()
                self._sock = None
        finally:
            self._lock.release()


def choose_link(host: str | None = None, serial: str | None = None,
                transport: str | None = None) -> tuple[str, str | None, str | None, str]:
    """(kind, host, serial, selected_by) from the arguments and $SPD3303X_*,
    with no I/O. kind is "usb", "lan" or "auto" (USB if the unit with `serial`
    is listed there, else LAN at `host`; open_transport then says which in
    selected_by). Raises SettingsError. The arguments beat the variables:

    Spaces around a host or serial are dropped, and a blank one is not set. A
    serial with a space inside is an error, and so is a host that parse_host
    rejects, unless the link is USB only.

    - host alone: LAN. serial alone: USB.
    - host with serial, or `transport`: the rules of the variables, with the
      arguments in their place. An explicit host overrides
      $SPD3303X_TRANSPORT=usb.
    """
    valid = ", ".join(TRANSPORT_MODES)
    env_mode = os.environ.get("SPD3303X_TRANSPORT") or None
    if transport is not None and transport not in TRANSPORT_MODES:
        raise SettingsError(f"the transport must be one of {valid}, not {transport!r}")
    if transport is None and env_mode is not None and env_mode not in TRANSPORT_MODES:
        raise SettingsError(f"$SPD3303X_TRANSPORT must be one of {valid}, not {env_mode!r}")
    if host and transport == "usb":
        raise SettingsError(f"contradictory settings: --transport usb with --host {host!r}. "
                            "Drop one of them")
    host = (host or "").strip() or None
    serial = (serial or "").strip() or None
    env_serial = os.environ.get("SPD3303X_SERIAL", "").strip() or None
    used = serial or env_serial
    if used and len(used.split()) > 1:
        raise SettingsError(f"the serial number {used!r} (SPD3303X_SERIAL or --serial) has whitespace in it")
    if host and not serial and not transport:
        return "lan", _checked_host(host), env_serial, "explicit host"
    if serial and not host and not transport:
        return "usb", None, serial, "explicit usb"
    explicit_host = bool(host)
    mode = transport or env_mode or "auto"
    if explicit_host and mode == "usb":  # from the variable: the argument wins
        mode = "auto"
    serial = serial or env_serial
    if mode == "usb":
        return "usb", None, serial, "explicit usb"
    host = host or os.environ.get("SPD3303X_HOST", "").strip() or None
    if host:
        _checked_host(host)
    if mode == "lan":
        if not host:
            raise SettingsError("the transport is lan but no LAN address is given: set SPD3303X_HOST "
                                "(or --host)")
        return "lan", host, serial, "explicit host" if explicit_host else "explicit lan"
    if not host:
        return "usb", None, serial, "auto: usb (no host set)"
    if not serial:
        return "lan", host, None, "explicit host" if explicit_host else "auto: lan (no serial set)"
    return "auto", host, serial, ""


def _checked_host(host: str) -> str:
    try:
        parse_host(host)
    except TransportError as e:
        raise SettingsError(f"bad LAN address (SPD3303X_HOST or --host): {e}") from e
    return host


def _listed_on_usb(serial: str) -> bool:
    try:
        devices = list_usb()
    except Exception as e:  # never "not there": that would go to the LAN
        raise TransportError(f"cannot list USB devices: {e}. Nothing was tried on the LAN "
                             "(SPD3303X_TRANSPORT=lan or --transport lan skips USB)") from e
    return any(d.serial == serial for d in devices)


def _open_lan(host: str, serial: str | None, lock_timeout: float, selected_by: str,
              lock: _FileLock | None = None) -> Transport:
    h, port = parse_host(host)
    return TcpTransport(h, port, lock_timeout=lock_timeout, lock=lock, identify=True, serial=serial,
                        selected_by=selected_by)


def open_transport(host: str | None = None, serial: str | None = None,
                   lock_timeout: float = 10.0, transport: str | None = None) -> Transport:
    """Open the supply. The arguments and $SPD3303X_TRANSPORT (auto, usb, lan),
    $SPD3303X_HOST ("addr" or "addr:port") and $SPD3303X_SERIAL decide the
    link: see choose_link. There is no fallback to the other link once one is
    chosen; the next call chooses again."""
    kind, host, serial, selected_by = choose_link(host, serial, transport)
    if kind == "usb":
        return UsbTransport(serial, lock_timeout=lock_timeout, selected_by=selected_by)
    if kind == "lan":
        return _open_lan(host, serial, lock_timeout, selected_by)
    lock = _FileLock(lock_timeout)
    lock.acquire()  # held from the USB listing to the transport that takes it over
    try:
        if _listed_on_usb(serial):
            try:
                return UsbTransport(serial, lock_timeout=lock_timeout, lock=lock, selected_by="auto: usb")
            except TransportError as e:
                raise TransportError(f"{e}. The LAN was not tried, since the supply is listed on USB "
                                     "(SPD3303X_TRANSPORT=lan or --transport lan uses the LAN)") from e
        return _open_lan(host, serial, lock_timeout, "auto: lan (not on USB)", lock)
    except BaseException:
        lock.release()
        raise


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
