"""The interface between the camera service and a camera: sensor modes, raw frames and the backend protocol."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import numpy as np


@dataclass(frozen=True)
class SensorMode:
    """One readout mode of the sensor.

    `size` is the raw frame's (width, height) in the mode's own pixels, and `crop_limits` is the (x, y, width, height)
    of the area of the full pixel array it reads, in native sensor pixels. `exposure_limits`, if the camera reports
    them, are the shortest and longest exposures in this mode, in microseconds; otherwise the backend's apply.
    """

    size: tuple[int, int]
    bit_depth: int
    crop_limits: tuple[int, int, int, int]
    max_fps: float
    exposure_limits: tuple[float, float] | None = None

    def __post_init__(self) -> None:
        if self.exposure_limits is not None:
            low, high = self.exposure_limits
            if not 0 < low <= high:
                raise ValueError(f"exposure limits must be positive and in order, not {self.exposure_limits}")
            object.__setattr__(self, "exposure_limits", (float(low), float(high)))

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


@dataclass(frozen=True)
class Frame:
    """A raw frame, as the sensor delivered it.

    `raw` holds the Bayer mosaic as uint16 in the sensor's native digital numbers (DN), right-aligned: 0 to
    2**bit_depth - 1, black level included. `black_levels` are in the same units, in the order libcamera reports them
    (R, Gr, Gb, B).

    A frame is immutable, so that threads can share it without copies: the camera thread publishes it, and the GUI
    and the writer read it. `raw` is a read-only view, and `metadata` and `extra` are read-only mappings. To change a
    frame, make a new one with `dataclasses.replace`.
    """

    raw: np.ndarray
    bayer_order: str
    bit_depth: int
    black_levels: tuple[float, ...]
    metadata: Mapping[str, Any]
    received: datetime
    sequence: int
    dng_path: Path | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        raw = np.asarray(self.raw)
        if raw.ndim != 2 or raw.dtype != np.uint16:
            raise ValueError(f"raw must be a 2D uint16 array, not {raw.ndim}D {raw.dtype}")
        if not 1 <= self.bit_depth <= 16:
            raise ValueError(f"bit depth must be 1 to 16, not {self.bit_depth}")
        if self.sequence < 0:
            raise ValueError(f"sequence must not be negative, not {self.sequence}")
        # A read-only view: the caller's array keeps its own flags, but nothing can write through the frame.
        view = raw.view()
        view.flags.writeable = False
        object.__setattr__(self, "raw", view)
        object.__setattr__(self, "black_levels", tuple(float(b) for b in self.black_levels))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))
        object.__setattr__(self, "extra", MappingProxyType(dict(self.extra)))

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


class FrameInterrupted(Exception):
    """`Backend.next_frame` stopped waiting for a frame because `Backend.interrupt` was called."""


class Backend(Protocol):
    """A camera that delivers raw frames with manual exposure and gain.

    All methods are called from the camera service's thread only, except `interrupt`, which any thread may call, and
    `sensor_modes`, `exposure_limits`, `gain_limits` and the attributes, which are fixed after construction.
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
        """Block until the next frame arrives and return it; if `dng_path` is given, also save the frame as a DNG.

        Raises `FrameInterrupted` soon after `interrupt` is called, even during an exposure of minutes. The camera must
        then be stopped and started again before the next frame.
        """
        ...

    def interrupt(self) -> None:
        """Make the `next_frame` that is waiting, or else the next call, raise `FrameInterrupted`. Returns at once.
        An interruption lasts until a `next_frame` takes it up, across `stop` and `start`, so that one that arrives
        while the camera restarts is not lost."""
        ...
