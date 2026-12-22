import time

import pytest
from conftest import wait_idle

try:
    import PyQt6  # noqa: F401
except ImportError:
    pytest.importorskip("PyQt5")

from rpi_vision import gui
from rpi_vision.settings import Roi


@pytest.fixture
def window(service):
    app = gui.QtWidgets.QApplication.instance() or gui.QtWidgets.QApplication(["test"])
    win = gui.MainWindow(service)
    win.resize(800, 480)
    win.show()
    yield app, win
    win.timer.stop()
    win.close()


def pump(app, seconds=0.3):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.01)


def test_preview_and_steppers(window, service):
    app, win = window
    pump(app)
    assert win.preview.result is not None
    assert "Actual exposure" in win.preview.overlay_text
    win.exposure.plus.click()
    assert service.settings.exposure_us == 12_500
    win.gain.plus.click()
    assert service.settings.gain == 1.25
    win.frames.plus.click()
    assert service.settings.n_frames == 2
    assert "12.5 ms" in win.exposure.value.text()


def test_roi_drag_maps_to_raw_pixels(window, service):
    app, win = window
    pump(app)
    win.roi_button.setChecked(True)
    p = win.preview
    rect = p._image_rect()
    # Drag from 25% to 75% of the image in both directions.
    start = gui.QtCore.QPointF(rect.x() + 0.25 * rect.width(), rect.y() + 0.25 * rect.height())
    end = gui.QtCore.QPointF(rect.x() + 0.75 * rect.width(), rect.y() + 0.75 * rect.height())
    p._drag = (start, start)
    x0, y0 = p._to_raw(start)
    x1, y1 = p._to_raw(end)
    p.roi_selected.emit(Roi.from_corners(x0, y0, x1, y1, p.frame_size))
    roi = service.settings.roi
    assert roi is not None
    w, h = service.mode.size
    assert abs(roi.x - w / 4) <= 2 and abs(roi.width - w / 2) <= 4
    assert abs(roi.y - h / 4) <= 2 and abs(roi.height - h / 2) <= 4
    assert not win.roi_button.isChecked()
    assert win.zoom_button.isEnabled()
    win.zoom_button.click()  # a click, unlike setChecked, does nothing on a disabled button
    assert win.zoom_button.isChecked()
    win._last_sequence = -1
    pump(app)
    assert p.result.region == tuple(roi.as_list())
    win.full_button.click()
    assert service.settings.roi is None
    assert not win.zoom_button.isEnabled() and not win.zoom_button.isChecked()


def test_capture_button(window, service):
    app, win = window
    pump(app)
    win.capture_button.click()
    wait_idle(service)
    pump(app, 0.2)
    assert service.captures()
    assert win.status.text().startswith("Saved")


def test_overlay_marks_saturation(window, service):
    app, win = window
    service.update(exposure_us=200_000)
    pump(app, 0.5)
    deadline = time.monotonic() + 5
    while "SATURATED" not in win.preview.overlay_text:
        assert time.monotonic() < deadline
        pump(app, 0.1)


def test_menu_applies_mode_formats_and_label(window, service):
    _, win = window
    dialog = gui.MenuDialog(service, win)
    dialog.mode_buttons[1].setChecked(True)
    dialog.save_npy.setChecked(False)
    dialog.label.setText("  dark frame ")
    dialog.accept()
    s = service.settings
    # The simulated camera has no DNG, so the .npy stays on: a capture must save its pixels in some format.
    assert (s.mode_index, s.save_npy, s.label) == (1, True, "dark frame")
    assert not dialog.save_dng.isEnabled()


def test_roi_drawn_on_a_frame_of_the_previous_mode_is_scaled(window, service):
    app, win = window
    pump(app)
    assert win.preview.frame_size == service.modes[0].size
    service.update(mode_index=1)  # twice the resolution; the preview still shows a frame of mode 0
    win._roi_selected(Roi(100, 200, 300, 400))
    assert service.settings.roi == Roi(200, 400, 600, 800)


def test_controls_follow_changes_from_other_front_ends(window, service):
    app, win = window
    pump(app)
    service.update(exposure_us=50_000, gain=4.0, n_frames=5)  # as from the HTTP API
    pump(app)
    assert "50.0 ms" in win.exposure.value.text()
    assert "4.00x" in win.gain.value.text()
    assert "5" in win.frames.value.text()


def test_controls_are_locked_while_a_client_has_control(window, service):
    app, win = window
    token, _ = service.acquire_control("microscope-pc")
    pump(app)
    assert win.status.text() == "Controlled by microscope-pc"
    for widget in (win.exposure, win.gain, win.frames, win.roi_button, win.full_button, win.capture_button):
        assert not widget.isEnabled()
    assert win.zoom_button.isEnabled() is (service.settings.roi is not None)
    # A capture or a change that slips through (control taken between two refreshes) is ignored, not a crash.
    win._capture()
    win._step_exposure(1)
    win._roi_selected(gui.Roi(0, 0, 100, 100))
    assert service.captures() == [] and service.settings.exposure_us == 10_000
    menu = gui.MenuDialog(service, win)
    assert not menu.label.isEnabled()
    menu.accept()

    service.release_control(token)
    pump(app)
    assert win.exposure.isEnabled() and win.capture_button.isEnabled()
    win._step_exposure(1)
    assert service.settings.exposure_us == 12_500


def test_the_menu_keeps_changes_made_elsewhere_while_it_was_open(window, service):
    _, win = window
    menu = gui.MenuDialog(service, win)
    service.update(label="from-api", mode_index=1, save_npy=True)  # as from the HTTP API
    menu.accept()  # Done, without touching anything
    assert service.settings.label == "from-api" and service.settings.mode_index == 1
    menu = gui.MenuDialog(service, win)
    menu.label.setText("bfp")
    menu.accept()
    assert service.settings.label == "bfp" and service.settings.mode_index == 1
