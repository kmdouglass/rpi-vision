from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime

import numpy as np
import pytest

from rpi_vision.backend import Frame


def frame(raw=None, **changes):
    raw = np.zeros((4, 6), np.uint16) if raw is None else raw
    fields = {
        "raw": raw,
        "bayer_order": "RGGB",
        "bit_depth": 12,
        "black_levels": (256,) * 4,
        "metadata": {"ExposureTime": 1000},
        "received": datetime.now(UTC),
        "sequence": 1,
    }
    return Frame(**{**fields, **changes})


def test_a_frame_cannot_be_changed():
    raw = np.zeros((4, 6), np.uint16)
    metadata = {"ExposureTime": 1000}
    f = frame(raw, metadata=metadata)
    with pytest.raises(FrozenInstanceError):
        f.sequence = 2
    with pytest.raises(ValueError, match="read-only"):
        f.raw[0, 0] = 1
    with pytest.raises(TypeError):
        f.metadata["ExposureTime"] = 2000
    metadata["ExposureTime"] = 2000  # the caller's dict is copied
    assert f.metadata["ExposureTime"] == 1000
    raw[0, 0] = 7  # the caller's array stays writable; the frame is a view of it
    assert raw.flags.writeable and f.raw[0, 0] == 7
    assert f.black_levels == (256.0,) * 4


def test_replace_makes_a_new_validated_frame():
    f = frame()
    g = replace(f, raw=f.raw[:2, :2])
    assert g.raw.shape == (2, 2) and not g.raw.flags.writeable and f.raw.shape == (4, 6)


@pytest.mark.parametrize(
    "changes",
    [
        {"raw": np.zeros((4, 6), np.float32)},
        {"raw": np.zeros((2, 4, 6), np.uint16)},
        {"bit_depth": 0},
        {"bit_depth": 17},
        {"sequence": -1},
    ],
)
def test_invalid_frames_are_refused(changes):
    with pytest.raises(ValueError):
        frame(**changes)
