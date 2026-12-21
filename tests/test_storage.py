import json
from datetime import UTC, datetime

import numpy as np

from rpi_vision.backend import Frame, SensorMode
from rpi_vision.settings import Roi, Settings
from rpi_vision.storage import capture_base, capture_metadata, crop, slugify, to_jsonable, write_capture
from rpi_vision.versions import SoftwareVersions

SOFTWARE = SoftwareVersions(
    "0.1.0",
    "3.13.5",
    "2.2.4",
    "6.12.47+rpt-rpi-2712",
    "Debian GNU/Linux 13 (trixie)",
    {"python3-picamera2": "0.3.31-1"},
)

WHEN = datetime(2026, 12, 16, 9, 30, 5, 123456, tzinfo=UTC)
MODE = SensorMode((2028, 1520), 12, (0, 0, 4056, 3040), 40.0)


def test_slugify():
    assert slugify("Ph3 annulus, 63x/1.40!") == "ph3_annulus_63x_1_40"
    assert slugify("  ") == ""


def test_capture_base_is_dated_and_unique(tmp_path):
    base = capture_base(tmp_path, WHEN, "Dark frame")
    assert base == tmp_path / "20261216" / "20261216_093005_123_dark_frame"
    base.parent.mkdir(parents=True)
    base.with_name(base.name + ".json").write_text("{}")
    assert capture_base(tmp_path, WHEN, "Dark frame").name == "20261216_093005_123_dark_frame_2"


def test_to_jsonable():
    value = {"a": (1, np.float32(2.5)), "b": np.arange(3), "c": float("nan"), 4: object}
    out = to_jsonable(value)
    json.dumps(out)
    assert out["a"] == [1, 2.5] and out["b"] == [0, 1, 2] and out["c"] == "nan" and "4" in out


def test_write_capture_round_trip(tmp_path):
    raw = (np.arange(40 * 60, dtype=np.uint16) % 4096).reshape(40, 60)
    roi = Roi(10, 20, 16, 16)
    frames = [Frame(crop(raw, roi), "BGGR", 12, (256.0,) * 4, {"ExposureTime": 1000 + i}, WHEN, i) for i in range(3)]
    settings = Settings(exposure_us=1000, n_frames=3, roi=roi, label="test")
    base = capture_base(tmp_path, WHEN, settings.label)
    meta = capture_metadata(
        base=base,
        frames=frames,
        settings=settings,
        roi=roi,
        mode=MODE,
        camera_model="imx477",
        software=SOFTWARE,
        settled=True,
        requested_at=WHEN,
    )
    written = write_capture(base, frames, meta, save_npy=True)
    assert [p.suffix for p in written] == [".npy", ".json"]
    stack = np.load(written[0])
    assert stack.dtype == np.uint16 and stack.shape == (3, 16, 16)
    np.testing.assert_array_equal(stack[1], raw[20:36, 10:26])
    loaded = json.loads(written[1].read_text())
    assert loaded["roi"] == [10, 20, 16, 16]
    assert loaded["bayer_order"] == "BGGR"
    assert loaded["frame_size"] == [2028, 1520]
    assert [f["exposure_time_us"] for f in loaded["frames"]] == [1000, 1001, 1002]
    assert loaded["white_level_dn"] == 4095
    assert loaded["software"]["kernel"] == "6.12.47+rpt-rpi-2712"
    assert loaded["software"]["packages"] == {"python3-picamera2": "0.3.31-1"}
    assert loaded["timestamp_utc"].startswith("2026-12-16T09:30:05")
