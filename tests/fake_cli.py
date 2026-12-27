"""The CLI against a simulated supply, for tests that send it signals.

usage: python fake_cli.py LOG [CLI arguments...]
Every command the fake receives that is not a query is appended to LOG.
"""

import sys

from test_ramp import LoadFake

import siglent_spd3303x.cli as cli
import siglent_spd3303x.transport as transport
from siglent_spd3303x.supply import SPD3303X, Limits

log = sys.argv[1]


class LoggingFake(LoadFake):
    def write(self, line):
        super().write(line)
        if "?" not in line:
            with open(log, "a") as f:
                f.write(line + "\n")


def no_hardware(*args, **kwargs):
    raise RuntimeError("fake_cli.py must never open a real supply")


fake = LoggingFake()
transport.open_transport = transport.UsbTransport = transport.TcpTransport = no_hardware
cli.list_usb = no_hardware
cli.connect = lambda *a, **k: SPD3303X(fake, Limits(), settle_s=0, confirm_s=1)

sys.exit(cli.main(sys.argv[2:]))
