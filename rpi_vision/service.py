"""The camera service: the one owner of the camera, which front ends such as the touch screen GUI use.

It runs the camera in a thread of its own, keeps the latest frame for previews, applies the settings that clients
change, and runs captures. Clients never touch the backend; they call the methods here, which are thread-safe.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from .backend import Backend, Frame, SensorMode
from .settings import MAX_FRAMES, Roi, Settings, clamp
from .storage import capture_base, capture_metadata, crop, dng_path, write_capture
from .versions import SoftwareVersions, collect

log = logging.getLogger(__name__)

# After a change of exposure or gain, a capture waits for a frame whose metadata shows the new values, for at most this
# many frames. If they never match (the sensor rounds exposure to whole lines), it captures anyway and records
# `settled: false`.
SETTLE_TIMEOUT_FRAMES = 15
# A burst is held in memory until it is written, and only one capture runs or waits at a time; this caps its size so
# that it fits beside the GUI on a 2 GB Raspberry Pi.
MAX_BURST_BYTES = 512 << 20


@dataclass(frozen=True)
class CaptureResult:
    base: Path
    files: tuple[Path, ...]
    n_frames: int
    settled: bool
    finished: datetime
    error: str | None = None

    @property
    def name(self) -> str:
        return self.base.name


def is_settled(frame: Frame, settings: Settings) -> bool:
    """Whether a frame was taken with the requested exposure and gain, within the sensor's rounding."""
    exposure, gain = frame.exposure_us, frame.analogue_gain
    if exposure is None or gain is None:
        return True
    exposure_ok = abs(exposure - settings.exposure_us) <= max(0.03 * settings.exposure_us, 30.0)
    gain_ok = abs(gain - settings.gain) <= 0.03 * settings.gain + 0.01
    return exposure_ok and gain_ok


def max_frames(mode: SensorMode) -> int:
    """The most frames one capture may hold in this mode."""
    frame_bytes = 2 * mode.size[0] * mode.size[1]
    return max(1, min(MAX_FRAMES, MAX_BURST_BYTES // frame_bytes))


class CameraService:
    def __init__(
        self,
        backend: Backend,
        out_dir: Path,
        settings: Settings | None = None,
        software: SoftwareVersions | None = None,
    ) -> None:
        self.backend = backend
        self.software = software if software is not None else collect()
        self.out_dir = Path(out_dir)
        self.modes: list[SensorMode] = backend.sensor_modes()
        if not self.modes:
            raise RuntimeError("the camera reports no sensor modes")
        self.exposure_limits = backend.exposure_limits()
        self.gain_limits = backend.gain_limits()
        self.model = backend.model

        self._lock = threading.Condition()
        self._settings = self._validated(Settings(), settings or Settings())
        self._controls_dirty = False
        self._mode_dirty = False
        self._latest: Frame | None = None
        self._pending: deque[datetime] = deque()
        self._capturing = False
        self._writes_in_flight = 0
        self._captures: deque[CaptureResult] = deque(maxlen=200)
        self._message = ""
        self._error: str | None = None
        # The status to show once frames arrive again after a camera error.
        self._message_after_error = "Camera restarted"
        self._running = False
        self._thread: threading.Thread | None = None
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rpi-vision-writer")

    # Lifecycle

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
        self._thread = threading.Thread(target=self._run, name="rpi-vision-camera", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._lock.notify_all()
        if self._thread is not None:
            # The thread finishes the frame it is waiting for, which takes up to one exposure, then saves what a
            # running capture has so far. Allow for a few long exposures before giving up on it.
            timeout = 10.0 + 3 * self.settings.exposure_us / 1e6
            self._thread.join(timeout=timeout)
            if self._thread.is_alive():
                # Closing the camera or the writer now would race the thread, which still uses both. It is a
                # daemon thread, so leave everything to the end of the process.
                log.error("the camera thread did not stop within %.0f s; not closing the camera", timeout)
                return
            self._thread = None
        self._writer.shutdown(wait=True)
        try:
            self.backend.stop()
        finally:
            self.backend.close()

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # State for clients

    @property
    def settings(self) -> Settings:
        with self._lock:
            return self._settings

    @property
    def mode(self) -> SensorMode:
        return self.modes[self.settings.mode_index]

    def max_frames(self) -> int:
        return max_frames(self.mode)

    def latest_frame(self) -> Frame | None:
        with self._lock:
            return self._latest

    def wait_for_frame(self, after_sequence: int, timeout: float) -> Frame | None:
        """The first frame newer than `after_sequence`, or None if none arrives within `timeout` seconds."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._running:
                if self._latest is not None and self._latest.sequence > after_sequence:
                    return self._latest
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._lock.wait(remaining)
            return None

    def captures(self) -> list[CaptureResult]:
        """Captures of this session, newest first."""
        with self._lock:
            return list(reversed(self._captures))

    @property
    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending) or self._capturing or self._writes_in_flight > 0

    @property
    def message(self) -> str:
        with self._lock:
            return self._message

    @property
    def error(self) -> str | None:
        with self._lock:
            return self._error

    # Commands from clients

    def update(self, **changes: object) -> Settings:
        """Change settings; values are clamped to what the camera supports. Returns the settings now in force."""
        with self._lock:
            old = self._settings
            new = self._validated(old, old.with_changes(**changes))
            if new.mode_index != old.mode_index:
                self._mode_dirty = True
            if (new.exposure_us, new.gain) != (old.exposure_us, old.gain):
                self._controls_dirty = True
            self._settings = new
            return new

    def request_capture(self) -> bool:
        """Start a capture with the settings in force when it starts. Refused (returns False) while one is still
        pending, running or being written, so that bursts never pile up in memory."""
        with self._lock:
            if self._pending or self._capturing or self._writes_in_flight > 0:
                return False
            self._pending.append(datetime.now(UTC))
            self._message = "Capturing..."
            self._lock.notify_all()
            return True

    # Internals

    def _validated(self, old: Settings, new: Settings) -> Settings:
        mode_index = int(clamp(int(new.mode_index), 0, len(self.modes) - 1))
        mode = self.modes[mode_index]
        roi = new.roi
        if roi is not None and mode_index != old.mode_index and new.roi == old.roi:
            # The ROI is in the old mode's pixels; rescale it to the new mode.
            old_size = self.modes[old.mode_index].size
            fx, fy = mode.size[0] / old_size[0], mode.size[1] / old_size[1]
            roi = Roi(round(roi.x * fx), round(roi.y * fy), round(roi.width * fx), round(roi.height * fy))
        if roi is not None:
            roi = roi.aligned(mode.size)
        save_dng = bool(new.save_dng) and self.backend.supports_dng
        # Without either format a capture would save only its metadata, so the .npy stays on.
        save_npy = bool(new.save_npy) or not save_dng
        return replace(
            new,
            mode_index=mode_index,
            exposure_us=float(round(clamp(float(new.exposure_us), *self.exposure_limits))),
            gain=round(clamp(float(new.gain), *self.gain_limits), 3),
            n_frames=int(clamp(int(new.n_frames), 1, max_frames(mode))),
            roi=roi,
            save_npy=save_npy,
            save_dng=save_dng,
            label=str(new.label)[:100],
        )

    def _publish(self, frame: Frame) -> None:
        with self._lock:
            self._latest = frame
            self._lock.notify_all()

    def _run(self) -> None:
        started = False
        frames_since_change = 0
        while True:
            with self._lock:
                if not self._running:
                    break
                settings = self._settings
                mode_dirty, controls_dirty = self._mode_dirty, self._controls_dirty
                self._mode_dirty = self._controls_dirty = False
                capture_due = bool(self._pending)
            try:
                if not started or mode_dirty:
                    if started:
                        self.backend.stop()
                        started = False
                    self.backend.start(self.modes[settings.mode_index], settings.exposure_us, settings.gain)
                    started = True
                    frames_since_change = 0
                elif controls_dirty:
                    self.backend.set_controls(settings.exposure_us, settings.gain)
                    frames_since_change = 0

                frame = self.backend.next_frame()
                frames_since_change += 1
                self._publish(frame)
                with self._lock:
                    if self._error is not None:
                        self._error = None
                        self._message = self._message_after_error
                        self._message_after_error = "Camera restarted"

                if capture_due and (is_settled(frame, settings) or frames_since_change >= SETTLE_TIMEOUT_FRAMES):
                    with self._lock:
                        if self._settings != settings:
                            # Settings changed while this frame was exposed: take the capture with the new ones, after
                            # the next frame (and after the camera settles, if exposure, gain or mode changed).
                            continue
                        requested_at = self._pending.popleft()
                        self._capturing = True
                    try:
                        self._capture(settings, requested_at, settled=is_settled(frame, settings))
                    finally:
                        with self._lock:
                            self._capturing = False
            except Exception as exc:  # keep the service alive; the camera is restarted
                log.exception("camera error")
                with self._lock:
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._message = "Camera error, restarting"
                try:
                    self.backend.stop()
                except Exception:
                    log.exception("could not stop the camera")
                started = False
                time.sleep(1.0)

    def _capture(self, settings: Settings, requested_at: datetime, settled: bool) -> None:
        base = capture_base(self.out_dir, datetime.now(UTC), settings.label)
        try:
            self._take_capture(base, settings, requested_at, settled)
        except Exception as exc:
            # Record the failure, so that it shows in the list of captures and in the status after the camera
            # restarts, then let the camera loop restart the camera.
            error = f"{type(exc).__name__}: {exc}"
            result = CaptureResult(base, (), 0, settled, datetime.now(UTC), error)
            with self._lock:
                self._captures.append(result)
                self._message_after_error = f"Capture {base.name} failed: {error}"
            raise

    def _take_capture(self, base: Path, settings: Settings, requested_at: datetime, settled: bool) -> None:
        mode = self.modes[settings.mode_index]
        base.parent.mkdir(parents=True, exist_ok=True)
        frames: list[Frame] = []
        for i in range(settings.n_frames):
            path = dng_path(base, i) if settings.save_dng else None
            frame = self.backend.next_frame(dng_path=path)
            self._publish(frame)
            frames.append(replace(frame, raw=crop(frame.raw, settings.roi)))
            if not self._running:
                break
        metadata = capture_metadata(
            base=base,
            frames=frames,
            settings=settings,
            roi=settings.roi,
            mode=mode,
            camera_model=self.model,
            software=self.software,
            settled=settled,
            requested_at=requested_at,
        )
        with self._lock:
            self._writes_in_flight += 1
            self._message = "Saving..."
        self._writer.submit(self._write, base, frames, metadata, settings.save_npy, settled)

    def _write(self, base: Path, frames: list[Frame], metadata: dict, save_npy: bool, settled: bool) -> None:
        error = None
        files: list[Path] = []
        try:
            files = write_capture(base, frames, metadata, save_npy)
        except Exception as exc:
            log.exception("could not write %s", base)
            error = f"{type(exc).__name__}: {exc}"
        result = CaptureResult(base, tuple(files), len(frames), settled, datetime.now(UTC), error)
        with self._lock:
            self._writes_in_flight -= 1
            self._captures.append(result)
            if error:
                self._message = f"Save failed: {error}"
            else:
                self._message = f"Saved {base.name}" + ("" if settled else " (exposure not settled)")
            self._lock.notify_all()
