# Protocol notes

How a real SPD3303X behaves over its remote interfaces, as observed on one unit
running firmware **1.01.01.03.12R2 V6.3**. These notes explain why the driver
works the way it does; read them before changing `supply.py` or `transport.py`.
Observations were made over USB unless a note says LAN.

## USB

- VID `f4ec`, PID `1430`, product "SPD3000". One USBTMC-488 interface
  (class FE/03/01) with bulk IN `0x81` and bulk OUT `0x01` only. With no
  interrupt endpoint there is no SRQ and no READ_STATUS_BYTE.
- String descriptors are padded with spaces and NUL bytes
  (`"SPD3X…\0\0\0\0"`). The driver strips both.
- No kernel driver claims it on macOS, so libusb can claim interface 0 directly.
  No VISA install is needed.

## Commands and replies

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

## Status register (`SYST:STAT?`)

Returns hex, for example `0x4`. Every bit below has been checked on the hardware:

| Bits | Meaning |
|---|---|
| 0 / 1 | CH1 / CH2 in CC (1) or CV (0) |
| 2-3 | Tracking: `01` independent, `11` series, `10` parallel |
| 4 / 5 | CH1 / CH2 output on |
| 6 / 7 | CH1 / CH2 timer running (programming guide; not exercised) |
| 8 / 9 | CH1 / CH2 waveform display (programming guide; not exercised) |

- An output change shows up within about 0.1 s of `OUTP`.
- The CC bit set exactly when a resistive load needed more than the current
  limit. With nothing connected and a 0 A limit, the channel also reports CC.
- There is no other way to read the tracking mode (`OUTP:TRACK?` does not exist).

## Series and parallel mode

- `OUTP:TRACK 1` selects series and `2` parallel; outputs should be off first.
- CH2's setpoints follow CH1's.
- `OUTP CH1,ON|OFF` switches **both** outputs. `OUTP CH2,…` is refused with
  `-108,Parameter not allowed` and does nothing.
- In parallel mode CH1 reports the combined current and CH2 reads 0 A, and CH2
  shows CC whenever it is on. In series mode each channel reads its own
  values.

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

`*RCL 1` and `*RCL 5` log no error, but left the setpoints unchanged in two tries.
Whether those slots were empty is unknown. `*SAV` has not been tried, because it
overwrites a stored slot.

## LAN

- Raw SCPI socket on TCP **5025**. Behaviour matches USB, apart from the blank
  line after error entries described above.
- The LAN port **only links at 10 Mb/s** (10baseT full duplex). See
  [lan.md](lan.md).
- `IP?`, `MASK?`, `GATE?`, `DHCP?` (reply `DHCP:ON`/`DHCP:OFF`). `IP?` reads
  `0.0.0.0` with DHCP on when there is no link or no lease.
- `DHCP OFF`, `IP a.b.c.d`, `MASK …` and `GATE …` take effect immediately, with
  no restart.
