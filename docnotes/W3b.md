## A7
- target: docs/safety.md, "How long it lasts" and "Caps per project" (CH3)
- no longer true: an approval to switch CH3 on lasts like other approvals.
- now true: A CH3 approval covers that one switch-on and is never listed under 'overrides'. Where CH3 is disabled, every switch-on asks.

## B7
- target: docs/safety.md, "Approve"
- no longer true: the prompt gives only the request, the broken limit and the cap.
- now true: The prompt also says whether the channel (both when coupled) is on or off and what it is set to; for a change to a live output it says the load gets it at once. If the state cannot be read it says so. For CH3 it says the state cannot be read.

## B8
- target: docs/safety.md, "Approve"
- no longer true: "the cap rises only as far as that request needs"
- now true: Limits are per quantity, so an approval opens any combination within them. The prompt states the resulting limits ("CH1 up to 12 V and up to 3 A, in any combination", series or parallel totals, OCP levels), including approvals already in force. In series and parallel mode a raised setpoint limit states both channels and the total; in parallel mode an OCP level is stated for CH1, whose setting guards the output. If another approval is given while a prompt is open, so that the two would open more than either said, the later yes is refused, nothing is run and the request has to be made again.

## B10
- target: docs/safety.md, "Approve"
- no longer true: a prompt can be answered for 10 minutes (newer protocol only).
- now true: A prompt can be answered for 60 minutes on both protocols, and says so. A later yes is refused, nothing is changed and the request has to be made again. On the older protocol an unanswered prompt still leaves the call waiting. Time the computer sleeps counts.

## B14
- target: docs/mcp-tools.md, annotations table
- now true: spd_output, spd_ramp and spd_timer: destructive, not idempotent. spd_ocp: destructive, idempotent. spd_set and spd_tracking: destructive, idempotent (unchanged).

## B15
- target: docs/mcp-tools.md, spd_set and spd_ocp
- now true: If the output state cannot be read after a confirmed change, the reply has output null and a warning, not an error.

## B18
- target: docs/safety.md "Recall" and "How long it lasts"; docs/mcp-tools.md spd_recall row; docs/protocol-notes.md (the sentence on recall ending approvals)
- no longer true: only a recall that changes the tracking mode ends approvals.
- now true: A recall ends approvals if it fails after *RCL was sent, or changes the tracking mode (its warning is then worked out against the project's cap without them). A recall refused before anything is sent, or one that leaves the mode as it was, keeps them, and they apply to the recalled values as the cap does. Refused while a timer program is paused; says when nothing changed. A failed read after *RCL switches CH1 and CH2 off and leaves CH3; an output reading on after the recall switches everything off, CH3 included.

## C1
- target: docs/safety.md, "How long it lasts"
- now true: If the status cannot be read at the start of a call, approvals do not count for that call (they are kept).

## C8
- target: docs/mcp-tools.md, spd_measure (and the example session, which shows "CV")
- now true: The reply has output (true/false) and mode (CV/CC, null when off), both null if the status could not be read, and a note when the output is off, or when it is on in parallel mode (the CV/CC flag is not reliable there).

## C9
- target: docs/mcp-tools.md, spd_save and spd_tracking; docs/safety.md "How long it lasts"
- now true: spd_save says the save is unconfirmed. spd_tracking is refused while CH1 or CH2 is on or a timer program is paused, ends approvals, and says overrides "cleared" when there were any. Approvals end once the outputs have been on and are all off again, at spd_all_off, at a tracking mode change, or when a recall fails after it was sent.

## B25
- target: README.md and docs/mcp-tools.md, required OCP
- now true: A required OCP covers CH1 and CH2 only, not CH3.

## B26
- target: README.md and docs/mcp-tools.md, "Caps per project"
- now true: The cap is the SPD3303X_* environment settings in the client's MCP server configuration, changed only by the user; the claude mcp commands are the Claude Code way. The no-prompt refusal says the same, and names a required OCP without a value.

## C10
- target: docs/mcp-tools.md, tool arguments
- now true: Numeric arguments have ranges in the tool schemas and refuse true/false. No progress is reported during spd_ramp (deferred): a client whose request timeout is shorter than a ramp cancels it, and the ramp then switches off.

## B7, B8 (limits of the prompt)
- target: docs/safety.md, "Approve" and "How long it lasts"
- now true: The prompt's state line describes the moment of asking; an output switched on after that is changed live by the yes. An approval used up where the server cannot see it (on and off again at the front panel, by the CLI or by another server, between two calls) stays in force.

## Switch-offs (W3b fix pass 2)
- target: docs/mcp-tools.md, spd_output, spd_timer and spd_all_off
- now true: spd_output and spd_timer with on false wait for a busy supply as long as spd_all_off does (90 s); other calls wait 20 s. With on false, expect_volts and expect_amps are ignored, whatever number or boolean they hold, and the reply says so; their range is checked only when switching on and is not in the tool schema.
