"""Command-line control of the SPD3303X. Every command opens the supply,
does one thing and releases it, so it can run alongside the MCP server."""

from __future__ import annotations

import argparse
import json
import sys

from .supply import Limits, SupplyError, connect, summarize
from .transport import NoReply, TransportError, list_usb


def _positive_int(s: str) -> int:
    n = int(s)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def _is_query(line: str) -> bool:
    """SCPI queries have '?' in the header: '*IDN?', 'MEAS:VOLT? CH1'."""
    header = line.strip().split(None, 1)[0] if line.strip() else ""
    return header.endswith("?")


def _print(obj) -> None:
    print(json.dumps(obj, indent=2) if not isinstance(obj, str) else obj)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="spd3303x", description=__doc__)
    ap.add_argument("--host", help="LAN address[:port] (default $SPD3303X_HOST, else USB)")
    ap.add_argument("--serial", help="USB serial number (default $SPD3303X_SERIAL, else the only one)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("devices", help="list Siglent supplies on USB without opening them")
    sub.add_parser("idn", help="identify the supply")
    sub.add_parser("status", help="tracking mode, outputs, setpoints and live readings")
    p = sub.add_parser("set", help="change CH1/CH2 setpoints (read back to confirm)")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("-v", "--volts", type=float)
    p.add_argument("-a", "--amps", type=float)
    for name in ("on", "off"):
        p = sub.add_parser(name, help=f"switch an output {name}")
        p.add_argument("channel", type=int, choices=(1, 2, 3))
    sub.add_parser("alloff", help="switch every output off")
    p = sub.add_parser("measure", help="read voltage, current and power")
    p.add_argument("channel", type=int, choices=(1, 2))
    p.add_argument("-n", "--count", type=_positive_int, default=1)
    p.add_argument("-i", "--interval", type=float, default=0.0, help="seconds between readings")
    p = sub.add_parser("track", help="independent, series or parallel mode (outputs must be off)")
    p.add_argument("mode", choices=("independent", "series", "parallel"))
    for name in ("save", "recall"):
        p = sub.add_parser(name, help=f"{name} setpoints {'to' if name == 'save' else 'from'} memory 1-5")
        p.add_argument("slot", type=int, choices=range(1, 6))
    sub.add_parser("lan", help="LAN settings: IP, mask, gateway, DHCP")
    sub.add_parser("err", help="pop the error queue until it is empty")
    p = sub.add_parser("raw", help="send one SCPI line, without any limit checks; prints the reply to a query")
    p.add_argument("line")

    args = ap.parse_args(argv)
    try:
        if args.cmd == "devices":
            devs = list_usb()
            if not devs:
                print("no Siglent SPD3000-series supply on USB")
            for d in devs:
                print(f"{d.product or 'SPD3000'}  serial {d.serial}  bus {d.bus} address {d.address}")
            return 0
        # Switching off never depends on the limit settings.
        limits = Limits() if args.cmd == "alloff" else None
        with connect(args.host, args.serial, limits) as psu:
            if args.cmd == "idn":
                _print(psu.idn())
            elif args.cmd == "status":
                _print(psu.snapshot())
            elif args.cmd == "set":
                if args.volts is None and args.amps is None:
                    ap.error("give --volts and/or --amps")
                v, a = psu.set_channel(args.channel, args.volts, args.amps)
                _print({"channel": f"CH{args.channel}", "set_volts": v, "set_amps": a})
            elif args.cmd in ("on", "off"):
                _print(psu.output(args.channel, args.cmd == "on"))
            elif args.cmd == "alloff":
                _print(psu.all_off())
            elif args.cmd == "measure":
                import time

                readings = []
                for i in range(args.count):
                    if i and args.interval:
                        time.sleep(args.interval)
                    readings.append(psu.measure(args.channel))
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
                _print(psu.lan())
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
    except (SupplyError, TransportError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
