"""The interface between the camera service and a camera: sensor modes, raw frames and the backend protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

import numpy as np


@dataclass(frozen=True)
class SensorMode:
    """One readout mode of the sensor.

    `size` is the raw frame's (width, height) in the mode's own pixels, and `crop_limits` is the (x, y, width, height)
    of the area of the full pixel array it reads, in native sensor pixels.
    """

    size: tuple[int, int]
    bit_depth: int
    crop_limits: tuple[int, int, int, int]
    max_fps: float

    @property
    def binning(self) -> int:
        """The binning factor, 1 for full resolution and 2 for 2x2 binning."""
        return max(1, round(self.crop_limits[2] / self.size[0]))

    @property
    def label(self) -> str:
        w, h = self.size
        text = f"{w}x{h}, {self.bit_depth}-bit"
        if self.binning > 1:
            text += f", {self.binning}x{self.binning} binned"
        return text


@dataclass
class Frame:
    """A raw frame, as the sensor delivered it.

    `raw` holds the Bayer mosaic as uint16 in the sensor's native digital numbers (DN), right-aligned: 0 to
    2**bit_depth - 1, black level included. `black_levels` are in the same units, in the order libcamera reports them
    (R, Gr, Gb, B).
    """

    raw: np.ndarray
    bayer_order: str
    bit_depth: int
    black_levels: tuple[float, ...]
    metadata: dict[str, Any]
    received: datetime
    sequence: int
    dng_path: Path | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def white_level(self) -> int:
        return (1 << self.bit_depth) - 1

    @property
    def black_level(self) -> float:
        """The mean black level of the green pixels."""
        if len(self.black_levels) == 4:
            return (self.black_levels[1] + self.black_levels[2]) / 2
        return float(np.mean(self.black_levels)) if self.black_levels else 0.0

    @property
    def exposure_us(self) -> float | None:
        value = self.metadata.get("ExposureTime")
        return None if value is None else float(value)

    @property
    def analogue_gain(self) -> float | None:
        value = self.metadata.get("AnalogueGain")
        return None if value is None else float(value)


class Backend(Protocol):
    """A camera that delivers raw frames with manual exposure and gain.

    All methods are called from the camera service's thread only, except `sensor_modes`, `exposure_limits`,
    `gain_limits` and the attributes, which are fixed after construction.
    """

    model: str
    supports_dng: bool

    def sensor_modes(self) -> list[SensorMode]: ...

    def exposure_limits(self) -> tuple[float, float]:
        """The shortest and longest exposure times in microseconds."""
        ...

    def gain_limits(self) -> tuple[float, float]:
        """The lowest and highest analog gains."""
        ...

    def start(self, mode: SensorMode, exposure_us: float, gain: float) -> None: ...

    def stop(self) -> None: ...

    def close(self) -> None: ...

    def set_controls(self, exposure_us: float, gain: float) -> None:
        """Request a new exposure and gain. They take effect a few frames later."""
        ...

    def next_frame(self, dng_path: Path | None = None) -> Frame:
        """Block until the next frame arrives and return it; if `dng_path` is given, also save the frame as a DNG."""
        ...
