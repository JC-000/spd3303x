"""Command-line control of the SPD3303X. Every command opens the supply,
does one thing and releases it, so it can run alongside the MCP server."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import signal
import sys
import threading
import time

from .firmware import FirmwareCheckError, compare, fetch_page
from .supply import Limits, SupplyError, connect, summarize
from .transport import TRANSPORT_MODES, NoReply, SettingsError, TransportError, choose_link, list_usb


def _positive_int(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _interval(s: str) -> float:
    try:
        x = float(s)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number of seconds") from None
    if not (math.isfinite(x) and x >= 0):
        raise argparse.ArgumentTypeError("must be 0 or more")
    if x > 1_000_000:  # time.sleep overflows on huge values
        raise argparse.ArgumentTypeError("must be at most 1000000")
    return x


# Readings `measure` takes before it lets go of the supply for a moment.
_MEASURE_BATCH = 100
# Longer than the 0.05 s at which a program waiting for the lock tries it again.
_MEASURE_PAUSE_S = 0.2


@contextlib.contextmanager
def _interruptible():
    """While a command that switches power runs: Ctrl-C, SIGTERM and a closed
    terminal (SIGHUP) all raise KeyboardInterrupt, on which the driver switches
    off. Only the first counts: further ones are ignored, so that they cannot
    stop OFF from being sent. Signal handlers can only be set in the main
    thread."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    signals = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def stop(signum, frame):
        for s in signals:
            signal.signal(s, signal.SIG_IGN)
        raise KeyboardInterrupt

    previous = {}
    try:
        for s in signals:
            previous[s] = signal.signal(s, stop)
        yield
    finally:
        for s, handler in previous.items():
            # None: a handler that was not installed from Python
            signal.signal(s, signal.SIG_DFL if handler is None else handler)


def _is_query(line: str) -> bool:
    """SCPI queries have '?' in the header: '*IDN?', 'MEAS:VOLT? CH1'."""
    header = line.strip().split(None, 1)[0] if line.strip() else ""
    return header.endswith("?")


def _agent_refusal(args) -> str | None:
    """Inside Claude Code (which sets CLAUDECODE in the shells it runs), refuse
    commands that can power a load or raise a setpoint. The MCP server's cap
    and the user's approvals bind Claude; this CLI, run by Claude from a shell,
    would go around both with whatever limits that shell happens to have. A
    speed bump, not a lock: see docs/safety.md."""
    if not os.environ.get("CLAUDECODE"):
        return None
    powers = (args.cmd in ("set", "on", "ramp", "track", "recall")
              or (args.cmd == "timer" and args.timer_cmd in ("set", "on"))
              or (args.cmd == "ocp" and args.amps is not None)
              or (args.cmd == "raw" and (not _is_query(args.line) or ";" in args.line)))
    if not powers:
        return None
    return ("refused: this looks like Claude Code running the CLI (CLAUDECODE is set). Commands that "
            "can power a load go through the spd3303x MCP tools, where the project's cap and the "
            "user's approvals apply. Reading (status, measure, idn) and switching off work here. "
            "A person can run this command from their own terminal.")


def _print(obj) -> None:
    print(json.dumps(obj, indent=2) if not isinstance(obj, str) else obj)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="spd3303x", description=__doc__)
    ap.add_argument("--host", help="LAN address[:port] (default $SPD3303X_HOST, else USB)")
    ap.add_argument("--serial", help="USB serial number (default $SPD3303X_SERIAL, else the only one)")
    ap.add_argument("--transport", choices=TRANSPORT_MODES,
                    help="default $SPD3303X_TRANSPORT, else auto: with a host and a serial, USB if that "
                         "supply is there, else LAN")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="list Siglent supplies on USB without opening them")
    sub.add_parser("idn", help="identify the supply")
    sub.add_parser("firmware", help="compare the installed firmware with Siglent's download page (installs nothing)")
    sub.add_parser("status", help="tracking mode, outputs, setpoints and live readings")
    p = sub.add_parser("set", help="change CH1/CH2 setpoints (read back to confirm)")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("-v", "--volts", type=float)
    p.add_argument("-a", "--amps", type=float)
    for name in ("on", "off"):
        p = sub.add_parser(name, help=f"switch an output {name}")
        p.add_argument("channel", type=int, choices=(1, 2, 3))
        if name == "on":
            p.add_argument("-v", "--volts", type=float, help="refuse unless the voltage setpoint is this")
            p.add_argument("-a", "--amps", type=float, help="refuse unless the current setpoint is this")
    sub.add_parser("alloff", help="switch every output off")
    p = sub.add_parser("ramp", help="soft start: switch on at 0 V and raise the voltage in steps (Ctrl-C switches off)")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("-v", "--volts", type=float, required=True, help="target voltage")
    p.add_argument("-a", "--amps", type=float, required=True, help="current limit throughout")
    p.add_argument("-s", "--seconds", type=float, default=30.0, help="ramp time (default 30, at most 600)")
    p.add_argument("-n", "--steps", type=_positive_int, help="number of steps (default about one a second)")
    p.add_argument("--abort-amps", type=float, help="stop and switch off if the current exceeds this")
    p = sub.add_parser("measure", help="read voltage, current and power")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("-n", "--count", type=_positive_int, default=1)
    p.add_argument("-i", "--interval", type=_interval, default=0.0, help="seconds between readings")
    p = sub.add_parser("track", help="independent, series or parallel mode (outputs must be off)")
    p.add_argument("mode", choices=("independent", "series", "parallel"))
    for name in ("save", "recall"):
        p = sub.add_parser(name, help=f"{name} setpoints, OCP, timer steps and tracking mode "
                                      f"{'to' if name == 'save' else 'from'} memory 1-5")
        p.add_argument("slot", type=int, choices=range(1, 6))
    p = sub.add_parser("ocp", help="read or set over-current protection (3.5 A = off)")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("amps", type=float, nargs="?")
    p = sub.add_parser("timer", help="timer program: show, set a step, start or stop")
    p.add_argument("channel", type=int, choices=(1, 2))
    tsub = p.add_subparsers(dest="timer_cmd", required=True)
    tsub.add_parser("show")
    t = tsub.add_parser("set", help="store one step: STEP VOLTS AMPS SECONDS")
    t.add_argument("step", type=int, choices=range(1, 6))
    t.add_argument("volts", type=float)
    t.add_argument("amps", type=float)
    t.add_argument("seconds", type=int)
    tsub.add_parser("on", help="start the program (switches the output on)")
    tsub.add_parser("off", help="stop the program (switches the output off)")
    p = sub.add_parser("display", help="front panel: waveform graph on/off, select a channel")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("--wave", choices=("on", "off"))
    p.add_argument("--select", action="store_true")
    p = sub.add_parser("lan", help="LAN settings: show them, or change them (over USB only)")
    p.add_argument("--dhcp", choices=("on", "off"))
    p.add_argument("--ip")
    p.add_argument("--mask")
    p.add_argument("--gateway")
    sub.add_parser("err", help="pop the error queue until it is empty")
    p = sub.add_parser("raw", help="send one SCPI line, without any limit checks; prints the reply to a query")
    p.add_argument("line")

    args = ap.parse_args(argv)
    if args.cmd == "raw" and ("\n" in args.line or "\r" in args.line):
        print("error: raw sends one SCPI line: no line breaks", file=sys.stderr)
        return 1
    refusal = _agent_refusal(args)
    if refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    if args.cmd != "devices":
        try:
            choose_link(args.host, args.serial, args.transport)
        except SettingsError as e:
            ap.error(str(e))
    chosen = {"transport": args.transport} if args.transport else {}
    powering = args.cmd in ("ramp", "on") or (args.cmd == "timer" and args.timer_cmd == "on")
    try:
        if args.cmd == "devices":
            try:
                devs = list_usb()
            except Exception as e:  # a missing libusb backend, a USB error while listing
                raise TransportError(f"cannot list USB devices: {e}") from e
            if not devs:
                print("no Siglent SPD3000-series supply on USB")
            for d in devs:
                print(f"{d.product or 'SPD3000'}  serial {d.serial}  bus {d.bus} address {d.address}")
            return 0
        if args.cmd == "firmware":
            with connect(args.host, args.serial, **chosen) as psu:
                ident = psu.idn()
            # The supply is released before the web request, so a slow page never holds the lock.
            field = " ".join(x for x in (ident["firmware"], ident["hardware"]) if x)
            _print(compare(ident["model"], field, fetch_page()))
            return 0
        if args.cmd == "measure" and (args.count > _MEASURE_BATCH or args.interval and args.count > 1):
            # release the supply between spaced readings, and between batches of
            # unspaced ones, so a long series does not lock out other programs
            # (such as the MCP server's all-off)
            batch = 1 if args.interval else _MEASURE_BATCH
            readings = []
            for start in range(0, args.count, batch):
                if start:
                    time.sleep(args.interval or _MEASURE_PAUSE_S)
                try:
                    with connect(args.host, args.serial, **chosen) as psu:
                        readings.extend(psu.measure(args.channel) for _ in range(min(batch, args.count - start)))
                except (SupplyError, TransportError):
                    if readings:  # show what was read before the error
                        _print(summarize(readings))
                    raise
            _print(summarize(readings))
            return 0
        # Switching off never depends on the limit settings.
        switching_off = args.cmd in ("off", "alloff") or (args.cmd == "timer" and args.timer_cmd == "off")
        limits = Limits() if switching_off else None
        with (_interruptible() if powering else contextlib.nullcontext()), \
                connect(args.host, args.serial, limits, lock_timeout=90.0 if args.cmd == "alloff" else 10.0,
                        **chosen) as psu:
            if args.cmd == "idn":
                _print(psu.idn())
            elif args.cmd == "status":
                _print(psu.snapshot())
            elif args.cmd == "set":
                if args.volts is None and args.amps is None:
                    ap.error("give --volts and/or --amps")
                v, a = psu.set_channel(args.channel, args.volts, args.amps)
                _print({"channel": f"CH{args.channel}", "set_volts": v, "set_amps": a})
            elif args.cmd == "on":
                _print(psu.output(args.channel, True, args.volts, args.amps))
            elif args.cmd == "off":
                _print(psu.output(args.channel, False))
            elif args.cmd == "alloff":
                _print(psu.all_off())
            elif args.cmd == "ramp":
                def show(e: dict) -> None:
                    print(f"{e['t']:6.1f}s  set {e['set_volts']:6.3f} V  read {e['volts']:6.3f} V "
                          f"{e['amps']:6.3f} A  {e['mode']}", file=sys.stderr, flush=True)
                result = psu.ramp(args.channel, args.volts, args.amps, args.seconds, steps=args.steps,
                                  abort_amps=args.abort_amps, on_step=show)
                result.pop("log")
                _print(result)
                if not result["completed"]:
                    return 1
            elif args.cmd == "measure":
                readings = [psu.measure(args.channel) for _ in range(args.count)]
                if args.count == 1:
                    r = readings[0]
                    print(f"CH{args.channel}: {r.volts:.3f} V  {r.amps:.3f} A  {r.watts:.3f} W")
                else:
                    _print(summarize(readings))
            elif args.cmd == "track":
                _print(psu.set_tracking(args.mode).to_dict())
            elif args.cmd == "save":
                psu.save(args.slot)
                print(f"saved to memory {args.slot}")
            elif args.cmd == "recall":
                _print(psu.recall(args.slot))
            elif args.cmd == "lan":
                if any(x is not None for x in (args.dhcp, args.ip, args.mask, args.gateway)):
                    dhcp = None if args.dhcp is None else args.dhcp == "on"
                    _print(psu.set_lan(dhcp, args.ip, args.mask, args.gateway))
                else:
                    _print(psu.lan())
            elif args.cmd == "ocp":
                if args.amps is None:
                    print(f"CH{args.channel} OCP {psu.ocp(args.channel):.3f} A")
                else:
                    print(f"CH{args.channel} OCP {psu.set_ocp(args.channel, args.amps):.3f} A")
            elif args.cmd == "timer":
                if args.timer_cmd == "show":
                    _print(psu.timer_steps(args.channel))
                elif args.timer_cmd == "set":
                    _print(psu.set_timer_step(args.channel, args.step, args.volts, args.amps, args.seconds))
                else:
                    _print(psu.timer(args.channel, args.timer_cmd == "on"))
            elif args.cmd == "display":
                if args.wave is None and not args.select:
                    ap.error("give --wave on|off and/or --select")
                if args.wave:
                    psu.waveform_display(args.channel, args.wave == "on")
                if args.select:
                    psu.select(args.channel)
                st = psu.status()
                _print({"selected": f"CH{psu.selected()}",
                        "waveform_display": {"CH1": st.ch1.waveform_display, "CH2": st.ch2.waveform_display}})
            elif args.cmd == "err":
                for _ in range(20):
                    e = psu.error()
                    print(e)
                    if e.lstrip("+").startswith("0"):
                        break
            elif args.cmd == "raw":
                if _is_query(args.line):
                    try:
                        print(psu.query(args.line))
                    except NoReply:
                        print("(no reply: the supply does not answer queries it does not support)",
                              file=sys.stderr)
                        return 1
                else:
                    psu.write(args.line)
    except (SupplyError, TransportError, FirmwareCheckError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        if not powering:
            raise
        with contextlib.suppress(OSError):  # the terminal may be gone
            # The driver does not say whether OFF was sent or got through: claim nothing.
            print('interrupted: the output may still be ON; check with "spd3303x status" or the front '
                  f'panel, and switch off with "spd3303x off {args.channel}"', file=sys.stderr)
        return 130
    return 0


def mcp_main() -> int | None:
    """The spd3303x-mcp script: the MCP server, or one line saying why it cannot
    start (its SDK is an optional dependency)."""
    try:
        from .mcp_server import main as serve
    except ImportError as e:
        print(f"error: cannot import {e.name or e}: the MCP server needs the package's `mcp` extra "
              f"(see the install section of the README) ({e})", file=sys.stderr)
        return 1
    return serve()


if __name__ == "__main__":
    sys.exit(main())
