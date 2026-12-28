# LAN setup

The SPD3303X's Ethernet port takes raw SCPI on TCP port 5025. Point the CLI
or the MCP server at it with `SPD3303X_HOST=<address>` (or `--host`). USB keeps
working alongside it, and both share one lock. To switch between them by
itself, see [USB and LAN together](#usb-and-lan-together).

**The port has no password that this driver knows of.** The driver sends plain
SCPI with no credentials, so anyone who can reach TCP 5025 can presumably switch
outputs (inferred, not tried), outside this software's caps and lock. Put the
supply on a trusted network only.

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

Change the LAN settings over USB with `spd3303x lan` (or the MCP tool
`spd_lan_config`). They take effect at once, with no restart, and are read back
to confirm. Changing them over LAN is refused, since it would cut the
connection making the change. A netmask must be ones followed by zeros, and an
address of 0.0.0.0 or 255.255.255.255 is refused (a gateway of 0.0.0.0 means
none). A change that fails part-way, or reads back wrong, lists the commands
already applied.

On a network with DHCP:

```sh
spd3303x lan --dhcp on
spd3303x lan            # wait for an address; a DHCP reservation keeps it stable
SPD3303X_HOST=<that address> spd3303x idn
```

On the unit tested, the lease was there within a few seconds: the reply to
`lan --dhcp on` already showed the address, mask and gateway from the DHCP
server, and the supply answered a ping and `idn` over LAN straight away.

On a direct cable to a computer, there is no DHCP. Use a link-local address in
the range the computer gives itself (169.254.0.0/16):

```sh
spd3303x lan --dhcp off --ip 169.254.100.10 --mask 255.255.0.0 --gateway 0.0.0.0
ping 169.254.100.10
SPD3303X_HOST=169.254.100.10 spd3303x idn
```

Remember to switch DHCP back on before moving the supply to a network with a
DHCP server. The supply keeps these settings through a power cycle. A supply
moved to such a network with DHCP still off keeps its fixed address: the link
comes up, but a computer on the network's own range gets "host is down" or a
timeout. Switch DHCP on over USB, as above.

## USB and LAN together

Set both the address and the serial number:

```sh
SPD3303X_HOST=192.0.2.10
SPD3303X_SERIAL=<serial from `spd3303x devices`>
```

For the MCP server, give both with `-e` (see [mcp-tools.md](mcp-tools.md#install)).
Each command, and each MCP tool call, then uses USB if the supply with that
serial is listed on USB, and the LAN address otherwise. `spd3303x status` and
`spd_status` show which under `link`. `SPD3303X_TRANSPORT=usb` or `lan` (or
`--transport`) limits the choice.

- **A DHCP reservation.** The supply does not announce itself on the network,
  so its address is never discovered. Reserve one for the supply's MAC address
  on your DHCP server and use that in `SPD3303X_HOST`, or it may change.
- **A serial is needed.** With a host and no serial, only the LAN is used: a
  supply on USB might not be the one at that address.
- **No fallback inside a command.** If the supply is listed on USB but cannot be
  opened, or the link fails part-way, that command fails. The LAN is not tried;
  the next command chooses again. So pulling the cable during a soft start does
  not move it to the LAN. If the USB devices cannot be listed at all, that is an
  error too (`SPD3303X_TRANSPORT=lan` skips USB).
- **A supply whose serial number cannot be read** (on Linux without the udev
  rule) counts as not on USB.

### The identity check

On every LAN connection by the CLI, the MCP server or `connect()`, including one
re-opened after a lost reply, the connection check (`*OPC?`) is followed by
`*IDN?`. The reply must name an SPD3303X (the X-E included), with the
configured serial if there is one.

- A reply naming another model or serial: the call fails, saying what was found,
  and nothing else is sent, switch-offs included. If the address now belongs to
  another device, fix the reservation or `SPD3303X_HOST`, and switch off over
  USB or at the front panel.
- No reply, or one that is not a whole identity: switch-offs are still sent, and
  their result says the identity could not be confirmed. Everything else fails.

The full rules are in [safety.md](safety.md#which-link-and-which-supply).
