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
  `SPD3303X_MAX_VOLT`) is an error. So is a limit or OCP variable that is set
  but empty, or only spaces: give a number, or remove it. (`SPD3303X_HOST`,
  `SPD3303X_SERIAL`, `SPD3303X_TRANSPORT` and `SPD3303X_LOCK_FILE` may be
  empty, which means not set.) The MCP server refuses to start, and the CLI refuses to run, rather
  than run without the limit you meant to set. The exceptions are the commands
  that only switch off: see [Checks on every change](#checks-on-every-change).
- In series or parallel mode CH2 copies CH1's setpoints. A CH1 setpoint must
  then satisfy **both** channels' limits.
- The combined output uses both channels' terminals. So a voltage limit below
  32 V on **either** channel also bounds the combined series voltage (CH1 +
  CH2), and a current limit below 3.2 A on either channel bounds the combined
  parallel current. With `SPD3303X_CH1_MAX_VOLTS=12`, series mode allows 6 V
  per channel, 12 V across the output.
- In series mode the output allows 60 V at most, so 30 V per channel. A higher
  setpoint, live setpoint or paused timer step is refused outright: no approval
  can exceed it. Independent and parallel mode allow 32 V per channel. Whether
  the supply itself refuses more than 30 V per channel in series mode is not
  verified on hardware.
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

On both, a prompt can be answered for 60 minutes, and says so; time the
computer sleeps counts. A later yes is refused, nothing changes on the supply,
and the request has to be made again. So is an answer to a question from before
the server restarted. On the older protocol an unanswered prompt leaves the
call waiting.

The server asks for:
- a setpoint above the cap;
- a switch-on whose setpoints are above it;
- a timer step above it, whether being stored or found in a program that is
  about to run;
- where OCP is [required](#over-current-protection): a switch-on, soft start
  or timer start with OCP set above the required level, and raising OCP above
  it while the output is on;
- CH3 when it is disabled.

The prompt says what was asked and which limit it breaks. It also says whether
the channel (both, in series or parallel mode) is on or off and what it is set
to, and for a change to a live output that the load gets it at once; if that
cannot be read it says so, and CH3's state can never be read. This describes
the moment of asking: an output switched on after that is changed live by your
yes.

One request asks at most four times. If it is still over the cap after the
fourth approval, it fails. Approvals already given in a request stay in force
even when it then fails; `spd_status` shows them.

- **Decline**, or close the prompt, and nothing changes on the supply. A request
  never changes anything on the supply before its question. (A soft start
  re-sends the current channel selection to time a write, which is how it
  detects "Over current protect!", and refuses before asking if the message
  shows.) Only a JSON `true` approves; an answer the server cannot read is not
  an approval, and the request has to be made again.
- **`spd_all_off` cancels open prompts.** A yes to a question asked before it
  grants nothing and runs nothing. Only this server's own `spd_all_off` does
  this: `spd3303x alloff`, the front panel and another session's server do not.
  Nor does switching one output off: a yes to "switch CHn on" still switches it
  on, and a soft start you approve after the switch-off still starts.
- **`spd_all_off` also cancels waiting requests**: those made before it that
  are still waiting for the supply and would set a setpoint or OCP, switch on,
  store a timer step, start a timer or soft start, recall a memory or change
  the tracking mode. Waiting `spd_save`, `spd_display`, `spd_lan_config` and
  read-only calls still run.
- **Approve**, and the cap rises as far as that request needs, for the
  channels it named. Limits are per quantity, so any combination within the new
  limits is then allowed, not only the values you were asked about. The prompt
  states what will be open, including approvals already in force: for example
  "CH1 up to 12 V and up to 3 A, in any combination", the series or parallel
  total, or an OCP level. In series and parallel mode a raised setpoint limit
  states both channels and the total, and in parallel mode an OCP level is
  stated for CH1, whose setting guards the output. A request that breaks
  several caps, such as volts and amps together, is one prompt. If another
  approval is given while a prompt is open, so that the two would open more
  than either said, the later yes is refused, nothing is run and the request
  has to be made again.
- **How long it lasts:** the approval holds while you work on the powered load.
  It ends:
  - once CH1 or CH2 has been on and both are off again. A call that switched
    something on counts, even if the output was off again by the time it
    returned, for example after an OCP trip or a short timer program;
  - at `spd_all_off`;
  - at a change of tracking mode. An approval belongs to the mode it was given
    in: a series approval of 12 V per channel means 24 V across the output, and
    must not become 24 V on one channel. So the server drops approvals whenever
    it sees another mode, however the mode was changed (`spd_tracking`, a
    recall, the front panel, the CLI), and a change made while a prompt is open
    means the request is asked again;
  - when a `spd_recall` fails after the recall command was sent. A recall that
    is refused before anything is sent, or that leaves the mode as it was,
    keeps approvals, and they apply to the recalled values as the cap does;
  - when the server restarts.

  An approval for an output that is never switched on lasts until one of the
  others. If the status cannot be read at the start of a call, approvals do not
  count for that call (they are kept). An approval used up where the server
  cannot see it (on and off again between two calls, at the front panel, by the
  CLI or by another server) stays in force.
- **CH3:** an approval to switch CH3 on covers that one switch-on, and is never
  listed under `overrides`. Where CH3 is disabled, every switch-on of it asks.
- **Storing a timer step** above the cap asks once, for that store only. Starting
  the program asks again, because that is what powers the load.
- **Where to see it:** `spd_status` shows `cap` (this project's settings) and
  `overrides` (approvals in force).
- **No prompt, no change:** a client that cannot show the prompt gets a refusal.
  It names the settings in the way (a volts or amps limit with the value this
  request needs it to be at least; a required OCP by name only), says that only
  you can raise the project's cap, which is set in the client's MCP server
  configuration (for a required OCP, it first says to set OCP at or below the
  required level with `spd_ocp`), points to the Claude Code
  [command](mcp-tools.md#caps-per-project) to run in your own terminal, and
  tells Claude not to run it. A client that says it can show prompts but then fails to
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

## Which link, and which supply

Each CLI command and each MCP tool call opens the supply over one link, chosen
then ([README](../README.md#connecting)), and stays on it. The exception is a
long series of readings (`spd_measure` with an interval, CLI `measure` with an
interval or more than 100 readings), which reopens the supply between readings
or batches and chooses again each time, so one result can mix links.

- **Switching between USB and LAN by itself needs a serial.** Only with both
  `SPD3303X_HOST` and `SPD3303X_SERIAL` does the choice depend on what is on
  USB. Without a serial there is no telling that a supply on USB is the one at
  the host, so the LAN is used.
- **No fallback.** A failure to list USB, to open a listed supply, or of the
  link part-way, fails the call. The other link is not tried, for switching off
  either. A later call chooses again.
- **Identity check on the LAN.** On every connection, the first one and each one
  re-opened after a lost reply or a dropped link, `*IDN?` is asked right after
  the connection check (`*OPC?`). What it answers decides what is sent:

  | `*IDN?` | Switch-offs | Everything else |
  |---|---|---|
  | an SPD3303X, with the serial if one is set | sent | sent |
  | a whole identity naming another model or serial | refused | refused |
  | no reply, or not a whole identity (cut short, a stale reply, an empty field) | sent, and the result says the identity could not be confirmed | refused |

  A whole identity is exactly four comma-separated fields, maker, model, serial
  and version, all non-empty, with a maker that is not a number (an error-queue
  line starts with one). A switch-off
  is all off, output off, timer off, and the clean-up OFF after a failed
  switch-on or a stopped soft start, with the status reads that confirm it. A
  unit found to be another one stays refused for the rest of the call. An
  unconfirmed one is asked again by the next command that is not a switch-off;
  a switch-off does not ask a second time, so a silent `*IDN?` delays it by one
  reply timeout (5 s). Python code that builds `TcpTransport` itself gets no
  check.
- **Without a serial** the first SPD3303X identified in a session is the one:
  if a re-opened connection names another serial, everything is refused, as
  above.
- **Approvals** are kept across a change of link: with a serial set, both links
  are the same confirmed unit.
- **Settings are checked at once.** Spaces around `SPD3303X_HOST` and
  `SPD3303X_SERIAL` are dropped. A serial with a space inside, a host that
  cannot be parsed (a bad port, no address), a bad `SPD3303X_TRANSPORT`, or
  `--transport usb` with `--host`, stops the MCP server at startup and every CLI
  command that opens the supply, switch-offs included. With the transport set to
  `usb` the host is not looked at. `--transport` on the command line overrides a
  bad variable.

## Checks on every change

Switching off never depends on the limit settings: `spd3303x alloff`, `off` and
`timer N off` run without parsing them, and so does `spd_all_off`, so a bad
setting cannot stop you switching off with these.

- **Setpoints** (`set_channel`, `spd_set`, `spd3303x set`):
  - Each value must be finite and non-negative. It is rounded to the supply's
    1 mV / 1 mA grid, and the rounded value is checked against the limits.
  - When volts and amps are given together, **both are validated before either
    is sent**. Both setpoints are read once before writing.
  - If the current limit is being lowered, it is sent before the voltage. The
    output therefore never sees the new voltage with the old, higher current
    limit.
  - Each changed value is read back. A mismatch is an error, because the supply
    silently ignores values it refuses. If a change cannot be confirmed, the
    error says it may have been applied and to read it back. Either error names
    any change already applied.
- **Switching on** (`output`, `spd_output`, `spd3303x on`):
  - With expected values (`expect_volts` / `expect_amps`, or `on 1 -v 5 -a 0.2` on
    the command line), the live setpoints must match them, to the 1 mV / 1 mA
    grid, before switching on and again just after. Otherwise the switch-on is
    refused, or undone. This catches a set that went wrong, or a front-panel
    change, between setting the values and switching on. The MCP server tells
    Claude to pass the values it set or confirmed with you. The reply always
    shows the setpoints in force. If the output was already on and the setpoints
    differ, the error says it was left on. CH3's level cannot be read, so
    expected values are refused when switching CH3 on (and ignored when
    switching it off).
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
    matches the expected value, **`OFF` is sent** to CH1 or CH2, read back, and
    sent once more if the output still reads on. The error says whether it reads
    off, still reads on, or could not be read.
    This also covers a switch-on whose own command could not be confirmed: it
    may have been carried out anyway. Where the output
    reads off with its CC flag set, the error says that over-current protection
    cut it. In series mode, with either channel's setting able to trip, naming
    the trip is a best effort: the status recorded after series trips had both CC
    flags clear ([protocol-notes.md](protocol-notes.md#over-current-protection-undocumented-command)),
    so expect the error only to say that the output reads off.
  - Ctrl-C at any point after the ON command has been sent, until the call
    returns, sends OFF to CH1 or CH2 and reads it back.
  - CH3 has no status bit. If its switch-on cannot be confirmed, or is
    interrupted, OFF is sent, and (unless interrupted) the error says that CH3
    may be on (check its indicator) and whether OFF was acknowledged.
- **Timer programs** (`timer`, `spd_timer`, `spd3303x timer`): a program switches the
  output on by itself and applies each step's values as setpoints. So:
  - Every step is checked against the limits when it is stored (against the
    independent-mode limits), and all five are checked again before the program
    starts. A step stored from the front panel is caught there.
  - After it starts, the steps are checked once more. If any now breaks a limit,
    or the start cannot be confirmed, the timer is stopped and the output
    switched off and read back; if it cannot be read back as off, the error
    says so. Ctrl-C while the start is being confirmed stops the timer and
    switches the output off, without waiting for confirmation.
  - Switching an output off only pauses its program, and switching it on
    resumes it; the reply to such a switch-off says the program is paused, not
    stopped. So a switch-on of a channel with a paused program checks the
    program's steps too, against the limits of the present tracking mode.
  - A switch-on with expected values is refused while a channel being switched
    has a program paused or running: a paused program resumes at another step
    (not re-checked on hardware), so the values could not hold. Stop the timer
    first, or switch on without expected values.
  - Stopping a program (`timer` off) sends `TIME CHn,OFF` and `OUTP CHn,OFF`
    and confirms from the status that the timer and output are off (both outputs
    in series or parallel); if they still read on, both are sent once more. It
    succeeds only if they read back as off. OFF is also sent if the status
    cannot be read first.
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
  - A stop or an error during the ramp switches the output off and reads it
    back (both outputs in series or parallel). If it cannot be read back as
    off, the call is an error that says so: it could not be read, or it still
    reads on. Ctrl-C and a cancelled call read it back and send it again in the
    same way, though no reply reports the outcome.
  - An error that leaves a soft start means the ramp did not complete. If it
    completes and only reading the setpoints back fails, the result is a
    success with a warning that the output is ON at the target. A completed
    result also warns if the channel was in current limit at the last step, and
    a result notes an `abort_amps` above the current limit (twice the limit in
    parallel mode) that could not have stopped the ramp. `steps` is 2 to 200.
  - It is refused while "Over current protect!" is on the screen, when every
    command takes ~2 s. It stops, and switches off, if it is still running
    10 s after its planned end (the last step is not stopped for lateness).
  - **Through MCP** a running soft start stops, and its output is switched off,
    when the call is cancelled, the client disconnects, the server gets SIGTERM,
    SIGINT or SIGHUP (a closed terminal), `spd_all_off` is called, or
    `spd_output` or `spd_timer` with `on`
    false is called for the ramp's channel (either of CH1 and CH2 in series or
    parallel mode; CH3 does not count). What a real client sends when you press
    Esc or quit it is not verified: `spd_all_off` is the way to stop a ramp.
    A switch-on already started is allowed to finish, even if its ON has not
    been sent yet: a ramp's output comes on at 0 V and is then switched off,
    while an `spd_output` switch-on stays on. After the ramp's last check, just
    before it ends, a cancel, disconnect or shutdown is too late: the output
    stays on at the target and nobody gets the result. An output that was on
    before the call stays on.
  - **From the command line**, Ctrl-C, SIGTERM and a closed terminal (SIGHUP),
    also under `nohup`, stop `spd3303x ramp` and switch the output off. They
    are handled the same way during `on` and `timer N on`. The command exits
    with status 130 and says that the output may still be ON: check with
    `spd3303x status` or the front panel. After the first of these signals,
    further ones are ignored while the command switches off. An interrupt does
    not always switch off: one that arrives after the switch-on (or the whole
    soft start) has finished, while the result is printed, leaves the output on,
    and OFF cannot reach a supply that has stopped answering.
  - Python callers can pass `ramp` a `check` function that raises to stop it.
    It is called before the first write, before each step and at least every
    0.2 s of a step's wait; if the output is already on, OFF is sent to it.
  - The MCP tool allows at most 60 s, so that one tool call does not hold the
    supply longer than a client is likely to wait. No progress is reported
    during the ramp: a client that cancels a call at its request timeout stops
    the ramp.
- **After switching on**, if reading the setpoints back for the reply fails,
  the reply says the output is on (and was checked) rather than raising an
  error that hides it.
- **Switching off** (`output`, `spd_output`, `spd3303x off`):
  - For CH1 and CH2, OFF is sent even if the status register cannot be read
    first, and a second time if the supply does not acknowledge it; the status
    is then read to confirm. A CH3 OFF is also sent twice if need be, but cannot
    be confirmed.
  - If it cannot be confirmed, the error says whether OFF was acknowledged (or
    may not even have been sent) and that the output's state is unknown. In
    series or parallel mode, a request to switch CH2 off that could not read
    the mode beforehand says that this OFF did nothing: switch CH1 off.
  - If the supply cannot be reached over the LAN, nothing is repeated or read
    back: the call fails and says that the supply could not be reached and that
    OFF was not delivered (or, after an earlier attempt that may have left the
    computer, was not acknowledged). The driver (and so the CLI) holds the lock
    for about 31 s at most over a dead LAN (55 s if the supply accepts
    connections but does not answer; about 200 s only if the link keeps failing
    and recovering). Through MCP with an approval in force, the server also
    reads the status before and after: two more connection attempts, about 15 s
    each with the cable out (27 s if the supply accepts connections but does not
    answer), and the first of them comes before OFF is tried.
  - Ctrl-C while the status is first read still sends OFF.
  - A status that names no known tracking mode is never taken as "off".
- **All off** (`all_off`, `spd_all_off`, `spd3303x alloff`):
  - Sends OFF to every output even if an earlier command fails, then confirms
    CH1 and CH2. A status that names no known tracking mode fails the
    confirmation.
  - Stops any timer program, so that a later switch-on cannot resume it.
  - Each command is sent twice if the first attempt fails, except one that
    finds the supply unreachable over the LAN, which is not repeated while it
    stays unreachable. An OFF (CH1, CH2, CH3 or a timer stop) that was not
    acknowledged is sent again as soon as a later command gets through, and the
    status is read again.
  - It gives up only while the supply is unreachable: once two commands in a
    row have found it so and 20 s have passed, no further command is started.
    With the default timeouts the driver (and so the CLI) does that after about
    30 s with the cable out (under 55 s if the supply accepts connections but
    does not answer; longer if replies are lost before that). Through MCP with
    an approval in force, the server first reads the status: one more
    connection attempt, about 15 s (27 s), before the first OFF is tried. It
    then frees the lock and names what was
    not sent and every output and timer whose OFF was never acknowledged:
    switch off over another connection (USB) or at the front panel. A link that
    returns after it has given up gets nothing more: run it again.
- **Series/parallel**: a change of mode is refused while CH1 or CH2 is on, or
  while a timer program is paused. With the MCP server it ends approvals. CH2
  cannot be switched or set on its own in those modes (the supply refuses it).
  The driver says so, and confirms both outputs when CH1 is switched.
- **Recall**: refused while CH1 or CH2 is on, or while either channel's timer
  program is paused. A slot holds setpoints, OCP settings, timer steps and the
  tracking mode.
  - The setpoints, OCP settings, timer steps and mode are read before and after.
    If nothing differs, the reply says the memory may be empty, or holds the
    settings already in force.
  - If the recall switches an output on anyway (it did not in tests), everything
    is switched off, CH3 included, about 0.2 s later.
  - If anything fails once the recall command has been sent, or it is
    interrupted, CH1 and CH2 are switched off as a precaution and CH3, which a
    recall does not change, is left as it is. After a failure the error says
    what was sent and whether CH1 and CH2 read back as off, and says the recall
    "could not be confirmed" when the supply never acknowledged it.
  - Recalled setpoints that break the limits, or an OCP setting above a required
    level, produce a warning. Switching on is then refused, or asks for approval
    where you can allow it (MCP server), until the settings are corrected. What
    no approval can allow (above 30 V per channel in series, OCP of 0 A where
    OCP is required) is refused by both the server and the CLI. Recalled timer
    steps are checked when the program starts.
  - Whether a paused timer program survives a recall is not verified on
    hardware, which is why a recall is refused while one is paused.

## Over-current protection

OCP (`set_ocp`, `spd_ocp`, `spd3303x ocp`) makes the supply switch an output off by
itself when the current reaches the setting. Unlike everything above, it works
without this computer: it still protects the load if the host or the connection
fails. For a fragile load, set it a little above the load's normal draw,
including its inrush. The setting is read back after it is sent.

**A project can require it.** With `SPD3303X_CH1_MAX_OCP=1.5` (or
`SPD3303X_MAX_OCP` for both channels), CH1 only switches on, or starts a timer
program or a soft start, with OCP armed at or below 1.5 A. Above that it is a
cap like any other: the MCP server asks you, and the approval ends as
[any other does](#caps-per-project-and-approving-more). Raising OCP above the required level is refused while the
output is on (the MCP server asks you), and allowed with it off, so it can be
put back as found. The setting survives a power cycle and so outlives the
session that set it, which is why it is checked at every switch-on. The
requirement covers CH1 and CH2 only, not CH3: lock that with
`SPD3303X_CH3_ENABLED=0`.

Where OCP is required, a setting that reads 0 A does not count as armed:
switch-on, soft start and timer start are refused, with no approval. Whether
0 A trips at once or never is not verified on hardware.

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
other uses LAN. Where the link depends on what is on USB, the lock is taken
before USB is listed and held by the link chosen, so no other process can get
in between. The CLI waits up to 10 s for the lock (`spd3303x alloff` 90 s).
`spd3303x measure` with an interval releases the supply between readings, and
without one after every 100 readings. A CLI soft start holds it for the whole
ramp (up to 600 s): stop it with Ctrl-C (SIGTERM and SIGHUP work too), which
switches the output off.

Within the MCP server, tool calls take an in-process lock with a 20 s timeout.
The switch-offs (`spd_all_off`, and `spd_output` or `spd_timer` with `on` false)
wait up to 90 s rather than give up, and run on their own worker threads; the
server does not limit the number of threads for the other calls, so that many
slow or waiting calls cannot keep a stop from being read and started.
`spd_measure` with a reading interval releases the supply between readings.
A call then waits for the lock file with the same limit again, so with another
process also holding the supply it can take up to about 40 s (180 s for a
switch-off) before it fails. If a switch-off, `spd_all_off` included, fails
because the supply is busy or in use by another process, call it again.

`spd_all_off`, or a switch-off of the ramp's channel (either of CH1 and CH2 in
series or parallel mode), stops a soft start running in the same server, within
about a second, and then does its own switching off; the ramp's reply is an
error.
A ramp in another process (the CLI, another server) is not stopped this way:
a CLI ramp needs Ctrl-C.

Requests that would set a setpoint or OCP, switch on, store a timer step or
start a timer or soft start do not run if they are cancelled, or the server is
shutting down, while they wait for the supply. A switch-off still does. Waiting
`spd_tracking`, `spd_save`, `spd_recall`, `spd_display` and `spd_lan_config`
calls are not stopped by a cancel or a shutdown and may still run.

Over LAN, a connection that fails in any way is dropped, and the next command
opens a new one, retrying for a few seconds.

## What this does not protect against

- **The front panel.** Anyone can turn a knob or press a button at any time.
  The driver checks setpoints around every switch-on, but cannot stop a
  change made while an output is already on.
- **Anyone on the network.** The supply's LAN port (SCPI on TCP 5025) has no
  password that this driver knows of: the driver sends plain commands with no
  credentials. So anyone who can reach that port can presumably switch outputs
  (inferred, not tried), outside this software's caps and lock. Use a trusted
  network.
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
  watchdog. SIGKILL and a crash cannot be handled, so even a ramp's output can
  stay on. On SIGTERM, SIGINT or SIGHUP the MCP server waits at most 12 s for the call
  that holds the supply, so a supply that has stopped answering can leave the
  output on, and a switch-off still waiting for the supply at shutdown may not
  run. The server does not switch off outputs that were on before.
- **A computer that sleeps during a soft start.** The supply stays at the step
  it had reached, with the output on, and the ramp's lateness check may not
  notice the pause (not verified).
- **CH3**, whose state cannot be read back at all.
