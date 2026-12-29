"""Only generated test frames and synchronous stub callbacks, no device access."""
import io
from unittest.mock import Mock

import numpy as np
import pytest
from PIL import Image

from bambu_mcp import bed_review


def _jpeg(pixels):
    data = io.BytesIO()
    Image.fromarray(pixels.astype(np.uint8)).save(data, "JPEG", quality=90)
    return data.getvalue()


def _plate(level=105):
    y, x = np.indices((360, 640))
    return level + (((y // 5 + x // 5) % 2) * 40)


@pytest.fixture
def settle(monkeypatch):
    sleep = Mock()
    monkeypatch.setattr(bed_review.time, "sleep", sleep)
    return sleep


@pytest.mark.parametrize("state", ["off", None])
def test_dark_plate_bright_walls_get_one_lamp_and_fresh_full_frame(settle, state):
    dark = _plate(170)
    dark[180:325, 125:515] = 0
    lit = _jpeg(_plate())
    camera = Mock(side_effect=[_jpeg(dark), lit])
    lamp = Mock(return_value=True)
    frame, report = bed_review.capture(camera, lamp, state)
    assert frame == lit
    assert camera.call_count == 2
    lamp.assert_called_once_with()
    settle.assert_called_once_with(1)
    assert report["visibility"] == "reviewable" and report["lamp"] == "turned_on"
    assert "Inspect" in report["notes"][-1]
    assert "empty" not in report and "clear" not in report


@pytest.mark.parametrize("state", ["on", "off", None])
def test_reviewable_frame_does_not_need_the_lamp_even_with_an_object(settle, state):
    pixels = _plate()
    pixels[225:285, 255:345] = 192
    data = _jpeg(pixels)
    camera, lamp = Mock(return_value=data), Mock()
    frame, report = bed_review.capture(camera, lamp, state)
    assert frame == data
    assert report["visibility"] == "reviewable" and report["lamp"] == "unchanged"
    assert "empty" not in report and "clear" not in report
    camera.assert_called_once_with()
    lamp.assert_not_called()
    settle.assert_not_called()


@pytest.mark.parametrize("state", ["on", "off"])
def test_still_dark_falls_back_and_never_loops(settle, state):
    dark = _jpeg(np.zeros((180, 320)))
    camera, lamp = Mock(return_value=dark), Mock(return_value=True)
    frame, report = bed_review.capture(camera, lamp, state)
    assert frame == dark and report["visibility"] == "unclear"
    assert "dark" in report["notes"][-1]
    assert camera.call_count == (2 if state == "off" else 1)
    assert lamp.call_count == settle.call_count == (1 if state == "off" else 0)


@pytest.mark.parametrize("result", [RuntimeError("private"), False, None])
def test_failed_lamp_confirmation_still_rechecks_frame(settle, result):
    camera = Mock(side_effect=[_jpeg(np.zeros((180, 320))), _jpeg(_plate())])
    lamp = Mock(side_effect=[result])
    _, report = bed_review.capture(camera, lamp, "off")
    assert report["visibility"] == "reviewable" and report["lamp"] == "unconfirmed"
    assert "not confirmed" in report["notes"][0] and "private" not in str(report)
    assert camera.call_count == 2 and lamp.call_count == 1


@pytest.mark.parametrize("failure", [b"", b"bad frame", None, RuntimeError("private"), _jpeg(_plate())[:800]])
def test_missing_camera_does_not_trigger_a_lamp_change(settle, failure):
    camera, lamp = Mock(side_effect=[failure]), Mock()
    frame, report = bed_review.capture(camera, lamp, "off")
    assert frame is None and report["visibility"] == "unclear"
    assert "private" not in str(report)
    lamp.assert_not_called()
    settle.assert_not_called()


def test_does_not_reuse_an_old_frame_on_retry_failure(settle):
    camera = Mock(side_effect=[_jpeg(np.zeros((180, 320))), OSError("private")])
    frame, report = bed_review.capture(camera, lambda: True, "off")
    assert frame is None and report["visibility"] == "unclear" and report["lamp"] == "turned_on"
    assert "private" not in str(report)


@pytest.mark.parametrize("pixels", [np.full((360, 640), 120), np.full((360, 640), 255), _plate()[:90, :160],
                                    np.tile(np.linspace(45, 190, 640), (360, 1))])
def test_flat_glare_low_resolution_or_blurred_frames_are_unclear(settle, pixels):
    lamp = Mock()
    frame, report = bed_review.capture(lambda: _jpeg(pixels), lamp, "off")
    assert frame is not None and report["visibility"] == "unclear"
    lamp.assert_not_called()
    settle.assert_not_called()
