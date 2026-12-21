"""Capture settings shared by the GUI and the web server, and the arithmetic of stepping them."""

from __future__ import annotations

import math
from dataclasses import dataclass, replace

# Exposure and gain step in thirds of a stop, like a photographic camera: three steps double the signal.
THIRD_STOPS = (1.0, 1.25, 1.6, 2.0, 2.5, 3.2, 4.0, 5.0, 6.4, 8.0)
MAX_FRAMES = 100


@dataclass(frozen=True)
class Roi:
    """A region of interest in the raw frame, in the sensor mode's pixels.

    The offsets and size are even, so that a cropped frame keeps the Bayer order of the full one.
    """

    x: int
    y: int
    width: int
    height: int

    MIN_SIZE = 16

    @classmethod
    def from_corners(cls, x0: float, y0: float, x1: float, y1: float, frame_size: tuple[int, int]) -> Roi | None:
        """The ROI spanned by two corners in any order, clamped to the frame and aligned to the Bayer pattern.

        Returns None if it would be smaller than `MIN_SIZE` in either direction.
        """
        left, right = sorted((x0, x1))
        top, bottom = sorted((y0, y1))
        x0, y0 = round(left), round(top)
        return cls(x0, y0, round(right) - x0, round(bottom) - y0).aligned(frame_size)

    def aligned(self, frame_size: tuple[int, int]) -> Roi | None:
        """This ROI clamped to a frame of (width, height) and rounded to even offsets and sizes."""
        fw, fh = frame_size
        x0 = _even_floor(min(max(self.x, 0), fw))
        y0 = _even_floor(min(max(self.y, 0), fh))
        x1 = _even_floor(min(max(self.x + self.width, 0), fw))
        y1 = _even_floor(min(max(self.y + self.height, 0), fh))
        if x1 - x0 < self.MIN_SIZE or y1 - y0 < self.MIN_SIZE:
            return None
        return Roi(x0, y0, x1 - x0, y1 - y0)

    def as_list(self) -> list[int]:
        return [self.x, self.y, self.width, self.height]


def _even_floor(value: float) -> int:
    return int(value) // 2 * 2


@dataclass(frozen=True)
class Settings:
    """What the user controls. The service holds the current settings and applies changes to the camera."""

    exposure_us: float = 10_000.0
    gain: float = 1.0
    mode_index: int = 0
    roi: Roi | None = None
    n_frames: int = 1
    save_npy: bool = True
    save_dng: bool = False
    label: str = ""

    def with_changes(self, **changes: object) -> Settings:
        return replace(self, **changes)  # type: ignore[arg-type]


def next_stop(value: float, sign: int) -> float:
    """The next value up (`sign` > 0) or down from `value` on the photographic scale of thirds of a stop.

    The scale repeats 1, 1.25, 1.6, 2, 2.5, 3.2, 4, 5, 6.4, 8 in every decade, so values stay round (10 ms, 12.5 ms,
    16 ms, ...) and three steps double or halve the signal, to within 2%. A value off the scale moves to the
    neighboring value on it.
    """
    if value <= 0:
        raise ValueError("value must be positive")
    decade = math.floor(math.log10(value))
    candidates = [m * 10.0**d for d in range(decade - 1, decade + 2) for m in THIRD_STOPS]
    if sign > 0:
        return min(c for c in candidates if c > value * 1.01)
    return max(c for c in candidates if c < value / 1.01)


def step_exposure(exposure_us: float, sign: int, limits: tuple[float, float]) -> float:
    """The exposure one third of a stop longer (`sign` > 0) or shorter, clamped to the limits, in whole microseconds."""
    return float(round(clamp(next_stop(exposure_us, sign), *limits)))


def step_gain(gain: float, sign: int, limits: tuple[float, float]) -> float:
    """The gain one third of a stop higher (`sign` > 0) or lower, clamped to the limits and rounded to 0.01."""
    return round(clamp(next_stop(gain, sign), *limits), 2)


def clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


def format_exposure(exposure_us: float) -> str:
    """A short human-readable exposure time, such as `125 µs`, `10.0 ms` or `1.50 s`."""
    if exposure_us < 1_000:
        return f"{exposure_us:.0f} µs"
    if exposure_us < 1_000_000:
        ms = exposure_us / 1_000
        return f"{ms:.1f} ms" if ms < 100 else f"{ms:.0f} ms"
    return f"{exposure_us / 1_000_000:.2f} s"
