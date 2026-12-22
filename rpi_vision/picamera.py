"""The Raspberry Pi camera through Picamera2 (and so libcamera), with manual exposure and gain and a raw stream.

Picamera2 is imported only when this backend is created, so that the rest of the package works without it. Install it
on Raspberry Pi OS with `sudo apt install python3-picamera2`; the version on PyPI needs the Raspberry Pi build of
libcamera all the same.
"""

from __future__ import annotations

import logging
import math
import os
import re
import threading
from concurrent.futures import CancelledError
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from .backend import Frame, FrameInterrupted, SensorMode

# The ISP's processed output is required by libcamera but unused: previews are made from the raw stream. Keep it small.
MAIN_SIZE = (640, 480)
# While waiting for a frame, check this often (in seconds) whether to stop waiting.
INTERRUPT_POLL_S = 0.1


def parse_raw_format(fmt: str, bit_depth: int) -> tuple[str, int]:
    """The Bayer order and the right shift that turns stored samples into native DN, from a raw format name.

    Unpacked formats store one sample per 16-bit word. On a Raspberry Pi 4 they are right-aligned (`SRGGB12`); on a
    Raspberry Pi 5 Picamera2 reports them as 16-bit (`SRGGB16`) and left-aligned, with the padding at the least
    significant end. Packed (`_CSI2P`) and compressed (`PISP_COMP`) formats are refused: request unpacked data.
    """
    match = re.fullmatch(r"S([RGB]{4})(\d+)", fmt)
    if match is None:
        raise ValueError(f"raw format {fmt!r} is not an unpacked Bayer format")
    order, stored_bits = match.group(1), int(match.group(2))
    if stored_bits == 16 and bit_depth < 16:
        return order, 16 - bit_depth
    if stored_bits == bit_depth:
        return order, 0
    raise ValueError(f"raw format {fmt!r} does not match a {bit_depth}-bit sensor mode")


def quiet_logs() -> None:
    """Show only warnings and errors from libcamera and Picamera2, which otherwise log every step of configuring the
    camera. Call before the backend is created: libcamera reads its log level when Picamera2 is first imported. A
    `LIBCAMERA_LOG_LEVELS` already set in the environment wins."""
    os.environ.setdefault("LIBCAMERA_LOG_LEVELS", "*:WARN")
    logging.getLogger("picamera2").setLevel(logging.WARNING)


class PicameraBackend:
    supports_dng = True

    def __init__(self, camera_index: int = 0) -> None:
        from picamera2 import Picamera2  # deferred: only on a Raspberry Pi

        self._picam2: Any = Picamera2(camera_index)
        properties = self._picam2.camera_properties
        self.model = str(properties.get("Model", "unknown"))
        self._unpacked: dict[tuple[tuple[int, int], int], str] = {}
        self._mode: SensorMode | None = None
        # Reading the sensor modes configures the camera in each one, which updates the controls' limits: before, they
        # describe only the default configuration (an exposure of at most one frame at 15 fps, a gain of at most 16).
        # So the modes come first, and the controls after. Even then, the frame duration limits are those of the last
        # mode probed; `_manual_controls` uses each mode's own frame rate instead.
        self._modes = self._read_modes()
        self._controls = self._picam2.camera_controls
        self._order = "RGGB"
        self._shift = 0
        self._bit_depth = 12
        self._size = (0, 0)
        self._stride = 0
        self._sequence = 0
        self._running = False
        self._interrupt = threading.Event()

    def _read_modes(self) -> list[SensorMode]:
        modes = []
        for m in self._picam2.sensor_modes:
            bit_depth = int(m["bit_depth"])
            if bit_depth < 12:
                continue  # the IMX477's 10-bit mode is a small crop; the measurements want 12 bits
            size = tuple(m["size"])
            # The mode's unpacked format names the sensor's own Bayer order, such as SBGGR12.
            self._unpacked[(size, bit_depth)] = str(m.get("unpacked") or f"SRGGB{bit_depth}")
            exposure = m.get("exposure_limits")
            modes.append(
                SensorMode(
                    size=size,
                    bit_depth=bit_depth,
                    crop_limits=tuple(m["crop_limits"]),
                    max_fps=float(m.get("fps", 0.0)),
                    exposure_limits=(float(max(exposure[0], 1)), float(exposure[1])) if exposure else None,
                )
            )
        # Binned (faster) modes first, so that the default mode is the quick one.
        modes.sort(key=lambda mode: mode.size[0] * mode.size[1])
        # Prefer modes that read the whole pixel array; drop cropped variants of the same binning.
        full = [
            m
            for m in modes
            if m.crop_limits[2] * m.crop_limits[3] >= 0.9 * max(n.crop_limits[2] * n.crop_limits[3] for n in modes)
        ]
        return full or modes

    def sensor_modes(self) -> list[SensorMode]:
        return list(self._modes)

    def exposure_limits(self) -> tuple[float, float]:
        """The shortest and longest exposures of any of the modes, as the sensor modes report them. Each mode has
        limits of its own (`SensorMode.exposure_limits`), which the service applies."""
        limits = [m.exposure_limits for m in self._modes if m.exposure_limits is not None]
        if limits:
            low, high = min(lo for lo, _ in limits), max(hi for _, hi in limits)
        else:
            low, high, _ = self._controls["ExposureTime"]
        return (float(max(low, 1)), float(high))

    def gain_limits(self) -> tuple[float, float]:
        low, high, _ = self._controls["AnalogueGain"]
        return (float(max(low, 1.0)), float(high))

    def _manual_controls(self, exposure_us: float, gain: float) -> dict[str, Any]:
        controls: dict[str, Any] = {"ExposureTime": round(exposure_us), "AnalogueGain": float(gain)}
        # libcamera 0.5 split AeEnable into ExposureTimeMode and AnalogueGainMode; support both.
        if "ExposureTimeMode" in self._controls:
            controls["ExposureTimeMode"] = 1  # manual
        if "AnalogueGainMode" in self._controls:
            controls["AnalogueGainMode"] = 1  # manual
        if "AeEnable" in self._controls and "ExposureTimeMode" not in self._controls:
            controls["AeEnable"] = False
        if "AwbEnable" in self._controls:
            controls["AwbEnable"] = False
        if "FrameDurationLimits" in self._controls:
            # Let the frame time stretch to fit long exposures and shrink for short ones, down to the shortest frame of
            # the current mode. The control's own lower limit is that of whichever mode was configured last.
            low, high, _ = self._controls["FrameDurationLimits"]
            if self._mode is not None and self._mode.max_fps > 0:
                low = math.ceil(1e6 / self._mode.max_fps)
            controls["FrameDurationLimits"] = (int(low), int(high))
        return controls

    def start(self, mode: SensorMode, exposure_us: float, gain: float) -> None:
        self._mode = mode
        self._interrupt.clear()
        # Picamera2 turns a request for unpacked raw into 16-bit, left-aligned samples on a Pi 5.
        unpacked = self._unpacked.get((mode.size, mode.bit_depth), f"SRGGB{mode.bit_depth}")
        config = self._picam2.create_video_configuration(
            main={"size": MAIN_SIZE, "format": "YUV420"},
            raw={"size": mode.size, "format": unpacked},
            sensor={"output_size": mode.size, "bit_depth": mode.bit_depth},
            controls=self._manual_controls(exposure_us, gain),
            buffer_count=4,
            queue=False,
        )
        self._picam2.configure(config)
        raw_config = self._picam2.camera_configuration()["raw"]
        self._order, self._shift = parse_raw_format(str(raw_config["format"]), mode.bit_depth)
        self._bit_depth = mode.bit_depth
        self._size = tuple(raw_config["size"])
        self._stride = int(raw_config["stride"])
        self._picam2.start()
        self._running = True

    def stop(self) -> None:
        if self._running:
            self._picam2.stop()
            self._running = False

    def close(self) -> None:
        self.stop()
        self._picam2.close()

    def set_controls(self, exposure_us: float, gain: float) -> None:
        self._picam2.set_controls(self._manual_controls(exposure_us, gain))

    def interrupt(self) -> None:
        self._interrupt.set()

    def _wait_for_request(self) -> Any:
        """The next completed request. Waits in short steps, so that an interruption ends the wait within
        `INTERRUPT_POLL_S` even during an exposure of minutes."""
        job = self._picam2.capture_request(wait=False)
        while True:
            if self._interrupt.is_set():
                self._interrupt.clear()
                self._abandon(job)
                raise FrameInterrupted("interrupted while waiting for a frame")
            try:
                return self._picam2.wait(job, timeout=INTERRUPT_POLL_S)
            except TimeoutError:
                continue

    def _abandon(self, job: Any) -> None:
        """Drop a request job that is no longer wanted. The caller stops the camera next."""
        self._picam2.cancel_all_and_flush()
        try:
            # The job may have completed just before it was cancelled: give its request back to the camera.
            request = job.get_result(timeout=0)
        except (CancelledError, TimeoutError):
            return
        request.release()

    def next_frame(self, dng_path: Path | None = None) -> Frame:
        request = self._wait_for_request()
        try:
            received = datetime.now(UTC)
            buffer = request.make_buffer("raw")
            metadata = dict(request.get_metadata())
            if dng_path is not None:
                dng_path.parent.mkdir(parents=True, exist_ok=True)
                request.save_dng(str(dng_path))
        finally:
            request.release()
        width, height = self._size
        words = np.frombuffer(buffer, dtype="<u2", count=height * self._stride // 2).reshape(height, self._stride // 2)
        raw = words[:, :width]
        raw = (raw >> self._shift) if self._shift else raw.copy()
        # SensorBlackLevels are given on a 16-bit scale whatever the sensor's depth.
        black16 = metadata.get("SensorBlackLevels") or [4096, 4096, 4096, 4096]
        black = tuple(float(b) / (1 << (16 - self._bit_depth)) for b in black16)
        self._sequence += 1
        return Frame(
            raw=np.ascontiguousarray(raw, dtype=np.uint16),
            bayer_order=self._order,
            bit_depth=self._bit_depth,
            black_levels=black,
            metadata=metadata,
            received=received,
            sequence=self._sequence,
            dng_path=dng_path,
        )
