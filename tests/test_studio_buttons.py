"""Synthetic Studio footer fixtures, independent of macOS or a real printer."""

import pytest
from PIL import Image, ImageCms, ImageDraw

from bambu_mcp import studio_ui as ui


WINDOW = ui.Window(1, ui.SEND_TITLE, 0, 0, 700, 690)


def footer(scale=1, green=ui.GREEN, background="white"):
    picture = Image.new("RGB", (700 * scale, 690 * scale), background)
    draw = ImageDraw.Draw(picture)
    words = []

    def box(x, y, w, h):
        return x * scale, y * scale, (x + w) * scale - 1, (y + h) * scale - 1

    # Two columns, neighboring rows, a similarly named setting and unrecognized green help text.
    for x, y, label, active in [(16, 482, "Timelapse", "Off"), (356, 482, "Auto Bed Leveling", "On"),
                                (16, 515, "Flow Dynamics Calibra...", "On"),
                                (356, 515, "Nozzle Offset Calibrati...", "Off")]:
        words.append(ui.Word(label, *box(x, y - 6, 146, 12)))
        for i, value in enumerate(("Auto", "On", "Off")):
            if label == "Timelapse" and i == 0:
                continue
            cx = x + 214 + 44 * i
            words.append(ui.Word(value, *box(cx - 10, y - 6, 20, 12)))
            if value == active:
                draw.rectangle(box(cx - 22, y - 11, 44, 22), outline=green, width=scale)
                draw.rectangle(box(cx - 7, y - 3, 14, 6), green)
    draw.rectangle(box(35, 584, 115, 9), green)
    draw.rectangle(box(590, 630, 80, 32), green)
    draw.rectangle(box(615, 642, 30, 8), "white")
    words.append(ui.Word("Send", *box(615, 642, 30, 8)))
    return picture, words


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize("theme", [{}, {"green": (33, 164, 82), "background": "#2D2D31"}], ids=["light", "dark"])
def test_green_outlines_links_and_clipped_headings(scale, theme):
    picture, words = footer(scale, **theme)
    assert ui.green_button(picture, WINDOW, words) == (630, 646)
    for key, active in [("timelapse", "off"), ("bed_leveling", "on"), ("flow_calibration", "on")]:
        assert ui._option_change(picture, WINDOW, words, key, active) is None
        alternate = "on" if active == "off" else "off"
        assert ui._option_change(picture, WINDOW, words, key, alternate).text.lower() == alternate


def test_display_profile_applies_to_both_button_and_selected_option(monkeypatch):
    picture, words = footer(2, green=(78, 171, 80))
    assert ui.green_button(picture, WINDOW, words) is None
    with pytest.raises(ui.Refused):
        ui._option_change(picture, WINDOW, words, "flow_calibration", "on")

    # Model a display whose red channel is substantially different from sRGB.
    def transform(image, source, target, outputMode):
        assert outputMode == "RGB" and "sRGB" in ImageCms.getProfileName(target)
        lut = list(range(256)) * 3
        lut[78] = 0
        return image.point(lut)

    picture.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    monkeypatch.setattr(ImageCms, "profileToProfile", transform)
    assert ui.green_button(picture, WINDOW, words) == (630, 646)
    assert ui._option_change(picture, WINDOW, words, "flow_calibration", "on") is None


@pytest.mark.parametrize("other", [(490, 630, 569, 661), (40, 630, 119, 661), (590, 570, 669, 601)])
def test_second_solid_button_is_ambiguous(other):
    picture, words = footer()
    ImageDraw.Draw(picture).rectangle(other, ui.GREEN)
    assert ui.green_button(picture, WINDOW, words) is None


def test_disabled_send_and_unrelated_calibration_are_rejected():
    picture, words = footer()
    ImageDraw.Draw(picture).rectangle((590, 630, 669, 661), "grey")
    assert ui.green_button(picture, WINDOW, words) is None
    words = [w for w in words if not w.text.startswith("Flow Dynamics")]
    words.append(ui.Word("Flow Dynamics Calculation...", 16, 509, 162, 521))
    with pytest.raises(ui.Refused):
        ui._option_change(picture, WINDOW, words, "flow_calibration", "on")
