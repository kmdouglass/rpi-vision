"""The camera service: the one owner of the camera, which front ends such as the touch screen GUI use.

It runs the camera in a thread of its own, keeps the latest frame for previews, applies the settings that clients
change, and runs captures. Clients never touch the backend; they call the methods here, which are thread-safe.

Several front ends can share it (the touch screen and the HTTP API). Each change is published as an `Event`, so that
every front end shows it, and one client at a time can take control (`acquire_control`): until it releases control or
control expires, commands without its token are refused with `ControlLocked`.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Self

from .backend import Backend, Frame, FrameInterrupted, SensorMode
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
# A change of mode, exposure or gain interrupts a frame in progress if the exposure is at least this long, in
# microseconds, so that it takes effect at once instead of after the frame. Shorter frames end soon anyway, sooner than
# restarting the camera would take.
INTERRUPT_EXPOSURE_US = 1_000_000
# Control lapses this many seconds after the last request of the client that holds it, so that a client that crashes
# does not leave the touch screen locked.
CONTROL_TTL_S = 30.0
MAX_CLIENT_NAME = 64
EVENT_HISTORY = 256


class ControlLocked(Exception):
    """A command came without the token of the client that controls the camera."""

    def __init__(self, client: str) -> None:
        super().__init__(f"the camera is controlled by {client}")
        self.client = client


class ControlExpired(Exception):
    """A client tried to renew control with a token that no longer holds it, because control expired or was
    released. It has to take control again, knowing that others may have changed the settings meanwhile."""

    def __init__(self) -> None:
        super().__init__("control expired or was released; take it again without the old token")


class InvalidSettings(ValueError):
    """A change of settings that cannot be applied, even after clamping."""


class ServiceStopped(RuntimeError):
    """The service stopped while a client waited for it."""


@dataclass(frozen=True)
class CaptureResult:
    id: int
    base: Path
    files: tuple[Path, ...]
    n_frames: int
    settled: bool
    requested_at: datetime
    finished: datetime
    error: str | None = None

    @property
    def name(self) -> str:
        return self.base.name


@dataclass(frozen=True)
class ControlState:
    """Who controls the camera: `client` is None when nobody does."""

    client: str | None = None
    expires_in_s: float | None = None

    @property
    def held(self) -> bool:
        return self.client is not None


@dataclass(frozen=True)
class Event:
    """A change of state, for front ends that show it: `kind` is `settings` (data: `Settings`), `capture`
    (`CaptureResult`), `control` (`ControlState`) or `error` (`str`)."""

    seq: int
    kind: str
    data: object

    KINDS = frozenset({"settings", "capture", "control", "error"})

    def __post_init__(self) -> None:
        if self.kind not in self.KINDS:
            raise ValueError(f"unknown event kind {self.kind!r}")


@dataclass(frozen=True)
class SnapResult:
    """A frame taken with `settings`, cropped to their ROI."""

    frame: Frame
    settings: Settings
    settled: bool


@dataclass(frozen=True)
class _Control:
    token: str
    client: str
    expires_at: float
    requests_in_progress: int = 0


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
        *,
        control_ttl_s: float = CONTROL_TTL_S,
        clock: Callable[[], float] = time.monotonic,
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
        self._settings = self._validated(Settings(), settings or Settings(), rescale_roi=False)
        self._controls_dirty = False
        self._mode_dirty = False
        self._latest: Frame | None = None
        self._pending: deque[tuple[int, datetime]] = deque()
        self._next_capture_id = 1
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
        self._events: deque[Event] = deque(maxlen=EVENT_HISTORY)
        self._event_seq = 0
        self._control: _Control | None = None
        self._control_ttl_s = control_ttl_s
        self._clock = clock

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
        # Stop waiting for a frame, however long its exposure.
        self.backend.interrupt()
        if self._thread is not None:
            # The thread stops waiting for its frame, then saves what a running capture has so far. Allow for a few
            # long exposures all the same, in case the camera does not respond to the interruption.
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

    def mode_exposure_limits(self, mode_index: int) -> tuple[float, float]:
        """The shortest and longest exposures in a sensor mode: the mode's own limits, within the camera's."""
        low, high = self.exposure_limits
        limits = self.modes[mode_index].exposure_limits
        if limits is not None:
            low, high = max(low, limits[0]), min(high, limits[1])
        return low, high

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

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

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

    @property
    def last_event_seq(self) -> int:
        with self._lock:
            return self._event_seq

    def events_after(self, seq: int, timeout: float) -> list[Event]:
        """The events newer than `seq`, waiting up to `timeout` seconds for one; an empty list if none comes or the
        service stops. Only the latest `EVENT_HISTORY` events are kept."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while True:
                events = [e for e in self._events if e.seq > seq]
                remaining = deadline - time.monotonic()
                if events or remaining <= 0 or not self._running:
                    return events
                self._lock.wait(remaining)

    # Commands from clients. Each takes the token of the client that sends it, if it has one, and raises
    # `ControlLocked` if another client controls the camera.

    def update(self, token: str | None = None, **changes: object) -> Settings:
        """Change settings; values are clamped to what the camera supports. Returns the settings now in force.

        A new `mode_index` without a new `roi` rescales the current ROI to the new mode; an `roi` given with it is in
        the new mode's pixels. An ROI that would be smaller than `Roi.MIN_SIZE` raises `InvalidSettings`.
        """
        with self._lock:
            self._check_control(token)
            old = self._settings
            new = self._validated(old, old.with_changes(**changes), rescale_roi="roi" not in changes)
            if changes.get("roi") is not None and new.roi is None:
                raise InvalidSettings(f"the ROI must be at least {Roi.MIN_SIZE} pixels wide and high within the frame")
            mode_changed = new.mode_index != old.mode_index
            controls_changed = (new.exposure_us, new.gain) != (old.exposure_us, old.gain)
            if mode_changed:
                self._mode_dirty = True
            if controls_changed:
                self._controls_dirty = True
            if (mode_changed or controls_changed) and old.exposure_us >= INTERRUPT_EXPOSURE_US and not self._capturing:
                # Do not wait for the end of a long exposure with the old settings. A capture in progress keeps its
                # settings and is not interrupted.
                self.backend.interrupt()
            self._settings = new
            if new != old:
                self._emit("settings", new)
            return new

    def request_capture(self, token: str | None = None) -> int | None:
        """Start a capture with the settings in force when it starts, and return its id. Refused (returns None)
        while one is still pending, running or being written, so that bursts never pile up in memory."""
        with self._lock:
            self._check_control(token)
            if self._pending or self._capturing or self._writes_in_flight > 0:
                return None
            capture_id = self._next_capture_id
            self._next_capture_id += 1
            self._pending.append((capture_id, datetime.now(UTC)))
            self._message = "Capturing..."
            self._lock.notify_all()
            return capture_id

    def snap(self, token: str | None = None, timeout: float | None = None) -> SnapResult:
        """Wait for the next frame taken with the current settings and return it, cropped to the ROI.

        As for a capture, that is the first new frame of the current sensor mode whose exposure and gain match the
        settings (`is_settled`), or the `SETTLE_TIMEOUT_FRAMES`-th, unsettled, if none does. If the settings change
        while it waits, it waits for the new ones. Raises `TimeoutError` after `timeout` seconds (by default 5 s plus
        20 exposure times) and `ServiceStopped` if the service stops.
        """
        with self._lock:
            self._check_control(token)
            settings = self._settings
            if timeout is None:
                timeout = 5.0 + 20 * settings.exposure_us / 1e6
            deadline = time.monotonic() + timeout
            after = self._latest.sequence if self._latest is not None else -1
            seen = 0
            while self._running:
                frame = self._latest
                if frame is not None and frame.sequence > after:
                    after = frame.sequence
                    if self._settings != settings:
                        settings, seen = self._settings, 0
                    elif frame.raw.shape[::-1] == self.modes[settings.mode_index].size:
                        seen += 1
                        settled = is_settled(frame, settings)
                        if settled or seen >= SETTLE_TIMEOUT_FRAMES:
                            return SnapResult(replace(frame, raw=crop(frame.raw, settings.roi)), settings, settled)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"no frame with the current settings within {timeout:.1f} s")
                self._lock.wait(remaining)
            raise ServiceStopped("the camera service stopped")

    # Control

    def control_state(self) -> ControlState:
        with self._lock:
            self._expire_control()
            return self._control_state()

    def acquire_control(self, client: str = "", token: str | None = None) -> tuple[str, ControlState]:
        """Take control of the camera for `client`, or renew it with the `token` it was given (the name can then be
        left out). Returns the token and the new state. Raises `ControlLocked` if another client has control, and
        `ControlExpired` if `token` no longer holds it."""
        client = str(client).strip()
        if len(client) > MAX_CLIENT_NAME:
            raise ValueError(f"the client name must be 1 to {MAX_CLIENT_NAME} characters")
        with self._lock:
            self._expire_control()
            control = self._control
            if control is not None and control.token != token:
                raise ControlLocked(control.client)
            if control is None and token is not None:
                raise ControlExpired()
            expires_at = self._clock() + self._control_ttl_s
            if control is None:
                if not client:
                    raise ValueError(f"the client name must be 1 to {MAX_CLIENT_NAME} characters")
                self._control = _Control(secrets.token_urlsafe(16), client, expires_at)
                self._emit("control", self._control_state())
            else:
                self._control = replace(control, client=client or control.client, expires_at=expires_at)
            return self._control.token, self._control_state()

    def release_control(self, token: str | None) -> None:
        """Give up control. Nothing happens if nobody has control; raises `ControlLocked` if another client has."""
        with self._lock:
            self._expire_control()
            if self._control is None:
                return
            self._check_control(token)
            self._control = None
            self._emit("control", self._control_state())

    @contextmanager
    def using_control(self, token: str | None) -> Iterator[None]:
        """Keep control from expiring while a request with its token runs, and renew it when the request ends.
        Does nothing for a token that does not hold control."""
        with self._lock:
            self._expire_control()
            holds = token is not None and self._control is not None and self._control.token == token
            if holds:
                assert self._control is not None
                self._control = replace(self._control, requests_in_progress=self._control.requests_in_progress + 1)
        try:
            yield
        finally:
            if holds:
                with self._lock:
                    control = self._control
                    if control is not None and control.token == token:
                        self._control = replace(
                            control,
                            requests_in_progress=control.requests_in_progress - 1,
                            expires_at=self._clock() + self._control_ttl_s,
                        )

    # Internals

    def _emit(self, kind: str, data: object) -> None:
        """Publish an event; the caller holds the lock."""
        self._event_seq += 1
        self._events.append(Event(self._event_seq, kind, data))
        self._lock.notify_all()

    def _control_state(self) -> ControlState:
        control = self._control
        if control is None:
            return ControlState()
        if control.requests_in_progress > 0:
            return ControlState(control.client, self._control_ttl_s)
        return ControlState(control.client, max(control.expires_at - self._clock(), 0.0))

    def _check_control(self, token: str | None) -> None:
        """Raise `ControlLocked` unless nobody has control or `token` holds it; the caller holds the lock."""
        self._expire_control()
        if self._control is not None and self._control.token != token:
            raise ControlLocked(self._control.client)

    def _expire_control(self) -> None:
        control = self._control
        if control is not None and control.requests_in_progress == 0 and self._clock() >= control.expires_at:
            log.info("control by %s expired", control.client)
            self._control = None
            self._emit("control", self._control_state())

    def _validated(self, old: Settings, new: Settings, rescale_roi: bool) -> Settings:
        mode_index = int(clamp(int(new.mode_index), 0, len(self.modes) - 1))
        mode = self.modes[mode_index]
        roi = new.roi
        if roi is not None and mode_index != old.mode_index and rescale_roi:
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
            exposure_us=float(round(clamp(float(new.exposure_us), *self.mode_exposure_limits(mode_index)))),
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
                self._expire_control()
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
                        capture_id, requested_at = self._pending.popleft()
                        self._capturing = True
                    try:
                        self._capture(capture_id, settings, requested_at, settled=is_settled(frame, settings))
                    finally:
                        with self._lock:
                            self._capturing = False
            except FrameInterrupted:
                # A change of settings or `stop`: restart the camera with the settings now in force, if still running.
                try:
                    self.backend.stop()
                except Exception:
                    log.exception("could not stop the camera")
                started = False
            except Exception as exc:  # keep the service alive; the camera is restarted
                log.exception("camera error")
                with self._lock:
                    self._error = f"{type(exc).__name__}: {exc}"
                    self._message = "Camera error, restarting"
                    self._emit("error", self._error)
                try:
                    self.backend.stop()
                except Exception:
                    log.exception("could not stop the camera")
                started = False
                time.sleep(1.0)

    def _capture(self, capture_id: int, settings: Settings, requested_at: datetime, settled: bool) -> None:
        base = capture_base(self.out_dir, datetime.now(UTC), settings.label)
        try:
            self._take_capture(capture_id, base, settings, requested_at, settled)
        except Exception as exc:
            # Record the failure, so that it shows in the list of captures and in the status after the camera
            # restarts, then let the camera loop restart the camera.
            error = f"{type(exc).__name__}: {exc}"
            result = CaptureResult(capture_id, base, (), 0, settled, requested_at, datetime.now(UTC), error)
            with self._lock:
                self._captures.append(result)
                if isinstance(exc, FrameInterrupted):
                    # Only `stop` interrupts a capture, and no camera error follows to show the status after.
                    self._message = f"Capture {base.name} interrupted"
                else:
                    self._message_after_error = f"Capture {base.name} failed: {error}"
                self._emit("capture", result)
            raise

    def _take_capture(
        self, capture_id: int, base: Path, settings: Settings, requested_at: datetime, settled: bool
    ) -> None:
        mode = self.modes[settings.mode_index]
        base.parent.mkdir(parents=True, exist_ok=True)
        frames: list[Frame] = []
        restarts = 0
        while len(frames) < settings.n_frames:
            i = len(frames)
            path = dng_path(base, i) if settings.save_dng else None
            try:
                frame = self.backend.next_frame(dng_path=path)
            except FrameInterrupted:
                if self._running and restarts < 3:
                    # An interruption left over from a change of settings made before the capture started (changes
                    # during a capture do not interrupt it): restart the camera with the capture's settings, and take
                    # the frame again.
                    restarts += 1
                    self.backend.stop()
                    self.backend.start(mode, settings.exposure_us, settings.gain)
                    continue
                if not frames:
                    raise
                break  # stopping: save the frames taken so far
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
        self._writer.submit(self._write, capture_id, base, frames, metadata, settings.save_npy, settled, requested_at)

    def _write(
        self,
        capture_id: int,
        base: Path,
        frames: list[Frame],
        metadata: dict,
        save_npy: bool,
        settled: bool,
        requested_at: datetime,
    ) -> None:
        error = None
        files: list[Path] = []
        try:
            files = write_capture(base, frames, metadata, save_npy)
        except Exception as exc:
            log.exception("could not write %s", base)
            error = f"{type(exc).__name__}: {exc}"
        result = CaptureResult(
            capture_id, base, tuple(files), len(frames), settled, requested_at, datetime.now(UTC), error
        )
        with self._lock:
            self._writes_in_flight -= 1
            self._captures.append(result)
            self._emit("capture", result)
            if error:
                self._message = f"Save failed: {error}"
            else:
                self._message = f"Saved {base.name}" + ("" if settled else " (exposure not settled)")
            self._lock.notify_all()
