"""Preview images and exposure statistics computed from raw frames, shared by the GUI and the web server.

The preview shows the green channel of the raw Bayer data, linearly, because the measurements use linear raw values
of the green pixels (the transmitted light through a GFP filter set falls mostly on them). What the preview shows is
what gets saved, without the image signal processor's tone curve or white balance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .backend import Frame
from .settings import Roi

SATURATED_COLOR = (255, 0, 0)
ROI_COLOR = (255, 210, 0)


def green_positions(bayer_order: str) -> tuple[tuple[int, int], tuple[int, int]]:
    """The (row, column) offsets of the two green pixels in each 2x2 Bayer cell."""
    order = bayer_order.upper()
    if order in ("RGGB", "BGGR"):
        return (0, 1), (1, 0)
    if order in ("GRBG", "GBRG"):
        return (0, 0), (1, 1)
    raise ValueError(f"unknown Bayer order {bayer_order!r}")


def green_channel(raw: np.ndarray, bayer_order: str, step: int = 1) -> tuple[np.ndarray, np.ndarray]:
    """The two green planes of a Bayer mosaic, each taking one pixel from every `step`-th 2x2 cell in each direction.

    The raw array must start on a cell boundary (even offsets). Returns two uint16 arrays of the same shape.
    """
    (r0, c0), (r1, c1) = green_positions(bayer_order)
    stride = 2 * step
    g0 = raw[r0::stride, c0::stride]
    g1 = raw[r1::stride, c1::stride]
    rows = min(g0.shape[0], g1.shape[0])
    cols = min(g0.shape[1], g1.shape[1])
    return g0[:rows, :cols], g1[:rows, :cols]


@dataclass(frozen=True)
class ExposureStats:
    """Statistics of the green pixels in the region shown, in native DN with the black level included."""

    max_dn: int
    mean_dn: float
    black_dn: float
    white_dn: int
    saturated_fraction: float
    histogram: np.ndarray  # counts in `HISTOGRAM_BINS` equal bins from 0 to the white level
    exposure_us: float | None
    gain: float | None

    @property
    def headroom_stops(self) -> float:
        """How many stops the brightest pixel could still rise, above black, before it saturates."""
        signal = self.max_dn - self.black_dn
        if signal <= 0:
            return math.inf
        return math.log2(max(self.white_dn - self.black_dn, 1) / signal)


HISTOGRAM_BINS = 64


@dataclass(frozen=True)
class View:
    """How a client wants the preview: the largest size, whether to show only the ROI, and the display scaling.

    With `stretch`, the display spans black to the brightest pixel shown; otherwise black to the white level, so that
    brightness on screen is proportional to the saved values.
    """

    max_width: int = 640
    max_height: int = 480
    zoom_to_roi: bool = False
    stretch: bool = False
    show_saturation: bool = True


@dataclass(frozen=True)
class Preview:
    rgb: np.ndarray  # (height, width, 3) uint8, C-contiguous
    stats: ExposureStats
    # The raw-pixel rectangle the preview covers, (x, y, width, height), and raw pixels per preview pixel, so that a
    # client can map a point on the preview back to raw coordinates.
    region: tuple[int, int, int, int]
    scale: float


def render(frame: Frame, roi: Roi | None, view: View) -> Preview:
    """The preview image and statistics of a frame, as `view` asks for them."""
    raw = frame.raw
    height, width = raw.shape
    region = (0, 0, width, height)
    if view.zoom_to_roi and roi is not None:
        aligned = roi.aligned((width, height))
        if aligned is not None:
            region = (aligned.x, aligned.y, aligned.width, aligned.height)
            raw = raw[aligned.y : aligned.y + aligned.height, aligned.x : aligned.x + aligned.width]

    cells_w, cells_h = raw.shape[1] // 2, raw.shape[0] // 2
    step = max(1, math.ceil(cells_w / view.max_width), math.ceil(cells_h / view.max_height))
    g0, g1 = green_channel(raw, frame.bayer_order, step)
    green_max = np.maximum(g0, g1)
    green = (g0.astype(np.float32) + g1) * 0.5

    stats = exposure_stats(frame, roi)

    black = frame.black_level
    top = float(stats.max_dn) if view.stretch else float(frame.white_level)
    span = max(top - black, 1.0)
    level = np.clip((green - black) * (255.0 / span), 0, 255).astype(np.uint8)
    rgb = np.repeat(level[:, :, None], 3, axis=2)
    if view.show_saturation:
        rgb[green_max >= frame.white_level] = SATURATED_COLOR
    return Preview(np.ascontiguousarray(rgb), stats, region, 2.0 * step)


def exposure_stats(frame: Frame, roi: Roi | None) -> ExposureStats:
    """Statistics of every green pixel in the ROI, or in the whole frame without one: what a capture would save."""
    raw = frame.raw
    if roi is not None:
        aligned = roi.aligned((raw.shape[1], raw.shape[0]))
        if aligned is not None:
            raw = raw[aligned.y : aligned.y + aligned.height, aligned.x : aligned.x + aligned.width]
    g0, g1 = green_channel(raw, frame.bayer_order)
    white = frame.white_level
    if g0.size == 0:
        return ExposureStats(
            0,
            0.0,
            frame.black_level,
            white,
            0.0,
            np.zeros(HISTOGRAM_BINS, np.int64),
            frame.exposure_us,
            frame.analogue_gain,
        )
    shift = max(frame.bit_depth - int(math.log2(HISTOGRAM_BINS)), 0)
    hist = np.zeros(HISTOGRAM_BINS, np.int64)
    saturated = 0
    for plane in (g0, g1):
        counts = np.bincount((plane >> shift).ravel(), minlength=HISTOGRAM_BINS)
        hist += counts[:HISTOGRAM_BINS]
        saturated += int(np.count_nonzero(plane >= white))
    return ExposureStats(
        max_dn=int(max(g0.max(), g1.max())),
        mean_dn=(float(g0.mean()) + float(g1.mean())) / 2,
        black_dn=frame.black_level,
        white_dn=white,
        saturated_fraction=saturated / (2 * g0.size),
        histogram=hist,
        exposure_us=frame.exposure_us,
        gain=frame.analogue_gain,
    )
