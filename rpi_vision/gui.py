"""The touch screen GUI, laid out for the Raspberry Pi 7" Touch Display (800x480).

Left: a live preview of the raw green channel (640x480), on which a finger drags out the ROI. Right: large buttons for
exposure, gain, the number of frames, the ROI and the view, a menu, and the capture button. Works with PyQt6 or PyQt5.

Other front ends (the HTTP API) can change the settings too; the controls follow. While a client of the API controls
the camera, the controls that change settings or capture are disabled, and the live view keeps running.
"""

from __future__ import annotations

import math
import signal
from typing import Any

import numpy as np

try:
    from PyQt6 import QtCore, QtGui, QtWidgets
except ImportError:  # PyQt6 is preferred (python3-pyqt6 on Raspberry Pi OS Trixie); PyQt5 for older systems
    from PyQt5 import QtCore, QtGui, QtWidgets  # type: ignore[no-redef]

from . import preview
from .service import CameraService, ControlLocked
from .settings import Roi, format_exposure, step_exposure, step_gain

Qt = QtCore.Qt
SIDE_WIDTH = 160
REFRESH_MS = 50

STYLE = """
QWidget { background: #111; color: #eee; font-size: 15px; }
QPushButton { background: #2a2a2a; border: 1px solid #444; border-radius: 6px; min-height: 44px; font-size: 18px; }
QPushButton:pressed { background: #555; }
QPushButton:checked { background: #6a5400; border-color: #d4a800; }
QPushButton#capture { background: #1f6b2a; font-size: 22px; font-weight: bold; min-height: 72px; }
QPushButton#capture:disabled { background: #333; color: #888; }
QLabel#value { font-size: 12px; qproperty-alignment: AlignCenter; }
QLabel#status { font-size: 12px; color: #aaa; }
QPushButton { padding: 0 16px; }
QCheckBox, QRadioButton { font-size: 18px; min-height: 44px; spacing: 12px; }
QCheckBox::indicator, QRadioButton::indicator { width: 26px; height: 26px; border: 2px solid #aaa; background: #222; }
QRadioButton::indicator { border-radius: 15px; }
QCheckBox::indicator:checked, QRadioButton::indicator:checked { background: #d4a800; border-color: #ffd84a; }
QCheckBox::indicator:disabled { border-color: #555; background: #1a1a1a; }
QLabel#heading { font-size: 18px; }
QLineEdit { font-size: 18px; min-height: 40px; background: #222; border: 1px solid #555; }
"""


def _event_pos(event: Any) -> QtCore.QPointF:
    return event.position() if hasattr(event, "position") else QtCore.QPointF(event.pos())


class PreviewWidget(QtWidgets.QWidget):
    """Shows the preview image, the ROI, a histogram and the exposure statistics; drags out an ROI in ROI mode."""

    roi_selected = QtCore.pyqtSignal(object)  # Roi | None

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Expanding)
        self.image: QtGui.QImage | None = None
        self._rgb: np.ndarray | None = None  # keeps the image's buffer alive
        self.result: preview.Preview | None = None
        self.roi: Roi | None = None
        self.frame_size = (1, 1)
        self.zoomed = False
        self.select_mode = False
        self._drag: tuple[QtCore.QPointF, QtCore.QPointF] | None = None
        self.overlay_text = ""

    def show_preview(self, result: preview.Preview, roi: Roi | None, frame_size: tuple[int, int], zoomed: bool) -> None:
        rgb = result.rgb
        h, w, _ = rgb.shape
        self._rgb = rgb
        self.image = QtGui.QImage(rgb.data, w, h, 3 * w, QtGui.QImage.Format.Format_RGB888)
        self.result = result
        self.roi = roi
        self.frame_size = frame_size
        self.zoomed = zoomed
        self.update()

    def _image_rect(self) -> QtCore.QRectF:
        """Where the image is drawn: as large as fits, centered, with its aspect ratio."""
        if self.image is None:
            return QtCore.QRectF(self.rect())
        iw, ih = self.image.width(), self.image.height()
        scale = min(self.width() / iw, self.height() / ih)
        w, h = iw * scale, ih * scale
        return QtCore.QRectF((self.width() - w) / 2, (self.height() - h) / 2, w, h)

    def _to_raw(self, point: QtCore.QPointF) -> tuple[float, float]:
        assert self.result is not None and self.image is not None
        rect = self._image_rect()
        rx, ry, rw, rh = self.result.region
        fx = (point.x() - rect.x()) / rect.width()
        fy = (point.y() - rect.y()) / rect.height()
        return rx + fx * rw, ry + fy * rh

    def _to_widget(self, x: float, y: float) -> QtCore.QPointF:
        assert self.result is not None
        rect = self._image_rect()
        rx, ry, rw, rh = self.result.region
        return QtCore.QPointF(rect.x() + (x - rx) / rw * rect.width(), rect.y() + (y - ry) / rh * rect.height())

    def paintEvent(self, event: Any) -> None:
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor("black"))
        if self.image is None or self.result is None:
            painter.setPen(QtGui.QColor("#888"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Waiting for the camera...")
            return
        rect = self._image_rect()
        painter.drawImage(rect, self.image)

        if self.roi is not None and not self.zoomed:
            r = self.roi
            painter.setPen(QtGui.QPen(QtGui.QColor(*preview.ROI_COLOR), 2))
            painter.drawRect(QtCore.QRectF(self._to_widget(r.x, r.y), self._to_widget(r.x + r.width, r.y + r.height)))
        if self._drag is not None:
            painter.setPen(QtGui.QPen(QtGui.QColor("cyan"), 2, Qt.PenStyle.DashLine))
            painter.drawRect(QtCore.QRectF(*self._drag).normalized())

        self._draw_histogram(painter, self.result.stats)
        painter.setPen(QtGui.QColor("white"))
        painter.setFont(QtGui.QFont(painter.font().family(), 11))
        text_rect = QtCore.QRectF(6, 4, self.width() - 12, 40)
        painter.fillRect(QtCore.QRectF(0, 0, self.width(), 44), QtGui.QColor(0, 0, 0, 140))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, self.overlay_text)
        if self.select_mode:
            painter.setPen(QtGui.QColor("cyan"))
            painter.drawText(
                QtCore.QRectF(0, self.height() - 28, self.width(), 24),
                Qt.AlignmentFlag.AlignCenter,
                "Drag across the image to set the ROI",
            )

    def _draw_histogram(self, painter: QtGui.QPainter, stats: preview.ExposureStats) -> None:
        """Log-scaled counts of the green values, from 0 to the white level; the last bin is saturation."""
        w, h = 160, 56
        x0, y0 = self.width() - w - 6, self.height() - h - 6
        painter.fillRect(QtCore.QRectF(x0, y0, w, h), QtGui.QColor(0, 0, 0, 170))
        counts = stats.histogram.astype(float)
        if counts.sum() <= 0:
            return
        heights = np.log1p(counts) / math.log1p(counts.max())
        bar = w / len(counts)
        for i, value in enumerate(heights):
            color = QtGui.QColor("red") if i == len(counts) - 1 and counts[i] > 0 else QtGui.QColor("#8fd18f")
            bh = value * (h - 4)
            painter.fillRect(QtCore.QRectF(x0 + i * bar, y0 + h - 2 - bh, max(bar - 0.5, 1), bh), color)

    def mousePressEvent(self, event: Any) -> None:
        if self.select_mode and self.result is not None:
            p = _event_pos(event)
            self._drag = (p, p)
            self.update()

    def mouseMoveEvent(self, event: Any) -> None:
        if self._drag is not None:
            self._drag = (self._drag[0], _event_pos(event))
            self.update()

    def mouseReleaseEvent(self, event: Any) -> None:
        if self._drag is None or self.result is None:
            return
        start, end = self._drag[0], _event_pos(event)
        self._drag = None
        x0, y0 = self._to_raw(start)
        x1, y1 = self._to_raw(end)
        self.roi_selected.emit(Roi.from_corners(x0, y0, x1, y1, self.frame_size))
        self.update()


class Stepper(QtWidgets.QWidget):
    """[-] value [+], with auto-repeat while a button is held."""

    stepped = QtCore.pyqtSignal(int)

    def __init__(self, caption: str, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.caption = caption
        self.minus = QtWidgets.QPushButton("−")
        self.plus = QtWidgets.QPushButton("+")
        self.value = QtWidgets.QLabel()
        self.value.setObjectName("value")
        for button, sign in ((self.minus, -1), (self.plus, 1)):
            button.setFixedWidth(40)
            button.setAutoRepeat(True)
            button.setAutoRepeatDelay(400)
            button.setAutoRepeatInterval(150)
            button.clicked.connect(lambda _=False, s=sign: self.stepped.emit(s))
        layout.addWidget(self.minus)
        layout.addWidget(self.value, 1)
        layout.addWidget(self.plus)

    def set_text(self, text: str) -> None:
        self.value.setText(f"{self.caption}\n{text}")


class MenuDialog(QtWidgets.QDialog):
    """Less frequent settings: sensor mode, file formats, label, and quitting."""

    quit_requested = QtCore.pyqtSignal()

    def __init__(self, service: CameraService, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.service = service
        self.setWindowTitle("Settings")
        settings = service.settings
        layout = QtWidgets.QVBoxLayout(self)

        heading = QtWidgets.QLabel("Sensor mode")
        heading.setObjectName("heading")
        layout.addWidget(heading)
        self.mode_buttons: list[QtWidgets.QRadioButton] = []
        for i, mode in enumerate(service.modes):
            button = QtWidgets.QRadioButton(f"{mode.label}, up to {mode.max_fps:.0f} fps")
            button.setChecked(i == settings.mode_index)
            self.mode_buttons.append(button)
            layout.addWidget(button)

        formats = QtWidgets.QHBoxLayout()
        self.save_npy = QtWidgets.QCheckBox("Save .npy (ROI)")
        self.save_npy.setChecked(settings.save_npy)
        self.save_dng = QtWidgets.QCheckBox("Save DNG (full frame)")
        self.save_dng.setChecked(settings.save_dng)
        self.save_dng.setEnabled(service.backend.supports_dng)
        formats.addWidget(self.save_npy)
        formats.addWidget(self.save_dng)
        layout.addLayout(formats)

        label_row = QtWidgets.QHBoxLayout()
        label_caption = QtWidgets.QLabel("Label")
        label_caption.setObjectName("heading")
        label_row.addWidget(label_caption)
        self.label = QtWidgets.QLineEdit(settings.label)
        self.label.setPlaceholderText("added to file names")
        label_row.addWidget(self.label, 1)
        layout.addLayout(label_row)

        self._shown = self._values()

        info_label = QtWidgets.QLabel(f"Saving to {service.out_dir}")
        info_label.setObjectName("status")
        info_label.setWordWrap(True)
        layout.addWidget(info_label)
        layout.addStretch(1)

        buttons = QtWidgets.QHBoxLayout()
        quit_button = QtWidgets.QPushButton("Quit app")
        quit_button.clicked.connect(self._quit)
        done = QtWidgets.QPushButton("Done")
        done.clicked.connect(self.accept)
        buttons.addWidget(quit_button)
        buttons.addStretch(1)
        buttons.addWidget(done)
        layout.addLayout(buttons)

        control = service.control_state()
        if control.held:
            # Another front end controls the camera: show the settings, but only quitting is possible.
            for widget in (*self.mode_buttons, self.save_npy, self.save_dng, self.label):
                widget.setEnabled(False)
            locked = QtWidgets.QLabel(f"Controlled by {control.client}: settings cannot be changed here")
            locked.setObjectName("status")
            layout.insertWidget(layout.count() - 1, locked)

    def _quit(self) -> None:
        self.reject()
        self.quit_requested.emit()

    def _values(self) -> dict[str, object]:
        mode_index = next((i for i, b in enumerate(self.mode_buttons) if b.isChecked()), None)
        return {
            "mode_index": mode_index,
            "save_npy": self.save_npy.isChecked(),
            "save_dng": self.save_dng.isChecked(),
            "label": self.label.text().strip(),
        }

    def accept(self) -> None:
        # Only what the user changed here: another front end may have changed the rest while the menu was open.
        changes = {k: v for k, v in self._values().items() if v != self._shown[k] and v is not None}
        if changes:
            try:
                self.service.update(**changes)
            except ControlLocked:
                pass  # control was taken while the menu was open
        super().accept()


class MainWindow(QtWidgets.QWidget):
    def __init__(self, service: CameraService) -> None:
        super().__init__()
        self.service = service
        self.setWindowTitle("rpi-vision")
        self.setStyleSheet(STYLE)
        self._last_sequence = -1
        self._shown_settings = None
        self._controlled_by: str | None = None

        self.preview = PreviewWidget()
        self.preview.roi_selected.connect(self._roi_selected)

        side = QtWidgets.QWidget()
        side.setFixedWidth(SIDE_WIDTH)
        grid = QtWidgets.QVBoxLayout(side)
        grid.setContentsMargins(4, 4, 4, 4)
        grid.setSpacing(5)

        self.exposure = Stepper("Exposure")
        self.exposure.stepped.connect(self._step_exposure)
        self.gain = Stepper("Gain")
        self.gain.stepped.connect(self._step_gain)
        self.frames = Stepper("Frames")
        self.frames.stepped.connect(self._step_frames)
        for w in (self.exposure, self.gain, self.frames):
            grid.addWidget(w)

        row1 = QtWidgets.QHBoxLayout()
        self.roi_button = QtWidgets.QPushButton("ROI")
        self.roi_button.setCheckable(True)
        self.roi_button.toggled.connect(self._toggle_select)
        self.full_button = QtWidgets.QPushButton("Full")
        self.full_button.clicked.connect(self._clear_roi)
        row1.addWidget(self.roi_button)
        row1.addWidget(self.full_button)
        grid.addLayout(row1)

        row2 = QtWidgets.QHBoxLayout()
        self.zoom_button = QtWidgets.QPushButton("Zoom")
        self.zoom_button.setCheckable(True)
        self.stretch_button = QtWidgets.QPushButton("Auto")
        self.stretch_button.setCheckable(True)
        self.stretch_button.setToolTip("Scale the display to the brightest pixel instead of the white level")
        row2.addWidget(self.zoom_button)
        row2.addWidget(self.stretch_button)
        grid.addLayout(row2)

        self.menu_button = QtWidgets.QPushButton("Menu")
        self.menu_button.clicked.connect(self._open_menu)
        grid.addWidget(self.menu_button)

        grid.addStretch(1)
        self.status = QtWidgets.QLabel()
        self.status.setObjectName("status")
        self.status.setWordWrap(True)
        grid.addWidget(self.status)
        self.capture_button = QtWidgets.QPushButton("Capture")
        self.capture_button.setObjectName("capture")
        self.capture_button.clicked.connect(self._capture)
        grid.addWidget(self.capture_button)

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.preview, 1)
        layout.addWidget(side)

        self.timer = QtCore.QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(REFRESH_MS)
        self._update_controls()

    # Controls

    def _update(self, **changes: object) -> None:
        """Change settings, unless another front end has just taken control (the controls are disabled at the next
        refresh)."""
        try:
            self.service.update(**changes)
        except ControlLocked:
            pass
        self._update_controls()

    def _capture(self) -> None:
        try:
            self.service.request_capture()  # ignored while busy
        except ControlLocked:
            pass

    def _step_exposure(self, sign: int) -> None:
        s = self.service.settings
        limits = self.service.mode_exposure_limits(s.mode_index)
        self._update(exposure_us=step_exposure(s.exposure_us, sign, limits))

    def _step_gain(self, sign: int) -> None:
        s = self.service.settings
        self._update(gain=step_gain(s.gain, sign, self.service.gain_limits))

    def _step_frames(self, sign: int) -> None:
        n = self.service.settings.n_frames
        steps = [1, 2, 3, 5, 10, 20, 50, 100]
        if sign > 0:
            n = next((v for v in steps if v > n), n + 10)
        else:
            n = next((v for v in reversed(steps) if v < n), 1)
        self._update(n_frames=n)

    def _toggle_select(self, on: bool) -> None:
        self.preview.select_mode = on
        if on:
            self.zoom_button.setChecked(False)
        self.preview.update()

    def _roi_selected(self, roi: Roi | None) -> None:
        if roi is not None:
            # Right after a change of sensor mode, the preview can still show a frame of the old mode, in whose pixels
            # the ROI was drawn. Both modes see the whole sensor, so scale it.
            (shown_w, shown_h), (w, h) = self.preview.frame_size, self.service.mode.size
            if (shown_w, shown_h) != (w, h):
                fx, fy = w / shown_w, h / shown_h
                roi = Roi(round(roi.x * fx), round(roi.y * fy), round(roi.width * fx), round(roi.height * fy))
            try:
                self.service.update(roi=roi)
            except (ControlLocked, ValueError):
                pass  # control was taken, or the scaled ROI became too small
        self.roi_button.setChecked(False)
        self._update_controls()

    def _clear_roi(self) -> None:
        self._update(roi=None)

    def _open_menu(self) -> None:
        dialog = MenuDialog(self.service, self)
        dialog.setStyleSheet(STYLE)
        dialog.quit_requested.connect(self.close)
        dialog.resize(self.size())
        if self.isFullScreen():
            dialog.showFullScreen()
        dialog.exec()
        self._update_controls()

    def _update_controls(self) -> None:
        s = self.service.settings
        self._shown_settings = s
        self.exposure.set_text(format_exposure(s.exposure_us))
        self.gain.set_text(f"{s.gain:.2f}x")
        self.frames.set_text(str(s.n_frames))
        self.zoom_button.setEnabled(s.roi is not None)
        if s.roi is None:
            self.zoom_button.setChecked(False)

    # Refresh

    def _show_control(self, client: str | None) -> None:
        """Disable the controls that change settings or capture while `client` controls the camera."""
        self._controlled_by = client
        locked = client is not None
        if locked:
            self.roi_button.setChecked(False)
        for widget in (self.exposure, self.gain, self.frames, self.roi_button, self.full_button):
            widget.setEnabled(not locked)

    def refresh(self) -> None:
        control = self.service.control_state()
        if control.client != self._controlled_by:
            self._show_control(control.client)
        if self.service.settings != self._shown_settings:
            self._update_controls()  # changed by another front end
        frame = self.service.latest_frame()
        busy = self.service.busy
        self.capture_button.setEnabled(not busy and not control.held)
        self.capture_button.setText("Busy..." if busy else "Capture")
        error = self.service.error
        if error:
            status = error
        elif control.held:
            status = f"Controlled by {control.client}"
        else:
            status = self.service.message
        self.status.setText(status)
        self.status.setStyleSheet("color: #f66;" if error else "")
        if frame is None or frame.sequence == self._last_sequence:
            return
        h, w = frame.raw.shape
        if (w, h) != self.service.mode.size:
            return  # a frame of the previous sensor mode, which the current ROI does not fit
        self._last_sequence = frame.sequence
        s = self.service.settings
        zoom = self.zoom_button.isChecked() and s.roi is not None
        view = preview.View(
            max_width=max(self.preview.width(), 64),
            max_height=max(self.preview.height(), 64),
            zoom_to_roi=zoom,
            stretch=self.stretch_button.isChecked(),
        )
        result = preview.render(frame, s.roi, view)
        self.preview.overlay_text = overlay_text(result.stats, s.roi is not None)
        self.preview.show_preview(result, s.roi, (w, h), zoom)

    def keyPressEvent(self, event: Any) -> None:
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Q):
            self.close()
        elif event.key() == Qt.Key.Key_Space:
            self._capture()
        else:
            super().keyPressEvent(event)


def overlay_text(stats: preview.ExposureStats, has_roi: bool) -> str:
    """Two lines over the preview: the actual exposure and gain, then the brightness of the green pixels."""
    exposure = format_exposure(stats.exposure_us) if stats.exposure_us is not None else "?"
    gain = f"{stats.gain:.2f}x" if stats.gain is not None else "?"
    where = "ROI" if has_roi else "frame"
    headroom = "∞" if math.isinf(stats.headroom_stops) else f"{stats.headroom_stops:.1f}"
    line2 = (
        f"{where}: max {stats.max_dn} DN, mean {stats.mean_dn:.0f}, black {stats.black_dn:.0f}, "
        f"{headroom} stops headroom"
    )
    if stats.saturated_fraction > 0:
        line2 += f", {100 * stats.saturated_fraction:.2f}% SATURATED"
    return f"Actual exposure {exposure}, gain {gain}\n{line2}"


def run(service: CameraService, *, fullscreen: bool = True, argv: list[str] | None = None) -> int:
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(argv or ["rpi-vision"])
    window = MainWindow(service)
    if fullscreen:
        window.showFullScreen()
    else:
        window.resize(800, 480)
        window.show()
    # Quit through Qt on SIGTERM (logout, shutdown) and SIGINT (Ctrl+C), so that the caller releases the camera and
    # a capture being saved is finished. Python runs signal handlers only between bytecodes, so a timer wakes the
    # interpreter while Qt waits for events.
    previous = {sig: signal.signal(sig, lambda *_: app.quit()) for sig in (signal.SIGTERM, signal.SIGINT)}
    wake = QtCore.QTimer()
    wake.timeout.connect(lambda: None)
    wake.start(200)
    try:
        exec_ = getattr(app, "exec", None) or app.exec_
        return int(exec_())
    finally:
        wake.stop()
        for sig, handler in previous.items():
            signal.signal(sig, handler)
