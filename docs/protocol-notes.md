# Protocol notes

How a real SPD3303X behaves over its remote interfaces, as observed on one unit
running firmware **1.01.01.03.12R2 V6.3**. These notes explain why the driver
works the way it does; read them before changing `supply.py` or `transport.py`.
Observations were made over USB unless a note says LAN.

## Command set

Siglent documents the SCPI commands in the remote-control chapter of the
[SPD3303X/X-E Quick Start](https://siglentna.com/download/2512/) (EN_02A). As
the syntax notes there say, only the exact long or short form works: `TIME:SET?`
is accepted, `TIM:SET?` is an unknown query. Every command below was tried on
this unit.

| Command | Notes |
|---|---|
| `*IDN?`, `SYST:VERS?` | Identity; firmware version alone |
| `*SAV n`, `*RCL n` | Memories 1-5 |
| `INST CHn`, `INST?` | The channel the front-panel knob and keys act on |
| `CHn:VOLT v`, `CHn:CURR a` (and `?`) | Setpoints; without `CHn:` they act on the selected channel |
| `MEAS:VOLT?`, `MEAS:CURR?`, `MEAS:POWE?` `[CHn]` | Readings |
| `OUTP CHn,ON/OFF` | CH1, CH2, CH3 |
| `OUTP:TRACK 0/1/2` | Independent / series / parallel (no query) |
| `OUTP:WAVE CHn,ON/OFF` | Waveform graph on the supply's screen |
| `TIME:SET CHn,step,v,a,s`, `TIME:SET? CHn,step`, `TIME CHn,ON/OFF` | Timer program |
| `SYST:ERR?`, `SYST:STAT?` | Error queue, status register |
| `IP`, `MASK`, `GATE`, `DHCP` (and `?`) | LAN settings |
| `CHn:OCP a`, `CHn:OCP?` | **Undocumented.** Over-current protection |
| `OUTP:WAVE? CHn` | **Undocumented.** Waveform graph `ON`/`OFF` |
| `*OPC?`, `*STB?`, `*ESR?` | Not in the guide; answer `1`, `0`, and the standard event register |

Not available remotely: the key lock, the beeper, CH3's level, and any other
`OCP`, `OVP`, lock or local/remote command tried (`SYST:LOC` and `SYST:REM`
are unknown).

## USB

- VID `f4ec`, PID `1430`, product "SPD3000". One USBTMC-488 interface
  (class FE/03/01) with bulk IN `0x81` and bulk OUT `0x01` only. With no
  interrupt endpoint there is no SRQ and no READ_STATUS_BYTE.
- String descriptors are padded with spaces and NUL bytes
  (`"SPD3X…\0\0\0\0"`). The driver strips both.
- No kernel driver claims it on macOS, so libusb can claim interface 0 directly.
  No VISA install is needed.
- The driver starts its USBTMC reply tags at a random value on every connection,
  so that a late reply to an earlier connection is unlikely to match. Whether a
  late reply survives closing and reopening the supply is not verified.
- A reply shorter than its header announces is an error. That the header's size
  field never exceeds the bytes the supply delivers is not verified. With a
  supply chosen by serial number, another one whose serial cannot be read is
  passed over.

## Commands and replies

- `*IDN?` replies `Siglent Technologies,SPD3303X,<serial>,1.01.01.03.12R2 V6.3`.
  The last field is the firmware build and the hardware version, separated by a
  space.
- The supply **never acknowledges a command**.
- An **out-of-range setpoint is silently ignored**: `CH1:VOLT 99` leaves the
  previous value in place and logs nothing in `SYST:ERR?`. That is why every
  setpoint is validated before it is sent and read back afterwards.
- An unknown command logs `-113,Undefined header,<command>`.
- An unknown **query** (`OUTP:TRACK?`, `TIM:SET? CH1,1`) also logs `-113`, but it
  gets **no reply at all**, so the read times out. The driver raises `NoReply`.
  This means "unsupported", not "link down".
- An error-queue entry quotes the offending command *including its newline*,
  so the reply ends in `\n\n`. Over USB the whole reply is one USBTMC message
  and trimming hides this. Over TCP the extra empty line would be read as the
  reply to the next query, shifting every later reply by one. The TCP reader
  skips blank lines.
- Timing: over both USB and LAN, setpoints read back correctly with no delay
  between commands, and queries run at about 500 a second. Twenty CH1
  on/off toggles with no delay never missed a change. Siglent recommends
  100 ms between commands, and users report dropped output changes on LAN
  without it
  ([EEVblog](https://www.eevblog.com/forum/testgear/spd3303x-e-scpi-interface-issues/)),
  so the driver still waits 100 ms after each write.
- `*OPC?` is answered only after every command before it has been processed.
  The driver sends it after each write, so writes can never queue up (see
  over-current protection below, where each write takes 2 s). Normally it
  costs about 1 ms over USB and 50 ms over LAN.

## Status register (`SYST:STAT?`)

Returns hex, for example `0x4`. Every bit below has been checked on the hardware:

| Bits | Meaning |
|---|---|
| 0 / 1 | CH1 / CH2 in CC (1) or CV (0) |
| 2-3 | Tracking: `01` independent, `11` series, `10` parallel |
| 4 / 5 | CH1 / CH2 output on |
| 6 / 7 | CH1 / CH2 timer on (running, or paused with the output off) |
| 8 / 9 | CH1 / CH2 waveform display |

- An output change shows up within about 0.1 s of `OUTP`.
- The CC bit set exactly when a resistive load needed more than the current
  limit. With nothing connected and a 0 A limit, the channel also reports CC.
- There is no other way to read the tracking mode (`OUTP:TRACK?` does not exist).

## Series and parallel mode

- `OUTP:TRACK 1` selects series and `2` parallel; outputs should be off first.
- **Series output: across CH1− and CH2+**, the two outermost terminals (CH1−
  is the leftmost). The supply links CH1+ to CH2− inside, so no jumper is
  needed: with three 1973 Ω resistors from CH1− to CH2+ and nothing else
  connected, current flowed as Ohm's law predicts. A soft start to 30 V per
  channel gave 60.02 V at the output; each channel read its own 30.0 V and
  11.0 mA against 10.14 mA true, the same +0.9 mA error as in independent
  mode. Siglent gives 60 V as the series maximum.
- An external wire from CH1− to CH2+ (series wiring for supplies without the
  internal link) would short CH2 in parallel mode, where CH1− and CH2− are
  joined.
- CH2's setpoints follow CH1's.
- `OUTP CH1,ON|OFF` switches **both** outputs. `OUTP CH2,…` is refused with
  `-108,Parameter not allowed` and does nothing.
- In parallel mode CH1 reports the combined current and CH2 reads 0 A, and CH2
  shows CC whenever it is on. CH1's CC flag is not reliable there either: it
  read CC at 5 mA under a 20 mA limit right after switching on at 10 V, and CV
  during a slow ramp. In series mode each channel reads its own values.
- **CH2's terminals carry the parallel output**: they read the same voltage
  as CH1's. Anything wired to CH2 is powered in parallel mode.
- **In parallel mode CH1's current reading includes current that never
  reaches the load.** Steady state, 100 mA limit, readings 2 s after
  switching on:

  | Load | Mode | 5 V | 10 V | 20 V | 30 V |
  |---|---|---|---|---|---|
  | none | independent | | | 1 mA | |
  | none | parallel | 5 mA | 11 mA | 20 mA | 20 mA |
  | 1973 Ω on CH1 (10.1 mA at 20 V) | independent | | | 11 mA | |
  | 1973 Ω on CH1 | parallel | | | 25 mA | |

  The extra is not a fixed offset (20 mA unloaded, 15 mA with 10 mA flowing at
  20 V). CH2 always flags CC in parallel mode, so the channels probably trade
  current internally. Over-current protection acts on this reading, so in
  parallel mode it can trip up to ~20 mA before the load draws its setting.
  Negligible for amp-level loads; for milliamp loads use independent mode.

## Output capacitance

The outputs charge their own capacitance at the current limit when they switch
on. With only a 2 kΩ resistor on CH1 and a 20 mA limit, CH1 stayed in CC
for 1.2 s while rising to 20 V, which works out at roughly 1 mF. In parallel
mode both channels' capacitance is on the output and the rise was slower
still (11.7 V after 3.5 s at a 20 mA limit). So:
- at switch-on the current runs at the limit until the voltage is reached,
  even with no capacitors in the load, and an OCP setting below the current
  limit can trip on it;
- readings taken in that window show the charging current, not the load's.
  Earlier parallel-mode readings of "2 mA per volt" were this plus the
  internal current above.

## Over-current protection (undocumented command)

- `CHn:OCP <amps>` sets it and `CHn:OCP?` reads it, for CH1 and CH2. The default
  is 3.5 A, above the 3.2 A maximum, so it never trips. The front panel shows
  the same setting under "OCP mode" (hold the Right key).
- Range 0 to 3.5 A on a 1 mA grid. A larger value is silently ignored. **A
  minus sign is dropped**: `CH2:OCP -1` sets 1 A. The driver accepts 0.001 to
  3.5 A, and refuses anything else before sending it.
- When the current reaches the setting, the supply switches the output off by
  itself, within about 0.3 s. It appears to compare against its own current
  reading: at 2.5 mA, which read 0.000 A, a 1 mA setting took a moment longer
  to trip. Treat OCP settings of a few mA as approximate, like the readings.
- **Parallel mode:** CH1's setting guards the combined output and CH2's is
  ignored (CH2 at 2 mA with 5 mA flowing did not trip). It acts on CH1's
  reading, which in parallel mode includes up to ~20 mA that never reaches
  the load (see [Series and parallel mode](#series-and-parallel-mode)). The
  parallel-mode trips at a 20 mA setting came from that plus the output
  capacitance charging, not from the load.
- **Series mode:** either channel's setting trips the series output. With
  three 1973 Ω resistors across CH1− and CH2+ and a soft start towards 30 V
  per channel, a 7 mA setting on CH2 alone, then on CH1 alone, each switched
  the output off at the step after the reading reached 7 mA (18 V per
  channel, 36 V at the load). Both outputs went off, status `0xc`.
- Right after a trip the status register shows the output off with its CC bit
  still set (`0x5` for CH1). In independent mode any OFF command clears that
  bit. After a parallel-mode trip both CC bits stayed set (`0xb`, then `0x7`
  after returning to independent mode) until the message was cleared.
- The screen then shows **"Over current protect!"** until someone presses a
  front-panel arrow key once. No remote command clears it: tried `*CLS`, OFF to
  every output, OCP and setpoint changes, channel selection, the waveform
  display, `TIME CH1,OFF`, `OUTP:TRACK 0`, and switching CH1 on and off again.
  Pressing other keys can switch outputs on, so press one arrow key.
- While the message shows, the supply still takes commands, and outputs can
  still be switched on. But it takes **about 2 s to process each write**,
  while a query that doesn't follow a write still answers at once. The driver
  uses that difference to detect the message: it times one write that changes
  nothing (re-selecting the selected channel). `spd_status` reports
  `ocp_message` when that write takes more than 1 s, or when an output is off
  with its CC bit set. **The detection can miss the message:** after two
  parallel-mode trips it reported none while the user saw it on screen. The
  screen is the reliable check.
- The message appears at once, also in parallel mode, and has no prompt.

## What survives a power cycle

Set to marker values, switched off at the power switch and on again:

| Kept | Reset |
|---|---|
| OCP settings, CH1 and CH2 | Waveform display (off) |
| Voltage and current setpoints | Selected channel (CH1) |
| Timer steps | Outputs (off) |
| LAN settings (static address, DHCP off) | |

The LAN link took about 15 s to come back after switch-on. OCP settings
outlive the session that set them, so a project that relies on OCP has to
check the live setting at every switch-on, which the driver does.

## Timer

- Five steps per channel, each a voltage, a current limit and a duration in
  whole seconds (0-10,000). Fractions are truncated (2.7 s is stored as 2 s).
  Values above 32 V, 3.2 A or 10,000 s are refused with `-108` and the step is
  unchanged.
- **Every valid `TIME:SET` logs `-103,Invalid separator,TIME:SET`**, although the
  step is stored. The driver removes that entry from the error queue.
- `TIME CHn,ON` **switches the output on by itself**. It sets the channel's
  setpoints to 0, then to each step's values in turn. After the last step with
  a duration it switches the output off and clears the timer bit. The
  setpoints stay at the last step's values. The guide says the timer works
  only in independent mode.
- `TIME CHn,OFF` stops the program and switches the output off.
- `OUTP CHn,OFF` only **pauses** a running program: the output goes off and the
  timer bit stays set (`0x44`). `OUTP CHn,ON` then **resumes** it, moving on to
  the next step. So the driver checks a paused program's steps before any
  switch-on, and `all_off` stops timers.
- The first `MEAS:VOLT?` after a timer starts can return a stale value (once
  20 V, from an earlier test, with nothing flowing).
- More generally, readings in the first few hundred ms after an output switches
  on can lag: over USB, three readings 0.2 s apart averaged 2.0 V for a 3 V
  setpoint, because the first came before the output had risen. Wait about a
  second before measuring.

## Waveform display and channel selection

- `OUTP:WAVE CHn,ON` shows a scrolling voltage/current graph on the supply's own
  screen; status bits 8/9 and `OUTP:WAVE? CHn` follow it. Sending the state it
  is already in logs `-108`. No waveform data can be read remotely.
- `INST CHn` changes which channel the front-panel knob edits. While
  "Over current protect!" was on screen, `INST CH2` read back as CH1. CH2 was
  selected once the message had been cleared with the Left key. Whether the
  supply applied it late or the key press moved it is not known.

## CH3

- CH3 has no bit in `SYST:STAT?` and no query, so its state cannot be read
  back. `OUTP CH3,ON|OFF` does switch it: the front-panel indicator follows.
- Its level (2.5 / 3.3 / 5 V) comes from a front-panel switch and cannot be read
  remotely either.

## Measurement accuracy at low current

Checked with 2 kΩ, 1 W resistors on CH1 (1973.4 Ω on an LCR meter) and CH2. The
supply's own voltage reading, good to a few mV, served as the reference:

| Channel | Set | Mode | Volts | Actual current | Current read |
|---|---|---|---|---|---|
| CH1 | 10 V / 20 mA | CV | 9.995 | 5.07 mA | 5 mA |
| CH1 | 20 V / 20 mA | CV | 19.999 | 10.13 mA | 11 mA |
| CH1 | 20 V / 5 mA | CC | 13.424 | **6.80 mA** | **5.0 mA** |
| CH2 | 20 V / 5 mA | CC | 13.408 | ~6.7 mA | 5.0 mA |

- The current reading has 1 mA resolution. In CV it was right to within about
  1 mA; CH2's read about 1 mA high.
- **In CC at a 5 mA limit the supply delivered about 1.8 mA more than set, and
  reported the setpoint.** At a few mA, treat both the current limit and the
  current reading as approximate. Measure with a meter if it matters.

## Memories

Verified with marker values (`*SAV n`, everything changed, `*RCL n`):

| A slot holds | A slot does not hold |
|---|---|
| CH1 and CH2 setpoints | Output states: a slot saved with CH1 on recalls with it off |
| CH1 and CH2 OCP settings | Waveform display |
| Timer steps | Selected channel |
| Tracking mode (series recalled from independent) | |

- All five slots were empty on this unit: recalling an empty slot changes
  nothing and logs no error.
- `*SAV 0`, `*SAV 6`, `*RCL 0` and `*RCL 6` log no error either. The driver
  only sends 1-5.
- Because a recall can change the tracking mode, the MCP server ends approvals
  when it does, as `spd_tracking` does, and also when a recall fails after it
  was sent.

## LAN

- Raw SCPI socket on TCP **5025**. Behaviour matches USB, apart from the blank
  line after error entries described above. TCP 111 (the VXI-11 port mapper)
  is also open, and EasyPower uses VXI-11; there is no web server.
- **One connection at a time.** Closing a connection that sent nothing, then
  opening a new one within about 0.2 s, gets the new one reset. A connection
  opened while the supply is still busy with a dropped one is also reset. So
  the driver opens the socket at the first write, checks each new connection
  answers `*OPC?` (retrying for a few seconds), and after a missed reply drops
  the connection, so that a late reply cannot be read as the answer to the
  next query. A new connection is used only after a reply line that is exactly
  `1` to that `*OPC?`; other lines received before it are dropped. Whether the
  supply ever delivers an old reply on a new connection is not verified.
- The LAN port **only links at 10 Mb/s** (10baseT full duplex). See
  [lan.md](lan.md).
- `IP?`, `MASK?`, `GATE?`, `DHCP?` (reply `DHCP:ON`/`DHCP:OFF`). `IP?` reads
  `0.0.0.0` with DHCP on when there is no link or no lease.
- `DHCP OFF`, `IP a.b.c.d`, `MASK …` and `GATE …` take effect immediately, with
  no restart.
