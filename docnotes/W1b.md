## B1
- target: docs/safety.md, "Soft start" and "Timer programs"
- no longer true: any sentence saying that an output "has been switched off" after a stop on the strength of the OFF command alone, or that a ramp whose switch-off failed returns a result.
- now true: After a soft start stops or fails, or a timer start fails, the driver sends OFF and confirms it from the status (both channels in series or parallel). If the output cannot be read back as off, the call is an error that says so (it could not be read back, or it still reads on). Ctrl-C and cancellation send OFF without waiting for confirmation.
- not verified on hardware: whether the supply ever drops an OFF (X1).

## A6
- target: docs/safety.md, "Soft start"
- no longer true: nothing; the code now does what the doc says.
- now true: An error that leaves a soft start means the ramp did not complete. If the ramp completes and only the read-back of the setpoints fails, the result is a success with a warning that the output is ON at the target. This keeps the existing sentence: "An error during the ramp, or Ctrl-C on the command line (including during the switch-on itself), switches the output off."
- not verified on hardware: all of it (simulated supply only).

## A9
- target: docs/safety.md, "Timer programs"
- no longer true: nothing; this is an addition.
- now true: Ctrl-C while a timer start is being confirmed stops the timer and switches the output off. Ctrl-C during a soft start's switch-on does the same for its output.
- not verified on hardware: all of it (simulated supply only).

## A4
- target: docs/safety.md, "Timer programs" (stopping a timer)
- no longer true: nothing; this is an addition.
- now true: Stopping a timer sends TIME CHn,OFF and OUTP CHn,OFF and confirms from the status that the timer and output are off (both outputs in series or parallel); if they still read on, both commands are sent once more. It succeeds only if they read back as off; the result's `note` says so, and `status` is null if the status could not be read again afterwards. It also sends OFF if the status cannot be read first, with a warning that the first read failed. An unconfirmed stop says whether OFF was acknowledged or the output still reads on. The `spd_timer` text for switching off should not say only TIME OFF is sent.
- not verified on hardware: all of it (simulated supply only).

## B16
- target: docs/safety.md, "Checks on every change": "A request never writes to the supply before its question."
- no longer true: a soft start writes nothing before asking.
- now true: A request never changes anything on the supply before its question. A soft start re-sends the current channel selection to time a write (this is how it detects "Over current protect!"), and refuses before asking if the message shows.
- not verified on hardware: the new order (simulated supply only).

## C8
- target: docs/safety.md, "Soft start" (and docs for spd_ramp results)
- no longer true: "steps": 0 means the default.
- now true: `steps=0` is refused. A completed result has `warning` if the channel was in current limit at the last step. A result has `note` if `abort_amps` is above the current limit (twice the limit in parallel mode), unless a reading above `abort_amps` is what stopped the ramp.
- not verified on hardware: all of it (simulated supply only).
