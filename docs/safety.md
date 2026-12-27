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
| `SPD3303X_MAX_OCP`, `SPD3303X_CH1_MAX_OCP`, `SPD3303X_CH2_MAX_OCP` | Require over-current protection: CH1/CH2 only switch on with OCP at or below this (0.001-3.5 A); see [below](#over-current-protection) |

- Values above the hardware maximum are clamped to it.
- A malformed value or an unknown `SPD3303X_*` name (a typo such as
  `SPD3303X_MAX_VOLT`) is an error. The MCP server refuses to start, and the
  CLI refuses to run, rather than run without the limit you meant to set.
- In series or parallel mode CH2 copies CH1's setpoints. A CH1 setpoint must
  then satisfy **both** channels' limits.
- The combined output uses both channels' terminals. So a voltage limit below
  32 V on **either** channel also bounds the combined series voltage (CH1 +
  CH2), and a current limit below 3.2 A on either channel bounds the combined
  parallel current. With `SPD3303X_CH1_MAX_VOLTS=12`, series mode allows 6 V
  per channel, 12 V across the output.
- The status register names the tracking mode. If it ever reports a pattern
  that is not one of the three modes, setpoint changes and switch-ons are
  refused, since every check depends on the mode.
- CH3's level comes from a front-panel switch (2.5 / 3.3 / 5 V) that cannot be
  read, so CH3 can only be allowed or refused as a whole.

## Caps per project, and approving more

With the MCP server, the limits above act as a **cap** for the project Claude is
working in. Give each project its own (see [mcp-tools.md](mcp-tools.md#caps-per-project)),
with a low default for projects that have none.

If a request goes over the cap, the server asks **you** before doing anything,
through MCP elicitation: Claude Code shows a prompt that Claude itself cannot
answer. How it travels depends on the MCP protocol version the client and server
agree on, and you see the same prompt either way:
- up to 2025-11-25 the server sends the question while the tool call waits;
- from 2026-07-28 the server may not send requests. The call returns the
  question, and the client asks you and makes the same call again with your
  answer. The server keeps what it asked in a sealed token that the client
  carries back. It cannot be read or altered, fits only that tool with the same
  arguments, and counts once. What you approve is what the prompt said, even if
  the supply changed meanwhile; if more is needed by then, you are asked again.
  Answer within 10 minutes: after that, or if the server restarted, the answer is
  refused, nothing changes on the supply, and the request has to be made again.

The server asks for:
- a setpoint above the cap;
- a switch-on whose setpoints are above it;
- a timer step above it, whether being stored or found in a program that is
  about to run;
- CH3 when it is disabled.

One request asks at most four times. If it is still over the cap after the
fourth approval, it fails. Approvals already given in a request stay in force
even when it then fails; `spd_status` shows them.

- **Decline**, or close the prompt, and nothing changes on the supply. A request
  never writes to the supply before its question. Only a JSON `true` approves; an
  answer the server cannot read is not an approval, and the request has to be
  made again.
- **`spd_all_off` cancels open prompts.** A yes to a question asked before it
  grants nothing and runs nothing. Only this server's own `spd_all_off` does
  this: `spd3303x alloff`, the front panel and another session's server do not.
  Nor does switching one output off: a yes to "switch CHn on" still switches it
  on.
- **Approve**, and the cap rises only as far as that request needs, for only the
  channels it named. A request that breaks several caps, such as volts and amps
  together, is one prompt. In series mode the prompt also says what the output
  gets (twice the CH1 voltage), and the approval raises the combined limit to
  exactly that.
- **How long it lasts:** the approval holds while you work on the powered load.
  It ends:
  - once CH1 and CH2 have been on and are all off again. A call that switched
    something on counts, even if the output was off again by the time it
    returned, for example after an OCP trip or a short timer program;
  - at `spd_all_off`, or a change of tracking mode. An approval belongs to
    the mode it was given in: a series approval of 12 V per channel means
    24 V across the output, and must not become 24 V on one channel. So the
    server drops approvals whenever it sees another mode, however the mode
    was changed (`spd_tracking`, a recall, the front panel, the CLI), and a
    change made while a prompt is open means the request is asked again;
  - when the server restarts.

  An approval for an output that is never switched on lasts until one of those.
- **Storing a timer step** above the cap asks once, for that store only. Starting
  the program asks again, because that is what powers the load.
- **Where to see it:** `spd_status` shows `cap` (this project's settings) and
  `overrides` (approvals in force).
- **No prompt, no change:** a client that cannot show the prompt gets a refusal.
  It names the settings in the way, each with the value this request needs it
  to be at least, says that only you can raise the project's
  cap (for a required OCP, it first says to set OCP at or below the required
  level with `spd_ocp`), points to the [command](mcp-tools.md#caps-per-project) to run in your own
  terminal, and tells Claude not to run it. A client that says it can show prompts but then fails to
  may report its own error instead; nothing changes then either.
  The hardware maximums are never offered.

Claude Code hooks can answer elicitation prompts automatically. Do not add one
that answers this server's prompts, or the approval stops being yours.

The CLI has no approval step, because you are the one typing. Its caps come from
the same variables, so to go higher, set them for that command.

**The CLI inside Claude Code.** The cap binds the MCP server, not a shell. If
Claude ran `spd3303x set` or `spd3303x on` through its shell tool, the shell's
limits would apply (often none), and you would not be asked. So when
`CLAUDECODE` is set, as Claude Code sets it for the shells it runs, the CLI
refuses every command that can power a load or raise a setting (`set`, `on`,
`ramp`, `track`, `recall`, `timer set|on`, setting `ocp`, and `raw` lines that
are not a single query). `raw` never sends a line break, which would make
two commands. Reading and switching off still work. To run one of
those yourself from Claude Code's `!` prompt, prefix it with `CLAUDECODE=`.
This is a speed bump, not a lock: see [below](#what-this-does-not-protect-against).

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
  - With expected values (`expect_volts` / `expect_amps`, or `on 1 -v 5 -a 0.2` on
    the command line), the live setpoints must match them, to the 1 mV / 1 mA
    grid, before switching on and again just after. Otherwise the switch-on is
    refused, or undone. This catches a set that went wrong, or a front-panel
    change, between setting the values and switching on. The MCP server tells
    Claude to pass the values it set or confirmed with you. The reply always
    shows the setpoints in force.
  - The live setpoints are read and checked against the limits first, because
    someone at the front panel may have changed them.
  - After `OUTP …,ON` the driver waits for the status register to show the
    output on. It then re-checks the setpoints, to catch a front-panel change
    in the meantime.
  - If the project requires OCP, the channel's live OCP setting must be at or
    below the required level (in parallel mode CH1's, which guards the
    combined output; in series mode each channel's own, since either
    channel's setting trips the series output).
  - If confirmation fails, or a setpoint now breaks a limit or no longer
    matches the expected value, **`OFF` is sent**, and the error tells you to
    check the front panel. This also covers a switch-on whose own command could
    not be confirmed: it may have been carried out anyway.
- **Timer programs** (`timer`, `spd_timer`, `spd3303x timer`): a program switches the
  output on by itself and applies each step's values as setpoints. So:
  - Every step is checked against the limits when it is stored, and all five
    are checked again before the program starts. A step stored from the front
    panel is caught there.
  - After it starts, the steps are checked once more, and the timer and output
    are switched off if any now breaks a limit.
  - Switching an output off only pauses its program, and switching it on
    resumes it. So a switch-on of a channel with a paused program checks the
    program's steps too.
- **Soft start** (`ramp`, `spd_ramp`, `spd3303x ramp`):
  - The target and a required OCP are checked before anything changes (one
    approval prompt if both are in the way), and a paused timer program on the
    channel (on either channel in series or parallel mode) is refused. The
    channel is then set to 0 V with the current limit and switched on through
    the same checks as any switch-on. If one of them fails by then (a change at
    the front panel), the ramp stops with the output off and says so; it does
    not prompt.
  - The voltage then rises in equal steps (at least 1 s each), measured at
    the end of each step. It stops and switches the output off if the current
    passes `abort_amps`, if the channel sits in its current limit at two steps
    in a row (in parallel mode, where the CC flags are unreliable, judged by
    the combined reading), or if the output goes off (an OCP trip).
  - An error during the ramp, or Ctrl-C on the command line (including during
    the switch-on itself), switches the output off.
  - It is refused while "Over current protect!" is on the screen, when every
    command takes ~2 s. It stops, and switches off, if it falls more than 10 s
    behind its planned time. The MCP tool allows at most 60 s, so a ramp
    normally ends within about 75 s, inside the 90 s `spd_all_off` waits for
    the supply. A slow LAN reconnect or a wait for another program's lock
    adds to that, and can make `spd_all_off` give up: then call it again.
- **After switching on**, if reading the setpoints back for the reply fails,
  the reply says the output is on (and was checked) rather than raising an
  error that hides it.
- **Switching off**: confirmed from the status register. If confirmation fails,
  the error says the state is unknown.
- **All off** (`all_off`, `spd_all_off`, `spd3303x alloff`):
  - Sends OFF to every output even if an earlier command fails, then confirms
    CH1 and CH2.
  - Stops any timer program, so that a later switch-on cannot resume it.
  - It runs without parsing the limit settings, so a bad setting can never stop
    you switching off.
- **Series/parallel**: refused while CH1 or CH2 is on, or while a timer
  program is paused. CH2 cannot be switched or
  set on its own in those modes (the supply refuses it). The driver says so,
  and confirms both outputs when CH1 is switched.
- **Recall**: refused while CH1 or CH2 is on. A slot holds setpoints, OCP
  settings, timer steps and the tracking mode. If the recall switches an
  output on anyway (it did not in tests), everything is switched off, about
  0.2 s later. Recalled setpoints that break the limits, or an OCP setting
  above a required level, produce a warning, and switching on stays refused
  until they are fixed. Recalled timer steps are checked when the program
  starts. A recall that changes the tracking mode ends MCP approvals.

## Over-current protection

OCP (`set_ocp`, `spd_ocp`, `spd3303x ocp`) makes the supply switch an output off by
itself when the current reaches the setting. Unlike everything above, it works
without this computer: it still protects the load if the host or the connection
fails. For a fragile load, set it a little above the load's normal draw,
including its inrush. The setting is read back after it is sent.

**A project can require it.** With `SPD3303X_CH1_MAX_OCP=1.5` (or
`SPD3303X_MAX_OCP` for both channels), CH1 only switches on, or starts a timer
program or a soft start, with OCP armed at or below 1.5 A. Above that it is a
cap like any other: the MCP server asks you, and an approval lasts until the
outputs are all off. Raising OCP above the required level is refused while the
output is on (the MCP server asks you), and allowed with it off, so it can be
put back as found. The setting survives a power cycle and so outlives the
session that set it, which is why it is checked at every switch-on.

In parallel mode only CH1's setting counts. Both channels' terminals carry the
combined output there, so CH1's setting must meet the stricter of the CH1 and
CH2 requirements, and raising it past that while the outputs are on asks you.
It acts on CH1's reading, which
there includes up to ~20 mA that never reaches the load (see
[protocol-notes.md](protocol-notes.md#series-and-parallel-mode)), so it can
trip that much early. That matters for milliamp loads only.

At every switch-on the output charges its own capacitance (roughly 1 mF) and
any in the load at the current limit, so a setting below the current limit
can trip with nothing but a resistor connected. `spd_output` warns when OCP
is below the current limit; a soft start avoids the surge.

After a trip the screen shows "Over current protect!" until someone presses
**one front-panel arrow key**. Other keys can switch outputs on. Nothing remote
clears the message. While it shows, every command takes about 2 s, and
`spd_status` usually reports `ocp_message`. It has missed it, so the screen is
the reliable check.

OCP compares against the supply's own current reading, so a setting of a few
mA is as approximate as the reading.

## Concurrency

Each write is followed by `*OPC?`, which the supply answers only once it has
processed the write, so commands never queue up behind a slow one.

Every connection, USB or LAN, takes one exclusive lock file
(`$SPD3303X_LOCK_FILE`, default `/tmp/spd3303x.lock`). The CLI and the MCP
server therefore never interleave commands, even when one uses USB and the
other uses LAN. The CLI waits up to 10 s for the lock and MCP tools 20 s
(`spd3303x alloff` and `spd_all_off` wait 90 s). `spd3303x measure` with an interval releases the
supply between readings. A CLI soft start holds it for the whole ramp (up to
600 s): stop it with Ctrl-C, which switches the output off.

Within the MCP server, tool calls take an in-process lock with a 20 s timeout
(`spd_all_off` waits up to 90 s rather than give up). `spd_measure` with a
reading interval releases the supply between readings, so `spd_all_off` can
always get in.

Over LAN, a connection that fails in any way is dropped, and the next command
opens a new one, retrying for a few seconds. `all_off` sends each OFF twice
if the first attempt fails.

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
- **An agent with a shell.** The cap and approvals bind the MCP server. An
  agent that can run commands can also run Python against this driver, or
  clear `CLAUDECODE` before the CLI, with whatever limits it likes. The MCP
  server's instructions tell Claude not to work around a cap, and the CLI's
  refusal makes doing so a deliberate act, but neither is enforcement. If you
  need that, deny those commands in Claude Code's permission settings (for
  example `Bash(spd3303x:*)` and `Bash(uv run spd3303x:*)` in a project's
  `permissions.deny`), and keep the supply's own OCP set.
- **The host.** These are host-side checks. If the computer or connection fails
  while an output is on, the output stays on. The supply has no remote
  watchdog.
- **CH3**, whose state cannot be read back at all.
