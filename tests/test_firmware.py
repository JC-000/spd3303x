import pytest

from siglent_spd3303x.firmware import (FirmwareCheckError, compare, parse_listing, parse_version,
                                       split_firmware)

# Shaped like Siglent NA's download page (one <li> per release).
PAGE = """
<h4>Firmware <a href="/download/5358/" target="_blank">View Release Notes</a> </h4>
<ul class="dlm-downloads">
<li><div class="document-download clearfix"> <strong>SPD3303X-E Firmware_V1.01.01.03.14R1 (Release Date 01.02.26 )</strong> <a class="download-link" title="" href="https://example.test/download/9/?tmstv=1" rel="nofollow"> Download </a></div></li>
<li><div class="document-download clearfix"> <strong>SPD3303X Firmware_V1.01.01.03.12R1 (Release Date 11.20.25 )</strong> <a class="download-link" title="" href="https://example.test/download/48910/?tmstv=1796463638" rel="nofollow"> Download </a></div></li>
<li><div class="document-download clearfix"> <strong>SPD3303X Firmware_V1.01.01.03.10 (Release Date 09.01.22 )</strong> <a class="download-link" href="https://example.test/download/31009/?tmstv=1"> Download </a></div></li>
<li><div class="document-download clearfix"> <strong>SPD3303X Firmware - 1.01.01.02.07R2 (Release Date 02.05.21 )</strong> <a class="download-link" href="https://example.test/download/20078/?tmstv=1"> Download </a></div></li>
<li><div class="document-download clearfix"> <strong>EasyPower 1.01.01.01.20 (Release Date 09.01.22 )</strong> <a class="download-link" href="https://example.test/download/30917/"> Download </a></div></li>
</ul>
"""


def test_parse_version_orders_builds():
    assert parse_version("1.01.01.03.12R2") > parse_version("1.01.01.03.12R1")
    assert parse_version("1.01.01.03.12R1") > parse_version("1.01.01.03.12")
    assert parse_version("1.01.01.03.12") > parse_version("1.01.01.03.10")
    assert parse_version("1.01.01.03.10") > parse_version("1.01.01.02.07R2")
    assert parse_version("V1.01.01.03.10") == parse_version("1.01.01.03.10")
    with pytest.raises(ValueError):
        parse_version("V6.3 beta")


def test_split_firmware():
    assert split_firmware("1.01.01.03.12R2 V6.3") == ("1.01.01.03.12R2", "V6.3")
    assert split_firmware("1.01.01.02.05") == ("1.01.01.02.05", None)


def test_listing_is_model_exact_newest_first_and_untracked():
    rel = parse_listing(PAGE, "SPD3303X")
    assert [r.version for r in rel] == ["1.01.01.03.12R1", "1.01.01.03.10", "1.01.01.02.07R2"]
    assert rel[0].released == "2025-11-20"
    assert rel[0].url == "https://example.test/download/48910/"
    assert [r.version for r in parse_listing(PAGE, "SPD3303X-E")] == ["1.01.01.03.14R1"]


def test_installed_newer_than_listed():
    out = compare("SPD3303X", "1.01.01.03.12R2 V6.3", PAGE)
    assert out["status"] == "up to date" and out["newer"] == []
    assert out["hardware"] == "V6.3" and "not listed" in out["note"]


def test_installed_is_latest():
    out = compare("SPD3303X", "1.01.01.03.12R1 V6.3", PAGE)
    assert out["status"] == "up to date" and "newest" in out["note"]


def test_update_available_lists_every_newer_build():
    out = compare("SPD3303X", "1.01.01.02.07R2 V6.1", PAGE)
    assert out["status"] == "update available"
    assert [r["version"] for r in out["newer"]] == ["1.01.01.03.12R1", "1.01.01.03.10"]
    assert "hardware" in out["note"]


def test_changed_page_fails_loudly():
    with pytest.raises(FirmwareCheckError, match="changed the page"):
        compare("SPD3303X", "1.01.01.03.12R2 V6.3", "<html>redesigned</html>")
    with pytest.raises(FirmwareCheckError, match="no SPD3303C"):
        compare("SPD3303C", "1.0", PAGE)
