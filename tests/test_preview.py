from datetime import UTC, datetime

import numpy as np
import pytest

from rpi_vision import preview
from rpi_vision.backend import Frame
from rpi_vision.settings import Roi


def make_frame(raw, order="RGGB", black=256.0):
    return Frame(raw, order, 12, (black,) * 4, {"ExposureTime": 1000, "AnalogueGain": 2.0}, datetime.now(UTC), 1)


def mosaic(height, width, green, other, order="RGGB"):
    raw = np.full((height, width), other, np.uint16)
    (r0, c0), (r1, c1) = preview.green_positions(order)
    raw[r0::2, c0::2] = green
    raw[r1::2, c1::2] = green
    return raw


@pytest.mark.parametrize("order", ["RGGB", "BGGR", "GRBG", "GBRG"])
def test_green_channel_picks_the_greens(order):
    raw = mosaic(8, 12, 1000, 7, order)
    g0, g1 = preview.green_channel(raw, order)
    assert g0.shape == g1.shape == (4, 6)
    assert (g0 == 1000).all() and (g1 == 1000).all()


def test_unknown_order():
    with pytest.raises(ValueError):
        preview.green_positions("RGBX")


def test_stats_and_saturation_overlay():
    raw = mosaic(100, 120, 1256, 300)
    raw[10, 11] = 4095  # one saturated green pixel (row 10, column 11 is green in RGGB)
    frame = make_frame(raw)
    stats = preview.exposure_stats(frame, None)
    assert stats.max_dn == 4095
    assert stats.saturated_fraction == pytest.approx(1 / (2 * 50 * 60))
    assert stats.histogram.sum() == 2 * 50 * 60
    assert stats.exposure_us == 1000 and stats.gain == 2.0

    result = preview.render(frame, None, preview.View(max_width=60, max_height=50))
    assert result.rgb.shape == (50, 60, 3)
    assert tuple(result.rgb[5, 5]) == preview.SATURATED_COLOR
    # Linear display: (1256 - 256) / (4095 - 256) of full scale.
    assert result.rgb[0, 0, 0] == int(1000 * 255 / 3839)


def test_stats_follow_the_roi_and_zoom_shows_only_it():
    raw = mosaic(100, 120, 1256, 300)
    raw[0:20, 0:20] = mosaic(20, 20, 3000, 300)
    frame = make_frame(raw)
    roi = Roi(40, 40, 40, 40)
    assert preview.exposure_stats(frame, roi).max_dn == 1256
    assert preview.exposure_stats(frame, None).max_dn == 3000
    zoomed = preview.render(frame, roi, preview.View(max_width=20, max_height=20, zoom_to_roi=True))
    assert zoomed.region == (40, 40, 40, 40)
    assert zoomed.rgb.shape == (20, 20, 3)


def test_stretch_scales_to_the_brightest_pixel():
    frame = make_frame(mosaic(20, 20, 1256, 256))
    result = preview.render(frame, None, preview.View(stretch=True))
    assert result.rgb[0, 0, 0] == 255


def test_headroom():
    raw = mosaic(20, 20, 256 + 3839 // 4, 256)
    stats = preview.exposure_stats(make_frame(raw), None)
    assert stats.headroom_stops == pytest.approx(2.0, abs=0.01)
