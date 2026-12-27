"""Compare the supply's firmware with what Siglent publishes.

Siglent has no update API, so this reads Siglent North America's firmware
download page and parses the list. It only reports: installing firmware is
left to Siglent's EasyPower software (see docs/firmware.md). If Siglent
changes the page, parsing fails with FirmwareCheckError rather than guessing.
"""

from __future__ import annotations

import http.client
import re
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

FIRMWARE_PAGE = "https://siglentna.com/service-and-support/firmware-software/dc-power-supplies/"
RELEASE_NOTES = "https://siglentna.com/download/5358/"
# A generic client name: the request carries nothing about the user or the supply.
USER_AGENT = "siglent-spd3303x-firmware-check"
MAX_PAGE_BYTES = 2 * 1024 * 1024

_VERSION = re.compile(r"^(\d+(?:\.\d+)+)(?:R(\d+))?$")
# "<strong>SPD3303X Firmware_V1.01.01.03.12R1 (Release Date 11.20.25 )</strong> <a ... href="...">"
# The label is taken whole and stripped in Python: matching the whitespace around
# it here backtracks badly on a long run of spaces, with every thread stopped.
_ENTRY = re.compile(r"<strong>([^<]*)</strong>\s*<a\b[^>]*?href=\"([^\"]+)\"", re.S)
_DATE = re.compile(r"Release Date\s*(\d{1,2})\.(\d{1,2})\.(\d{2})\b")


class FirmwareCheckError(Exception):
    pass


@dataclass(frozen=True)
class Release:
    version: str
    released: str | None  # ISO date, as the page gives it (mm.dd.yy)
    url: str


def parse_version(text: str) -> tuple[int, ...]:
    """'1.01.01.03.12R2' -> (1, 1, 1, 3, 12, 2). A build with no 'R' suffix
    sorts before R1 of the same number. Raises ValueError if it is not a
    version."""
    m = _VERSION.match(text.strip().lstrip("Vv"))
    if not m:
        raise ValueError(f"not a firmware version: {text!r}")
    return tuple(int(p) for p in m.group(1).split(".")) + (int(m.group(2) or 0),)


def split_firmware(field: str) -> tuple[str, str | None]:
    """*IDN? firmware field: '1.01.01.03.12R2 V6.3' -> ('1.01.01.03.12R2', 'V6.3')."""
    fw, _, hw = field.strip().partition(" ")
    return fw, (hw.strip() or None)


def parse_listing(html: str, model: str) -> list[Release]:
    """Firmware releases for exactly `model` ('SPD3303X' does not match
    'SPD3303X-E'), newest first."""
    head = re.compile(rf"^{re.escape(model)}\s+Firmware[\s_:-]*V?(\d+(?:\.\d+)+(?:R\d+)?)", re.I)
    found: dict[str, Release] = {}
    for label, href in _ENTRY.findall(html):
        label = re.sub(r"\s+", " ", label).strip()
        m = head.match(label)
        if not m:
            continue
        d = _DATE.search(label)
        released = f"20{d.group(3)}-{int(d.group(1)):02d}-{int(d.group(2)):02d}" if d else None
        url = href.split("?", 1)[0]  # drop the page's per-visit tracking parameter
        found.setdefault(m.group(1), Release(m.group(1), released, url))
    return sorted(found.values(), key=lambda r: parse_version(r.version), reverse=True)


def fetch_page(timeout: float = 20.0) -> str:
    """The download page, at most MAX_PAGE_BYTES of it. `timeout` is for the
    whole download (checked between reads) as well as for each read."""
    deadline = time.monotonic() + timeout
    req = urllib.request.Request(FIRMWARE_PAGE, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            page = bytearray()
            # read1 returns what has arrived, so a slow page cannot hold one read
            while chunk := r.read1(65536):
                page += chunk
                if len(page) > MAX_PAGE_BYTES:
                    raise FirmwareCheckError(f"{FIRMWARE_PAGE} is larger than {MAX_PAGE_BYTES} bytes")
                if time.monotonic() > deadline:
                    raise FirmwareCheckError(f"could not read {FIRMWARE_PAGE}: not done after {timeout:g} s")
            if time.monotonic() > deadline:  # the last read can be slow too (chunk trailers)
                raise FirmwareCheckError(f"could not read {FIRMWARE_PAGE}: not done after {timeout:g} s")
            if r.length:  # read1 does not report a body that ends early
                raise FirmwareCheckError(f"could not read {FIRMWARE_PAGE}: the page was cut short")
            return page.decode("utf-8", "replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as e:
        raise FirmwareCheckError(f"could not read {FIRMWARE_PAGE}: {e}") from e


def compare(model: str, firmware_field: str, html: str) -> dict:
    """Compare the firmware field from *IDN? with the releases listed in html."""
    installed, hardware = split_firmware(firmware_field)
    try:
        releases = parse_listing(html, model)
    except ValueError:  # a version number too long for int()
        raise FirmwareCheckError(f"cannot read a firmware version on {FIRMWARE_PAGE}") from None
    if not releases:
        raise FirmwareCheckError(
            f"no {model} firmware found on {FIRMWARE_PAGE}; Siglent may have changed the page")
    latest = releases[0]
    try:
        mine = parse_version(installed)
    except ValueError:
        raise FirmwareCheckError(f"cannot read the installed firmware version {installed!r}") from None
    newer = [r for r in releases if parse_version(r.version) > mine]
    if newer:
        status = "update available"
        note = (f"{latest.version} is newer than the installed {installed}. Read the release "
                f"notes first: some builds only install on certain hardware versions "
                f"(this unit is {hardware or 'unknown'}). See docs/firmware.md.")
    elif any(parse_version(r.version) == mine for r in releases):
        status = "up to date"
        note = f"{installed} is the newest {model} firmware listed."
    else:
        status = "up to date"
        note = (f"{installed} is not listed, but is newer than every listed {model} build "
                f"(newest listed: {latest.version}).")
    return {
        "model": model,
        "installed": installed,
        "hardware": hardware,
        "status": status,
        "note": note,
        "latest": asdict(latest),
        "newer": [asdict(r) for r in newer],
        "source": FIRMWARE_PAGE,
        "release_notes": RELEASE_NOTES,
    }
