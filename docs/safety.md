# Safety model

A power supply can damage whatever it is wired to. This page lists what the
driver checks, in what order, and what it cannot protect against. The
same checks apply to the CLI and the MCP server, because both go through
`SPD3303X` in `supply.py`.

## Limits

Unset limits default to the hardware maximums (32 V and 3.2 A per channel). Set
them in the environment of the CLI or the MCP server:

| Variable | Effect |
|---|---|
| `SPD3303X_MAX_VOLTS`, `SPD3303X_MAX_AMPS` | Limit both CH1 and CH2 |
| `SPD3303X_CH1_MAX_VOLTS`, `SPD3303X_CH1_MAX_AMPS`, `SPD3303X_CH2_…` | Per-channel limit; overrides the shared one |
| `SPD3303X_CH3_ENABLED` | `0`/`false`/`no`/`off` refuses to switch CH3 on |

- Values above the hardware maximum are clamped to it.
- A malformed value or an unknown `SPD3303X_*` name (a typo such as
  `SPD3303X_MAX_VOLT`) is an error. The MCP server refuses to start, and the
  CLI refuses to run, rather than run without the limit you meant to set.
- In series or parallel mode CH2 copies CH1's setpoints. A CH1 setpoint must
  then satisfy **both** channels' limits.
- A CH1 voltage limit below 32 V also bounds the combined series voltage
  (CH1 + CH2). A CH1 current limit below 3.2 A also bounds the combined
  parallel current.
- CH3's level comes from a front-panel switch (2.5 / 3.3 / 5 V) that cannot be
  read, so CH3 can only be allowed or refused as a whole.

## Caps per project, and approving more

With the MCP server, the limits above act as a **cap** for the project Claude is
working in. Give each project its own (see [mcp-tools.md](mcp-tools.md#caps-per-project)),
with a low default for projects that have none.

If a request goes over the cap, the server asks **you** before doing anything,
through MCP elicitation: Claude Code shows a prompt that Claude itself cannot
answer. This covers a setpoint above the cap, a switch-on whose setpoints are
above it, and CH3 when it is disabled.
- **Decline**, or close the prompt, and nothing changes.
- **Approve**, and the cap rises only as far as that request needs, for only the
  channels it named. A request that breaks several caps, such as volts and amps
  together, is one prompt.
- **How long it lasts:** the approval holds while you work on the powered load.
  It ends once CH1 and CH2 have been on and are all off again, or at
  `spd_all_off`, or when the server restarts. An approval for an output that is
  never switched on lasts until the restart.
- **Where to see it:** `spd_status` shows `cap` (this project's settings) and
  `overrides` (approvals in force).
- **No prompt, no change:** a client that cannot show the prompt gets a refusal.
  The hardware maximums are never offered.

Claude Code hooks can answer elicitation prompts automatically. Do not add one
that answers this server's prompts, or the approval stops being yours.

The CLI has no approval step, because you are the one typing. Its caps come from
the same variables, so to go higher, set them for that command.

## Checks on every change

- **Setpoints** (`set_channel`, `spd_set`, `spd3303x set`):
  - Each value must be finite and non-negative. It is rounded to the supply's
    1 mV / 1 mA grid, and the rounded value is checked against the limits.
  - When volts and amps are given together, **both are validated before either
    is sent**.
  - If the current limit is being lowered, it is sent before the voltage. The
    output therefore never sees the new voltage with the old, higher current
    limit.
  - Each value is read back. A mismatch is an error, because the supply silently
    ignores values it refuses. If the second of two changes fails, the error
    says which one was already applied.
- **Switching on** (`output`, `spd_output`, `spd3303x on`):
  - The live setpoints are read and checked against the limits first, because
    someone at the front panel may have changed them.
  - After `OUTP …,ON` the driver waits for the status register to show the
    output on. It then re-checks the setpoints, to catch a front-panel change
    in the meantime.
  - If confirmation fails or a setpoint now breaks a limit, **`OFF` is sent**,
    and the error tells you to check the front panel.
- **Switching off**: confirmed from the status register. If confirmation fails,
  the error says the state is unknown.
- **All off** (`all_off`, `spd_all_off`, `spd3303x alloff`):
  - Sends OFF to every output even if an earlier command fails, then confirms
    CH1 and CH2.
  - It runs without parsing the limit settings, so a bad setting can never stop
    you switching off.
- **Series/parallel**: refused while CH1 or CH2 is on. CH2 cannot be switched or
  set on its own in those modes (the supply refuses it). The driver says so,
  and confirms both outputs when CH1 is switched.
- **Recall**: refused while CH1 or CH2 is on. If the recall switches an output on
  anyway, everything is switched off, about 0.2 s later. Recalled setpoints
  that break the limits produce a warning, and switching on stays refused
  until they are lowered.

## Concurrency

Every connection, USB or LAN, takes one exclusive lock file
(`$SPD3303X_LOCK_FILE`, default `/tmp/spd3303x.lock`). The CLI and the MCP
server therefore never interleave commands, even when one uses USB and the
other uses LAN. A process waits up to 10 s for the lock.

Within the MCP server, tool calls take an in-process lock with a 20 s timeout.
`spd_measure` with a reading interval releases the supply between readings, so
`spd_all_off` can always get in.

## What this does not protect against

- **The front panel.** Anyone can turn a knob or press a button at any time.
  The driver checks setpoints around every switch-on, but cannot stop a
  change made while an output is already on.
- **Current accuracy.** The limits bound **setpoints**, not what flows. At a 5 mA
  setting this supply delivered 6.8 mA and reported 5.0 mA (see
  [protocol-notes.md](protocol-notes.md)). Leave margin for milliamp-sensitive
  loads.
- **`spd3303x raw`.** It sends any SCPI line unchecked. It is a CLI-only
  diagnostic, and the MCP server has no equivalent.
- **The host.** These are host-side checks. If the computer or connection fails
  while an output is on, the output stays on. The supply has no remote
  watchdog.
- **CH3**, whose state cannot be read back at all.
