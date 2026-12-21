import pytest

from rpi_vision.settings import Roi, format_exposure, next_stop, step_exposure, step_gain


def test_roi_from_corners_is_even_and_clamped():
    roi = Roi.from_corners(301.7, 99.2, -20, 2000, (2028, 1520))
    assert roi == Roi(0, 98, 302, 1422)
    for value in roi.as_list():
        assert value % 2 == 0


def test_roi_too_small_is_none():
    assert Roi.from_corners(10, 10, 20, 400, (2028, 1520)) is None
    assert Roi(5000, 0, 100, 100).aligned((2028, 1520)) is None


def test_next_stop_walks_the_photographic_scale():
    values = [10.0]
    for _ in range(10):
        values.append(next_stop(values[-1], 1))
    assert values == pytest.approx([10, 12.5, 16, 20, 25, 32, 40, 50, 64, 80, 100])
    assert next_stop(100.0, -1) == pytest.approx(80)
    assert next_stop(1.0, -1) == pytest.approx(0.8)
    # Off the scale: to the neighbor on it.
    assert next_stop(11.0, 1) == pytest.approx(12.5)
    assert next_stop(11.0, -1) == pytest.approx(10)
    # Three steps double, to within 2%.
    assert next_stop(next_stop(next_stop(4.0, 1), 1), 1) == pytest.approx(8.0)


def test_steps_are_clamped():
    assert step_exposure(31.0, -1, (31.0, 1e7)) == 31.0
    assert step_exposure(10_000.0, 1, (31.0, 1e7)) == 12_500.0
    assert step_gain(22.26, 1, (1.0, 22.26)) == 22.26
    assert step_gain(1.0, 1, (1.0, 22.26)) == 1.25
    with pytest.raises(ValueError):
        next_stop(0.0, 1)


def test_format_exposure():
    assert format_exposure(125) == "125 µs"
    assert format_exposure(12_500) == "12.5 ms"
    assert format_exposure(250_000) == "250 ms"
    assert format_exposure(1_500_000) == "1.50 s"
