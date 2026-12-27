"""spd3303x-mcp over stdio against the simulated supply, for subprocess tests.
argv[1]: a log file, appended to at each write with the outputs' state after it.
Nothing here can reach a real supply: opening a transport raises."""

import sys

import siglent_spd3303x.transport as transport


def _no_hardware(*_args, **_kwargs):
    raise RuntimeError("fake_mcp_server never opens a transport")


transport.open_transport = _no_hardware

import siglent_spd3303x.mcp_server as srv  # noqa: E402
from siglent_spd3303x.supply import SPD3303X  # noqa: E402

from test_ramp import LoadFake  # noqa: E402


class Logged(LoadFake):
    def write(self, line):
        super().write(line)
        if "?" not in line:
            with open(sys.argv[1], "a") as log:
                log.write(f"{line} | ch1={self.out[1]} ch2={self.out[2]}\n")


fake = Logged()
srv.connect = lambda limits=None, **_: SPD3303X(fake, limits, settle_s=0, confirm_s=0.2)

if __name__ == "__main__":
    srv.main()
