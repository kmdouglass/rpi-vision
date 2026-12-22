"""A simulated camera with the IMX477's modes, for development and tests without a Raspberry Pi.

It renders a back focal plane as the BFP camera would see it in phase contrast: a faintly lit pupil, a bright
condenser annulus, and the objective's phase ring, which attenuates the light that crosses it. The signal is linear in
exposure time and gain, with shot and read noise, a black level and 12-bit saturation, on an RGGB mosaic whose green
pixels get most of the light.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from .backend import Frame, FrameInterrupted, SensorMode

FULL_SIZE = (4056, 3040)
BLACK_LEVEL = 256.0
# Photoelectrons per second per pixel at the annulus, full resolution, and electrons per DN at unit gain.
ANNULUS_RATE = 1.0e6
ELECTRONS_PER_DN = 3.0
READ_NOISE_DN = 2.0


class SimulatedBackend:
    model = "simulated-imx477"
    supports_dng = False

    def __init__(self, seed: int | None = None, frame_rate_limit: bool = True) -> None:
        self._rng = np.random.default_rng(seed)
        self._frame_rate_limit = frame_rate_limit
        self._mode: SensorMode | None = None
        self._rate: np.ndarray | None = None
        self._exposure_us = 10_000.0
        self._gain = 1.0
        # Controls take effect one frame late, as on a real sensor.
        self._next_controls: tuple[float, float] | None = None
        self._sequence = 0
        self._last_time = 0.0
        self._interrupt = threading.Event()

    def sensor_modes(self) -> list[SensorMode]:
        return [
            SensorMode((2028, 1520), 12, (0, 0, *FULL_SIZE), 40.0),
            SensorMode(FULL_SIZE, 12, (0, 0, *FULL_SIZE), 10.0),
        ]

    def exposure_limits(self) -> tuple[float, float]:
        return (31.0, 10_000_000.0)

    def gain_limits(self) -> tuple[float, float]:
        return (1.0, 22.26)

    def start(self, mode: SensorMode, exposure_us: float, gain: float) -> None:
        self._mode = mode
        self._rate = bfp_rate_image(mode)
        self._exposure_us, self._gain = exposure_us, gain
        self._next_controls = None
        self._interrupt.clear()

    def stop(self) -> None:
        self._mode = None

    def close(self) -> None:
        self._rate = None

    def set_controls(self, exposure_us: float, gain: float) -> None:
        self._next_controls = (exposure_us, gain)

    def interrupt(self) -> None:
        self._interrupt.set()

    def next_frame(self, dng_path: Path | None = None) -> Frame:
        if self._mode is None or self._rate is None:
            raise RuntimeError("camera not started")
        if dng_path is not None:
            raise RuntimeError("the simulated camera cannot write DNG")
        if self._frame_rate_limit:
            period = max(self._exposure_us / 1e6, 1.0 / self._mode.max_fps)
            delay = self._last_time + period - time.monotonic()
            if delay > 0 and self._interrupt.wait(delay):
                self._interrupt.clear()
                raise FrameInterrupted("interrupted during the exposure")
            self._last_time = time.monotonic()
        if self._interrupt.is_set():
            self._interrupt.clear()
            raise FrameInterrupted("interrupted")
        exposure, gain = self._exposure_us, self._gain
        if self._next_controls is not None:
            self._exposure_us, self._gain = self._next_controls
            self._next_controls = None

        electrons = self._rate * np.float32(exposure / 1e6)
        signal = electrons * np.float32(gain / ELECTRONS_PER_DN)
        noise_sd = np.sqrt(electrons) * np.float32(gain / ELECTRONS_PER_DN) + np.float32(READ_NOISE_DN)
        noisy = signal + noise_sd * self._rng.standard_normal(signal.shape, dtype=np.float32) + np.float32(BLACK_LEVEL)
        raw = np.clip(np.rint(noisy), 0, 4095).astype(np.uint16)
        self._sequence += 1
        metadata = {
            "ExposureTime": int(exposure),
            "AnalogueGain": float(gain),
            "DigitalGain": 1.0,
            "SensorBlackLevels": [int(BLACK_LEVEL * 16)] * 4,
            "SensorTimestamp": time.monotonic_ns(),
            "SensorTemperature": 35.0,
            "FrameDuration": int(max(exposure, 1e6 / self._mode.max_fps)),
        }
        return Frame(
            raw=raw,
            bayer_order="RGGB",
            bit_depth=12,
            black_levels=(BLACK_LEVEL,) * 4,
            metadata=metadata,
            received=datetime.now(UTC),
            sequence=self._sequence,
        )


def bfp_rate_image(mode: SensorMode) -> np.ndarray:
    """Photoelectrons per second in each pixel of the mode, for a phase contrast back focal plane."""
    width, height = mode.size
    bin_area = mode.binning**2
    y, x = np.mgrid[0:height, 0:width].astype(np.float32)
    # Normalized radius: the pupil fills 70% of the short side, slightly off center.
    pupil_radius = 0.35 * height
    r = np.hypot(x - 0.52 * width, y - 0.49 * height) / pupil_radius
    # NA scale: the pupil edge is NA 1.4. The annulus spans 0.49-0.57 NA, the ring 0.45-0.60 NA.
    na = 1.4 * r
    pupil = (r <= 1.0).astype(np.float32)
    annulus = ((na >= 0.49) & (na <= 0.57)).astype(np.float32)
    ring = ((na >= 0.45) & (na <= 0.60)).astype(np.float32)
    transmittance = 1.0 - 0.91 * ring
    rate = (0.02 * pupil + annulus) * transmittance * pupil * ANNULUS_RATE * bin_area
    # Green light: red and blue pixels see a few percent of it.
    weight = np.full((2, 2), 0.04, np.float32)
    weight[0, 1] = weight[1, 0] = 1.0  # RGGB greens
    tiled = np.tile(weight, (height // 2 + 1, width // 2 + 1))[:height, :width]
    return (rate * tiled).astype(np.float32)
