import logging
import math
import os
import sys
import threading
import time
import types
from concurrent.futures import CancelledError

import pytest

from rpi_vision.backend import FrameInterrupted
from rpi_vision.picamera import PicameraBackend, parse_raw_format, quiet_logs


def test_parse_raw_format():
    assert parse_raw_format("SBGGR16", 12) == ("BGGR", 4)  # Raspberry Pi 5: left-aligned 16-bit
    assert parse_raw_format("SRGGB12", 12) == ("RGGB", 0)  # Raspberry Pi 4: right-aligned
    for bad in ("SBGGR12_CSI2P", "BGGR_PISP_COMP1", "YUV420"):
        with pytest.raises(ValueError):
            parse_raw_format(bad, 12)
    with pytest.raises(ValueError):
        parse_raw_format("SBGGR10", 12)


class FakePicamera2:
    """Like Picamera2 on the Pi: the controls' limits describe the default configuration until the sensor modes have
    been read, which configures the camera in each mode."""

    def __init__(self, index):
        self.camera_properties = {"Model": "imx477"}
        self.modes_read = False

    @property
    def sensor_modes(self):
        self.modes_read = True
        return [
            {
                "size": (1332, 990),
                "bit_depth": 10,
                "crop_limits": (696, 528, 2664, 1980),
                "fps": 120.5,
                "unpacked": "SBGGR10",
                "exposure_limits": (31, 667234896, 20000),
            },
            {
                "size": (2028, 1520),
                "bit_depth": 12,
                "crop_limits": (0, 0, 4056, 3040),
                "fps": 45.19,
                "unpacked": "SBGGR12",
                "exposure_limits": (56, 674181621, 20000),
            },
            {
                "size": (4056, 3040),
                "bit_depth": 12,
                "crop_limits": (0, 0, 4056, 3040),
                "fps": 11.72,
                "unpacked": "SBGGR12",
                "exposure_limits": (110, 694422939, 20000),
            },
        ]

    @property
    def camera_controls(self):
        if not self.modes_read:
            return {
                "ExposureTime": (1, 66666, 20000),
                "AnalogueGain": (1.0, 16.0, 1.0),
                "FrameDurationLimits": (33333, 66666, 33333),
            }
        return {
            "ExposureTime": (74, 694422939, 20000),
            "AnalogueGain": (1.0, 22.2608699798584, 1.0),
            "FrameDurationLimits": (57502, 694434742, (33333, 33333)),
        }


def test_limits_are_those_of_the_sensor_modes(monkeypatch):
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=FakePicamera2))
    backend = PicameraBackend(0)
    assert [m.size for m in backend.sensor_modes()] == [(2028, 1520), (4056, 3040)]
    assert backend.exposure_limits() == (56.0, 694422939.0)
    assert backend.gain_limits() == (1.0, 22.2608699798584)


def test_quiet_logs_keeps_a_level_already_chosen(monkeypatch):
    monkeypatch.setenv("LIBCAMERA_LOG_LEVELS", "*:DEBUG")
    quiet_logs()
    assert os.environ["LIBCAMERA_LOG_LEVELS"] == "*:DEBUG"
    assert logging.getLogger("picamera2").level == logging.WARNING
    monkeypatch.delenv("LIBCAMERA_LOG_LEVELS")
    quiet_logs()
    assert os.environ["LIBCAMERA_LOG_LEVELS"] == "*:WARN"


def test_frame_duration_follows_the_mode(monkeypatch):
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=FakePicamera2))
    backend = PicameraBackend(0)
    binned, full = backend.sensor_modes()
    assert binned.exposure_limits == (56.0, 674181621.0) and full.exposure_limits == (110.0, 694422939.0)
    # The controls' frame duration limits are those of the last mode probed (17.4 fps); each mode gets its own.
    backend._mode = binned
    assert backend._manual_controls(10_000, 1.0)["FrameDurationLimits"] == (math.ceil(1e6 / 45.19), 694434742)
    backend._mode = full
    assert backend._manual_controls(10_000, 1.0)["FrameDurationLimits"] == (math.ceil(1e6 / 11.72), 694434742)


class FakeJob:
    def __init__(self, request=None):
        self.request = request
        self.cancelled = False

    def get_result(self, timeout=None):
        if self.cancelled:
            raise CancelledError()
        if self.request is None:
            raise TimeoutError()
        return self.request


class WaitingPicamera2(FakePicamera2):
    """A camera whose frame never arrives, as during a long exposure, or has just arrived."""

    def __init__(self, index):
        super().__init__(index)
        self.job = FakeJob()

    def capture_request(self, wait=None):
        assert wait is False
        return self.job

    def wait(self, job, timeout=None):
        time.sleep(timeout)
        return job.get_result(timeout)

    def cancel_all_and_flush(self):
        if self.job.request is None:
            self.job.cancelled = True


def test_waiting_for_a_frame_can_be_interrupted(monkeypatch):
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=WaitingPicamera2))
    backend = PicameraBackend(0)
    threading.Timer(0.2, backend.interrupt).start()
    started = time.monotonic()
    with pytest.raises(FrameInterrupted):
        backend.next_frame()
    assert time.monotonic() - started < 1.0
    assert backend._picam2.job.cancelled


def test_a_request_that_arrives_as_it_is_abandoned_is_released(monkeypatch):
    monkeypatch.setitem(sys.modules, "picamera2", types.SimpleNamespace(Picamera2=WaitingPicamera2))
    backend = PicameraBackend(0)
    released = []
    backend._picam2.job = FakeJob(types.SimpleNamespace(release=lambda: released.append(True)))
    backend.interrupt()
    with pytest.raises(FrameInterrupted):
        backend.next_frame()
    assert released == [True]
