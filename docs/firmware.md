# Firmware

## Checking for updates

```sh
spd3303x firmware
```

The MCP tool `spd_firmware_check` does the same thing. Either one:

1. Reads the installed firmware and hardware version from `*IDN?`. The last field
   holds both, separated by a space: `1.01.01.03.12R2 V6.3`.
2. Releases the supply, then downloads Siglent North America's
   [DC power supply firmware page](https://siglentna.com/service-and-support/firmware-software/dc-power-supplies/)
   with a plain GET. The request says nothing about you or the supply.
3. Lists the builds for exactly the supply's model (`SPD3303X` does not match
   `SPD3303X-E`) and compares them with the installed one.

The result is `up to date` or `update available`, with the newest listed build,
every newer build, their download links and the release-notes link. Builds
compare by number, then by the `R` suffix: `03.12R2` > `03.12R1` > `03.12` > `03.10`.

Some things to know:
- **Unlisted builds.** A supply can run a build that isn't on the page. One unit
  shipped with `1.01.01.03.12R2` when the page's newest was `03.12R1`. The check
  reports that as up to date, and says that the build is not listed.
- **One region only.** Only the North America page is read. Other Siglent sites
  may list other builds.
- **Fails rather than guesses.** If Siglent redesigns the page and no release for
  the model can be found, the check gives an error instead of an answer.
- **Bounded.** It reads at most 2 MB of the page and gives up if the page body is
  not downloaded within 20 s; a larger or cut-off page is an error. The time is
  checked between reads of the body, so a stalled read can add up to another
  20 s, and slowly arriving headers or chunk framing are limited only per read.

## Installing an update

This project does not install firmware, on purpose. Siglent's own
upgrade, through its Windows software EasyPower over USB (USBTMC), uses
commands that are not documented. Reverse-engineering them could only be tested
by flashing a supply, and a failed flash can leave it dead.

If you do update with EasyPower:
- **Read the release notes first.** Some builds only install on certain hardware
  versions: `1.01.01.02.07R2` needs hardware V6.1, for example, and owners of
  older boards report "The file does not match the device!". The check reports
  your hardware version.
- **Use the right file.** Use the file for exactly your model: X and X-E builds
  are different files.
- **Connect directly.** Plug the supply's USB cable straight into the computer, not
  through a hub. Forum reports link failed updates to hubs.
- **Leave the supply alone while it updates.** Switch the outputs off,
  disconnect the load, and stop the MCP server and any CLI use, since only one
  program can hold the USB interface. On a Mac, run EasyPower in a Windows VM
  with the supply passed through.
- **Don't interrupt it.** Failed updates have left units with a blank screen.
  Siglent's Quick Start documents a recovery mode for the SPD3303X: hold the
  knob pressed while switching the supply on, then choose "Firmware Mode" in
  EasyPower's upgrade dialog. EasyPower updates over USB (USBTMC), with a `.ADS`
  file.

Sources: Siglent's
[release notes](https://siglentna.com/download/5358/) and
[Quick Start](https://siglentna.com/download/2512/) (upgrade chapter); EEVblog threads on a
[bricked X-E](https://www.eevblog.com/forum/testgear/siglent-spd3303x-e-fw-update-fail-unit-bricked/)
and on [updating the SPD3303D](https://www.eevblog.com/forum/testgear/siglent-spd3303d-review/msg1162731/).
