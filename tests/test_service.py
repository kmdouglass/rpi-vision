import json
import time
from dataclasses import replace
from datetime import UTC, datetime

import numpy as np
import pytest
from conftest import wait_idle

from rpi_vision.backend import Frame
from rpi_vision.service import CameraService, ControlExpired, ControlLocked, ControlState, is_settled, max_frames
from rpi_vision.settings import Roi, Settings
from rpi_vision.simulated import SimulatedBackend


def test_update_clamps_to_the_camera(service):
    s = service.update(exposure_us=1.0, gain=100.0, n_frames=10_000, mode_index=7, label="x" * 300)
    assert s.exposure_us == 31.0
    assert s.gain == 22.26
    assert s.mode_index == 1
    assert s.n_frames == max_frames(service.modes[1])
    assert len(s.label) == 100
    assert s.save_dng is False  # the simulated camera cannot write DNG
    assert service.update(save_dng=True).save_dng is False
    assert service.update(save_npy=False).save_npy is True  # otherwise a capture would save no pixels


def test_mode_change_rescales_the_roi(service):
    service.update(roi=Roi(100, 200, 300, 400))
    s = service.update(mode_index=1)
    assert s.roi == Roi(200, 400, 600, 800)


def test_capture_writes_cropped_stack_and_metadata(service):
    service.update(exposure_us=5_000, gain=2.0, n_frames=3, roi=Roi(500, 300, 200, 100), label="Ph3 test")
    service.request_capture()
    wait_idle(service)
    (result,) = service.captures()
    assert result.error is None and result.n_frames == 3 and result.settled
    assert "ph3_test" in result.name
    npy = next(p for p in result.files if p.suffix == ".npy")
    stack = np.load(npy)
    assert stack.shape == (3, 100, 200) and stack.dtype == np.uint16
    meta = json.loads(next(p for p in result.files if p.suffix == ".json").read_text())
    assert meta["requested_exposure_time_us"] == 5000
    assert all(f["exposure_time_us"] == 5000 and f["analogue_gain"] == 2.0 for f in meta["frames"])
    assert meta["roi"] == [500, 300, 200, 100]
    assert meta["camera_model"] == "simulated-imx477"
    assert meta["black_level_dn"] == [256.0] * 4
    assert service.message.startswith("Saved")


def test_signal_is_linear_in_exposure(service):
    """The simulated camera, and the capture path, keep raw values proportional to exposure above black."""
    means = []
    for exposure in (2_000, 4_000):
        service.update(exposure_us=exposure, roi=Roi(900, 700, 200, 100))
        service.request_capture()
        wait_idle(service)
        npy = next(p for p in service.captures()[0].files if p.suffix == ".npy")
        means.append(np.load(npy).astype(float).mean() - 256)
    assert means[1] / means[0] == pytest.approx(2.0, rel=0.05)


def test_is_settled():
    frame = Frame(np.zeros((2, 2), np.uint16), "RGGB", 12, (0,) * 4, {}, datetime.now(UTC), 1)
    s = Settings(exposure_us=10_000, gain=2.0)
    assert is_settled(frame, s)  # no metadata: nothing to compare
    assert is_settled(replace(frame, metadata={"ExposureTime": 9_990, "AnalogueGain": 2.0}), s)
    assert not is_settled(replace(frame, metadata={"ExposureTime": 5_000, "AnalogueGain": 2.0}), s)


class FlakyBackend(SimulatedBackend):
    """Fails once on its third frame."""

    def __init__(self):
        super().__init__(seed=0, frame_rate_limit=False)
        self.calls = 0

    def next_frame(self, dng_path=None):
        self.calls += 1
        if self.calls == 3:
            raise OSError("cable unplugged")
        return super().next_frame(dng_path)


def test_service_recovers_from_camera_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _: None)
    svc = CameraService(FlakyBackend(), tmp_path)
    with svc:
        deadline = time.monotonic() + 10
        while svc.backend.calls < 6:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        frame = svc.latest_frame()
        assert frame is not None
    assert svc.error is None


def test_a_second_capture_is_refused_while_busy(service):
    service.update(n_frames=5)
    assert service.request_capture()
    assert not service.request_capture()
    wait_idle(service)
    assert len(service.captures()) == 1
    assert service.request_capture()
    wait_idle(service)
    assert len(service.captures()) == 2


def test_a_failed_capture_is_recorded(service, monkeypatch):
    frames_before_failure = 2

    def next_frame(dng_path=None):
        nonlocal frames_before_failure
        if service._capturing:
            if frames_before_failure == 0:
                raise OSError("No space left on device")
            frames_before_failure -= 1
        return original(dng_path)

    original = service.backend.next_frame
    real_sleep = time.sleep
    monkeypatch.setattr(service.backend, "next_frame", next_frame)
    monkeypatch.setattr(time, "sleep", lambda _: None)  # the camera's one second pause before it restarts
    service.update(n_frames=5)
    assert service.request_capture()
    deadline = time.monotonic() + 10
    # The failed capture is listed just before the camera loop records the error, so wait for the status that follows
    # the restart.
    while not service.message.startswith("Capture") or service.error is not None:
        assert time.monotonic() < deadline
        real_sleep(0.01)
    (result,) = service.captures()
    assert result.error == "OSError: No space left on device" and result.files == ()
    assert service.message == f"Capture {result.name} failed: OSError: No space left on device"
    assert not service.busy


def test_a_capture_uses_settings_changed_while_it_waited(service, monkeypatch):
    original = service.backend.next_frame
    changed = False

    def next_frame(dng_path=None):
        nonlocal changed
        frame = original(dng_path)
        if service._pending and not changed:
            # The user changes the frame count and the label while the frame before the capture is exposed.
            service.update(n_frames=3, label="changed")
            changed = True
        return frame

    monkeypatch.setattr(service.backend, "next_frame", next_frame)
    assert service.request_capture()
    wait_idle(service)
    (result,) = service.captures()
    assert changed and result.n_frames == 3 and result.name.endswith("_changed")


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clocked(tmp_path):
    clock = FakeClock()
    svc = CameraService(SimulatedBackend(seed=0, frame_rate_limit=False), tmp_path, control_ttl_s=30.0, clock=clock)
    svc.start()
    yield svc, clock
    svc.stop()


def test_control_expires_without_requests(clocked):
    svc, clock = clocked
    token, state = svc.acquire_control("pc")
    assert state == ControlState("pc", 30.0)
    clock.now += 29
    assert svc.control_state().held
    with pytest.raises(ControlLocked):
        svc.update(gain=2.0)
    clock.now += 2
    assert not svc.control_state().held
    assert svc.update(gain=2.0).gain == 2.0
    kinds = [e.data.held for e in svc.events_after(0, 0) if e.kind == "control"]
    assert kinds == [True, False]
    # The old token no longer holds control: renewing with it says so, and taking control again gives a new one.
    with pytest.raises(ControlExpired):
        svc.acquire_control("pc", token)
    new_token, _ = svc.acquire_control("pc")
    assert new_token != token


def test_control_does_not_expire_during_a_request(clocked):
    svc, clock = clocked
    token, _ = svc.acquire_control("pc")
    with svc.using_control(token):
        clock.now += 600  # a long exposure
        assert svc.control_state() == ControlState("pc", 30.0)
    clock.now += 29  # renewed when the request ended
    assert svc.control_state().held
    with svc.using_control("someone else"):
        clock.now += 2
    assert not svc.control_state().held


def test_renewing_and_releasing_control(clocked):
    svc, clock = clocked
    token, _ = svc.acquire_control("pc")
    clock.now += 20
    assert svc.acquire_control("pc", token)[0] == token
    clock.now += 20
    assert svc.control_state().held
    with pytest.raises(ControlLocked):
        svc.acquire_control("other")
    with pytest.raises(ControlLocked):
        svc.release_control("wrong")
    svc.release_control(token)
    assert not svc.control_state().held
    with pytest.raises(ValueError):
        svc.acquire_control(" ")


def test_snap_returns_a_settled_frame_of_the_current_settings(service):
    service.update(exposure_us=4_000, gain=1.5, roi=Roi(500, 300, 200, 100))
    result = service.snap()
    assert result.settled and result.frame.raw.shape == (100, 200)
    assert result.frame.exposure_us == 4_000 and result.frame.analogue_gain == 1.5


def test_snap_times_out(service):
    with pytest.raises(TimeoutError):
        service.snap(timeout=1e-6)


def test_capture_ids_and_events(service):
    first = service.request_capture()
    wait_idle(service)
    second = service.request_capture()
    wait_idle(service)
    assert (first, second) == (1, 2)
    assert [c.id for c in service.captures()] == [2, 1]
    assert [e.data.id for e in service.events_after(0, 0) if e.kind == "capture"] == [1, 2]


class ModeLimitedBackend(SimulatedBackend):
    """A camera whose full-resolution mode cannot expose as briefly as its binned one, like the IMX477."""

    def sensor_modes(self):
        binned, full = super().sensor_modes()
        return [replace(binned, exposure_limits=(56.0, 674e6)), replace(full, exposure_limits=(110.0, 694e6))]


def test_exposure_is_clamped_to_the_mode(tmp_path):
    svc = CameraService(ModeLimitedBackend(seed=0, frame_rate_limit=False), tmp_path)
    assert svc.update(exposure_us=60).exposure_us == 60
    assert svc.update(mode_index=1).exposure_us == 110
    assert svc.update(exposure_us=60).exposure_us == 110
    assert svc.mode_exposure_limits(1) == (110.0, 10_000_000.0)  # within the camera's own limits


@pytest.fixture
def slow(tmp_path):
    """A service whose camera takes as long as its exposure, which starts at 9 s."""
    svc = CameraService(SimulatedBackend(seed=0), tmp_path, Settings(exposure_us=9_000_000))
    svc.start()
    assert svc.wait_for_frame(0, timeout=10) is not None  # the simulated camera's first frame comes at once
    yield svc
    svc.stop()


def test_a_change_interrupts_a_long_exposure(slow):
    started = time.monotonic()
    slow.update(exposure_us=10_000)
    deadline = started + 3
    frame = slow.latest_frame()
    while frame.exposure_us != 10_000:
        assert time.monotonic() < deadline, "the change waited for the end of the 9 s exposure"
        frame = slow.wait_for_frame(frame.sequence, timeout=deadline - time.monotonic()) or frame
    assert slow.error is None


def test_stop_interrupts_a_long_exposure(slow):
    started = time.monotonic()
    slow.stop()
    assert time.monotonic() - started < 2
    assert not slow._thread


class HookedBackend(SimulatedBackend):
    """A simulated camera that runs a function on each start, as if the start took a while."""

    def __init__(self, **kwargs):
        super().__init__(seed=0, **kwargs)
        self.on_start = []

    def start(self, mode, exposure_us, gain):
        if self.on_start:
            self.on_start.pop(0)()  # a change arriving while the camera starts with the settings it was given
        super().start(mode, exposure_us, gain)


def test_a_change_during_a_restart_is_not_lost(tmp_path):
    backend = HookedBackend()
    svc = CameraService(backend, tmp_path, Settings(exposure_us=9_000_000))
    svc.start()
    try:
        assert svc.wait_for_frame(0, timeout=10) is not None
        # The first change (to 5 s) interrupts the 9 s frame. While the camera restarts with 5 s, a second change
        # (to 10 ms) arrives; it must not wait for the end of the 5 s frame.
        backend.on_start.append(lambda: svc.update(exposure_us=10_000))
        started = time.monotonic()
        svc.update(exposure_us=5_000_000)
        frame = svc.latest_frame()
        while frame.exposure_us != 10_000:
            assert time.monotonic() - started < 3, "the second change waited for the 5 s frame"
            frame = svc.wait_for_frame(frame.sequence, timeout=1) or frame
    finally:
        svc.stop()


class LeftoverInterruptBackend(SimulatedBackend):
    """A simulated camera that finds an interruption left over when the first frame of a capture is taken."""

    def __init__(self):
        super().__init__(seed=0, frame_rate_limit=False)
        self.service = None
        self.done = False

    def next_frame(self, dng_path=None):
        if self.service is not None and self.service._capturing and not self.done:
            self.done = True
            self.interrupt()
        return super().next_frame(dng_path)


def test_a_leftover_interruption_does_not_fail_a_capture(tmp_path):
    backend = LeftoverInterruptBackend()
    svc = CameraService(backend, tmp_path)
    backend.service = svc
    with svc:
        svc.update(n_frames=3)
        assert svc.request_capture()
        wait_idle(svc)
        (result,) = svc.captures()
    assert backend.done
    assert result.error is None and result.n_frames == 3
