import os
import sys
from pathlib import Path

import pytest

# Qt needs no display for the GUI tests.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from rpi_vision.service import CameraService
from rpi_vision.simulated import SimulatedBackend


@pytest.fixture
def service(tmp_path):
    svc = CameraService(SimulatedBackend(seed=0, frame_rate_limit=False), tmp_path / "captures")
    svc.start()
    assert svc.wait_for_frame(0, timeout=10) is not None
    yield svc
    svc.stop()


def wait_idle(service, timeout=20.0):
    import time

    deadline = time.monotonic() + timeout
    while service.busy:
        assert time.monotonic() < deadline, "capture did not finish"
        time.sleep(0.01)
