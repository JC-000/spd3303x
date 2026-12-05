# spd3303x

Python driver, CLI and MCP server for the Siglent SPD3303X bench supply over USB
(USBTMC via libusb) or LAN (SCPI on TCP 5025). README.md covers usage. Read
docs/protocol-notes.md (hardware behaviour) and docs/safety.md (the checks and
their order) before changing `src/siglent_spd3303x/supply.py` or `transport.py`;
keep docs/safety.md and the MCP tool docstrings in step with the code.

Machine-specific notes (this bench's supply serial, what is wired to the
outputs, handoff links) belong in `CLAUDE.local.md`, which is not committed.

## Hardware safety

- Switching an output on powers whatever is wired to it. Never switch CH1, CH2
  or CH3 on, or change a setpoint while an output is on, unless the user has
  said in this session what is connected (or that nothing is) and asked for it.
  Changing setpoints with the outputs off and reading anything are always fine.
- A declined over-cap approval is the user's answer. Do not work around it
  (other channel, series mode, `spd3303x raw`, environment changes).
- Leave the supply as you found it: outputs off, independent mode, and the
  setpoints you found (read them with `uv run spd3303x status` first).
- Go through the driver (it holds /tmp/spd3303x.lock across USB and LAN), not
  raw pyusb or a socket, so you cannot collide with the MCP server. `spd3303x raw` skips the safety
  checks: use it for queries.
- Unknown queries get no reply and time out after 5 s; that is expected, not a
  dead link.
- After an over-current trip the supply shows "Over current protect!" until the
  user presses one front-panel arrow key (other keys can switch outputs on).
  Nothing remote clears it; ask the user. Commands take ~2 s each until then.

## Checks

`uv run pytest` (no hardware). Hardware: `uv run spd3303x status`, and the MCP
tools can be driven with an `mcp` stdio client against `uv run spd3303x-mcp`.
