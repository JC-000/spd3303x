## A4
- target: docs/safety.md, "Checks on every change" > "Switching off"
- no longer true: "If confirmation fails, the error says the state is unknown."
- now true: When CH1 or CH2 is switched off, OFF is sent even if the status register cannot be read first, and it is sent a second time if the supply does not acknowledge it, except when the supply cannot be reached over the LAN: then nothing is repeated or read back, the call fails at once and says the supply could not be reached and that OFF was not delivered (or, after an earlier attempt that may have left the computer, that it was not acknowledged). The longest this holds the lock is about 31 s over a dead LAN (55 s if the supply accepts connections but does not answer; about 200 s only if the link keeps failing and recovering). Interrupting (Ctrl-C) a switch-off while the status is first read still sends OFF. If the switch-off cannot be confirmed, the error says whether OFF was acknowledged (or may not even have been sent) and that the output's state is unknown. In series or parallel mode, a request to switch CH2 off that could not read the mode beforehand says that this OFF did nothing: switch CH1 off.
- not verified on hardware: all of it (tested against the simulated supply only).

## B2
- target: docs/safety.md, "Checks on every change" > "Switching off"
- no longer true: nothing; this is an addition.
- now true: A status that names no known tracking mode is never taken as "off": the switch-off or all-off fails instead.
- not verified on hardware: whether the supply always answers the status query with a 0x prefix (X6); no rule relies on it.

## A5
- target: docs/safety.md, "Checks on every change" > "Switching on"
- no longer true: "This also covers a switch-on whose own command could not be confirmed" without exception for what the error says about CH3.
- now true: CH3 has no status bit. If its switch-on cannot be confirmed, or is interrupted, OFF is sent, and (unless interrupted) the error says that CH3 may be on (check its indicator) and whether OFF was acknowledged (or may not even have been sent). A CH3 switch-off is sent twice if the first is not acknowledged.
- not verified on hardware: all of it.

## B12
- target: docs/safety.md, "All off" and "Concurrency"
- no longer true: "`all_off` sends each OFF twice if the first attempt fails." and "Sends OFF to every output even if an earlier command fails"
- now true: All-off sends each command twice if the first attempt fails, except one that finds the supply unreachable over the LAN, which is not repeated while the supply stays unreachable. An OFF (CH1, CH2, CH3 or a timer stop) that was not acknowledged is sent again as soon as a later command gets through, and the status is then read again. All-off gives up only while the supply is unreachable: once two commands in a row have found it so and 20 s have passed, no further command is started. With the default timeouts that is after about 30 s with the cable out (under 55 s if the supply accepts connections but does not answer; longer if replies are lost before that). It then frees the lock, lists what was not sent, names every output and timer whose OFF was never acknowledged, and suggests switching off through another connection (USB) or at the front panel. A link that returns just after all-off has given up gets nothing more: run it again.
- not verified on hardware: all of it, including the time.

## B17
- target: docs/safety.md, "Timer programs"
- no longer true: nothing; this is an addition.
- now true: A switch-on with expected values is refused, with nothing sent, while a channel being switched has its timer bit set: a paused program resumes at another step, so the values could not hold. Stop the timer first, or switch on without expected values.
- not verified on hardware: that the resume moves on a step (X4).

## B19
- target: docs/safety.md, "Checks on every change" > "Switching on"
- no longer true: nothing; this is an addition.
- now true: Expected values are refused only when switching CH3 on; a CH3 switch-off ignores them.

## C3
- target: docs/safety.md, "Checks on every change" > "Switching on"
- no longer true: nothing; this is an addition.
- now true: If the output is already on and the setpoints differ from the expected values, the error says it was left on. In series mode naming an over-current trip by either channel's setting is a best effort: it is reported only if the supply leaves the CC flag set; otherwise the error just says the output reads off. A failed OFF is reported with it. Interrupting (Ctrl-C) at any point after the ON command has been sent, until the call returns, sends OFF and reads it back.
- not verified on hardware: that a series-mode trip leaves the CC flag on the tripping channel (docs/protocol-notes.md records status 0xc, both CC bits clear, after series trips): needs a bench check (BENCH X9).

## C8
- target: docs/safety.md, "Timer programs"
- no longer true: nothing; this is an addition.
- now true: Switching off a channel whose timer program is running returns a note that the program is paused, not stopped.
