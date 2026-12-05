# LAN setup

The SPD3303X's Ethernet port takes raw SCPI on TCP port 5025. Point the CLI
or the MCP server at it with `SPD3303X_HOST=<address>` (or `--host`). USB keeps
working alongside it, and both share one lock.

## The port only does 10 Mb/s

The supply links only at **10 Mb/s** (10baseT, full duplex). Many current
switches cannot run a port that slowly, including multi-gig ports and some
managed switches. On such a switch the port LED flashes once at power-on, then
stays dark. Forcing the switch port to 100 Mb/s does not help. Things that do
work:

- A switch whose ports negotiate down to 10 Mb/s.
- A computer's Ethernet port, directly. Modern ports cross over automatically,
  so a normal cable works.

`spd3303x lan` reports `0.0.0.0` with DHCP on while there is no link or no
lease.

## Settings over USB

Change the LAN settings over USB with `spd3303x raw`. Each takes effect at once,
with no restart, and `spd3303x lan` shows the result.

On a network with DHCP:

```sh
spd3303x raw "DHCP ON"
spd3303x lan            # wait for an address; a DHCP reservation keeps it stable
```

On a direct cable to a computer, there is no DHCP. Use a link-local address in
the range the computer gives itself (169.254.0.0/16):

```sh
spd3303x raw "DHCP OFF"
spd3303x raw "IP 169.254.100.10"
spd3303x raw "MASK 255.255.0.0"
spd3303x raw "GATE 0.0.0.0"
ping 169.254.100.10
SPD3303X_HOST=169.254.100.10 spd3303x idn
```

Remember to switch DHCP back on before moving the supply to a network with a
DHCP server.
