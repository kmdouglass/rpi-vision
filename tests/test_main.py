import pytest

from rpi_vision.__main__ import NO_DISPLAY, has_display, main


def test_has_display():
    assert has_display({"WAYLAND_DISPLAY": "wayland-0"}, "linux")
    assert has_display({"DISPLAY": ":0"}, "linux")
    assert has_display({"QT_QPA_PLATFORM": "offscreen"}, "linux")
    assert not has_display({}, "linux")
    assert not has_display({"WAYLAND_DISPLAY": ""}, "linux")
    assert has_display({}, "darwin")


def test_the_gui_without_a_display_explains_itself(monkeypatch, tmp_path):
    for name in ("WAYLAND_DISPLAY", "DISPLAY", "QT_QPA_PLATFORM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("sys.platform", "linux")
    with pytest.raises(SystemExit) as exc:
        main(["--simulate", "--out", str(tmp_path), "gui"])
    assert exc.value.code == NO_DISPLAY
    assert "rpi-vision serve" in NO_DISPLAY
