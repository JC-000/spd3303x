## A1
- target: docs/safety.md, "Soft start"
- no longer true: nothing there says what stops a ramp through MCP; a cancelled, timed-out or disconnected call kept running.
- now true: Through MCP a running soft start stops, and its output is switched off, when the call is cancelled, the client disconnects, the server gets SIGTERM or SIGINT, or `spd_all_off` is called. An output that was on before the call stays on. A switch-on already sent is allowed to finish (the output comes on at 0 V and is then switched off). Requests still waiting for the supply when they are cancelled, or when the server is shutting down, do not run; a switch-off (`spd_output` or `spd_timer` with `on` false) still does.
- not verified on hardware: what a real client sends on Esc or on quitting (X8).

## A1 (host)
- target: docs/safety.md, "What this does not protect against" > "The host"
- no longer true: nothing to remove.
- now true: SIGKILL and a crash cannot be handled, so a ramp's output can stay on. On SIGTERM or SIGINT the server waits at most 5 s for the call that holds the supply, so a supply that has stopped answering can leave the output on. The server does not switch off outputs that were on before.
- not verified on hardware: what a real client sends on Esc or on quitting (X8).

## A2
- target: docs/safety.md, "Soft start", "All off" and "Concurrency"
- no longer true: a ramp is limited to 60 s through MCP so that it ends inside the 90 s `spd_all_off` waits for the supply.
- now true: `spd_all_off` stops a soft start running in the same server within about a second; the ramp's reply is an error. The 60 s limit stays, so that one tool call does not hold the supply longer than a client is likely to wait. It reaches only ramps in its own server: a CLI ramp still needs Ctrl-C.

## B9
- target: docs/safety.md, "`spd_all_off` cancels open prompts"
- no longer true: nothing to remove.
- now true: `spd_all_off` also cancels requests made before it that are still waiting for the supply.

## A8
- target: docs/mcp-tools.md
- no longer true: nothing to remove (an unknown argument was silently dropped).
- now true: A call with an argument the tool does not have is refused and nothing is sent to the supply. For example `spd_output` with `expected_volts` (the argument is `expect_volts`) returns an error naming it and listing the valid arguments.
