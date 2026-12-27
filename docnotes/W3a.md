## A1
- target: docs/safety.md, "Soft start"
- no longer true: nothing there says what stops a ramp through MCP; a cancelled, timed-out or disconnected call kept running.
- now true: Through MCP a running soft start stops, and its output is switched off, when the call is cancelled, the client disconnects, the server gets SIGTERM or SIGINT, `spd_all_off` is called, or `spd_output` or `spd_timer` with `on` false is called for the ramp's channel (either of CH1 and CH2 in series or parallel mode; CH3 does not count). An output that was on before the call stays on. A switch-on already started is allowed to finish, even if its ON has not been sent yet: a ramp's output comes on at 0 V and is then switched off, an `spd_output` switch-on stays on. After a ramp's last check, just before it ends, a cancel, disconnect or shutdown is too late: the output stays on at the target and nobody gets the result. Requests that would set a setpoint or OCP, switch on, store a timer step or start a timer or soft start do not run if they are cancelled, or the server is shutting down, while they wait for the supply; a switch-off (`spd_output` or `spd_timer` with `on` false) still does. Waiting `spd_tracking`, `spd_save`, `spd_recall`, `spd_display` and `spd_lan_config` calls are not stopped by a cancel or a shutdown and may still run. A switch-off stops a ramp that is running or waiting for the supply when the switch-off is made, then switches off itself; the ramp's reply is an error that names the switch-off request. It does not cancel an open approval prompt: a ramp approved after the switch-off still starts.
- not verified on hardware: what a real client sends on Esc or on quitting (X8).

## A1 (host)
- target: docs/safety.md, "What this does not protect against" > "The host"
- no longer true: nothing to remove.
- now true: SIGKILL and a crash cannot be handled, so a ramp's output can stay on. On SIGTERM or SIGINT the server waits at most 5 s for the call that holds the supply, so a supply that has stopped answering can leave the output on. A switch-off or `spd_all_off` still waiting for the supply at shutdown may not run. The server does not switch off outputs that were on before.
- not verified on hardware: what a real client sends on Esc or on quitting (X8).

## A2
- target: docs/safety.md, "Soft start", "All off" and "Concurrency"
- no longer true: a ramp is limited to 60 s through MCP so that it ends inside the 90 s `spd_all_off` waits for the supply.
- now true: `spd_all_off` stops a soft start running in the same server within about a second; the ramp's reply is an error. `spd_output` or `spd_timer` with `on` false on the ramp's channel stops it the same way. These three calls run on their own worker threads, and the server does not limit the number of threads for the rest, so that many slow or waiting calls cannot keep a stop from being read and started. The 60 s limit stays, so that one tool call does not hold the supply longer than a client is likely to wait. It reaches only ramps in its own server: a CLI ramp still needs Ctrl-C.

## B9
- target: docs/safety.md, "`spd_all_off` cancels open prompts"
- no longer true: nothing to remove.
- now true: `spd_all_off` also cancels requests made before it that are still waiting for the supply and would set a setpoint or OCP, switch on, store a timer step, start a timer or soft start, recall a memory or change the tracking mode. Waiting `spd_save`, `spd_display`, `spd_lan_config` and read-only calls still run.

## A8
- target: docs/mcp-tools.md
- no longer true: nothing to remove (an unknown argument was silently dropped).
- now true: A call with an argument the tool does not have is refused and nothing is sent to the supply. For example `spd_output` with `expected_volts` (the argument is `expect_volts`) returns an error naming it and listing the valid arguments.
