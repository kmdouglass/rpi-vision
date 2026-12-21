import pytest

from rpi_vision.picamera import parse_raw_format


def test_parse_raw_format():
    assert parse_raw_format("SBGGR16", 12) == ("BGGR", 4)  # Raspberry Pi 5: left-aligned 16-bit
    assert parse_raw_format("SRGGB12", 12) == ("RGGB", 0)  # Raspberry Pi 4: right-aligned
    for bad in ("SBGGR12_CSI2P", "BGGR_PISP_COMP1", "YUV420"):
        with pytest.raises(ValueError):
            parse_raw_format(bad, 12)
    with pytest.raises(ValueError):
        parse_raw_format("SBGGR10", 12)
