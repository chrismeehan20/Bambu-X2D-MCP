"""Synthetic captures, OCR and accessibility labels. No native desktop calls."""
from dataclasses import replace

import pytest
from PIL import Image, ImageCms, ImageDraw

from bambu_mcp import preset_dialog
from bambu_mcp.control import ControlError
from bambu_mcp.studio_ui import DARK_GREEN, GREEN, Window, Word


TITLE = "Configuration update"
QUESTION = "A new configuration package available, Do you want to install it?"
HEADING = "The updates for this preset package are as follows:"
VERSION = "9.8.7.6"
NOTES = "1. Adjusted test profile.\n2. Added test profiles."
DIALOG = Window(12, TITLE, 140, 210, 710, 590)
# Studio follows the macOS appearance. Its StateColor map swaps the paper and ink, and OK's label stays paper colored.
THEMES = {"light": {"paper": "white", "edge": "#283133", "ink": "black", "green": GREEN},
          "dark": {"paper": "#2D2D31", "edge": "#EFEFF0", "ink": "#FFFFFE", "green": DARK_GREEN}}


@pytest.fixture(params=THEMES)
def theme(request):
    return request.param


def capture(scale=1, green=None, theme="light"):
    paper, edge, ink = (THEMES[theme][k] for k in ("paper", "edge", "ink"))
    green = green or THEMES[theme]["green"]
    im = Image.new("RGB", (710 * scale, 590 * scale), paper)
    draw = ImageDraw.Draw(im)

    def rect(x, y, w, h, fill):
        draw.rectangle((x * scale, y * scale, (x + w) * scale - 1, (y + h) * scale - 1), fill)

    def word(text, x, y, w, h=12):
        return Word(text, x * scale, y * scale, (x + w) * scale, (y + h) * scale)

    # The logo is also green. It must never be mistaken for a control.
    rect(42, 63, 66, 70, green)
    rect(559, 532, 56, 22, green)
    rect(627, 531, 58, 24, edge)
    rect(628, 532, 56, 22, paper)
    # Synthetic label strokes on the two controls.
    for x in (580, 584, 589, 593):
        rect(x, 539, 2, 8, paper)
    for x in range(638, 675, 5):
        rect(x, 539, 2, 8, ink)
    words = [word(TITLE, 21, 11, 145), word(QUESTION, 136, 67, 422), word("BBL", 136, 98, 25),
             word(VERSION, 180, 97, 47), word(HEADING, 136, 144, 300),
             word("1. Adjusted test profile.", 136, 160, 154), word("2. Added test profiles.", 136, 176, 147),
             word("OK", 577, 537, 20), word("Cancel", 636, 536, 40)]
    labels = ["BBL", TITLE, HEADING + "\n" + NOTES + "\n", VERSION, QUESTION]
    return im, DIALOG, words, labels


@pytest.mark.parametrize("scale", [1, 2])
def test_verified_prompt_returns_notes_and_window_local_points(scale, theme):
    im, window, words, labels = capture(scale, theme=theme)
    result = preset_dialog.recognize(im, window, words[::-1], labels)
    assert result == {"version": VERSION, "notes": NOTES, "install": (587, 543), "cancel": (656, 543)}


def test_colors_are_compared_after_icc_conversion(monkeypatch):
    im, window, words, labels = capture(2, (79, 174, 66))
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)

    def transform(image, source, target, outputMode):
        assert outputMode == "RGB" and "sRGB" in ImageCms.getProfileName(target)
        lut = list(range(256)) * 3
        lut[79] = 0
        return image.point(lut)

    im.info["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    monkeypatch.setattr(ImageCms, "profileToProfile", transform)
    assert preset_dialog.recognize(im, window, words, labels)["version"] == VERSION
    im.info["icc_profile"] = b"invalid"
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)


@pytest.mark.parametrize("old,new", [(TITLE, "Software update"), (QUESTION, "Install this update?"),
                                      ("BBL", "Other"), (VERSION, "9.8.7.5"), (HEADING, "Release details"),
                                      ("1. Adjusted test profile.", "A different note")])
@pytest.mark.parametrize("side", ["visible", "accessible"])
def test_both_sources_must_agree_on_identity_version_and_notes(old, new, side):
    im, window, words, labels = capture()
    if side == "visible":
        words = [replace(w, text=w.text.replace(old, new)) for w in words]
    else:
        labels = [v.replace(old, new) for v in labels]
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)


@pytest.mark.parametrize("old,new", [(TITLE, "Configuration updates"), (QUESTION, QUESTION + " Later?"),
                                      ("BBL", "BBL Beta"), (HEADING, "Configuration details"),
                                      (VERSION, "9.8.7-rc"), (VERSION, "9.8.7.6 or 9.8.7.5"),
                                      ("2. Added test profiles.", "BBL 9.8.7.4")])
def test_matching_but_unrecognized_dialog_is_refused(old, new):
    im, window, words, labels = capture()
    labels = [v.replace(old, new) for v in labels]
    words = [replace(w, text=w.text.replace(old, new)) for w in words]
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)


@pytest.mark.parametrize("which", range(9))
def test_uncertain_visible_text_is_not_trusted(which):
    im, window, words, labels = capture()
    words[which] = replace(words[which], confidence=.6)
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)


@pytest.mark.parametrize("problem", [
    "title", "scale", "distorted", "no_notes", "extra_version", "extra_vendor", "extra_ok", "extra_cancel",
    "other_action", "wrong_order", "misaligned", "wrong_row", "clipped", "two_buttons", "unoutlined", "disabled",
    "blank_ok", "blank_cancel", "solid_cancel", "missing_cancel", "extra_text",
])
def test_no_points_returned_for_unknown_layout_or_ambiguous_controls(problem, theme):
    im, window, words, labels = capture(theme=theme)
    draw = ImageDraw.Draw(im)
    paper, ink, green = (THEMES[theme][k] for k in ("paper", "ink", "green"))
    if problem == "title":
        window = replace(window, title="")
    elif problem == "scale":
        window = replace(window, w=355, h=295)
    elif problem == "distorted":
        window = replace(window, h=600)
    elif problem == "no_notes":
        del words[5:7]
        labels[2] = HEADING
    elif problem == "extra_version":
        labels.append("1.0.0.0")
    elif problem == "extra_vendor":
        labels.append("Other")
    elif problem == "extra_ok":
        words.append(words[-2])
    elif problem == "extra_cancel":
        words.append(words[-1])
    elif problem == "other_action":
        words[-2] = replace(words[-2], text="Send")
    elif problem == "wrong_order":
        words[-1], words[-2] = replace(words[-1], text="OK"), replace(words[-2], text="Cancel")
    elif problem == "misaligned":
        words[-2] = replace(words[-2], x0=586, x1=606)
    elif problem == "wrong_row":
        words[3] = replace(words[3], y0=115, y1=127)
    elif problem == "clipped":
        words[-1] = replace(words[-1], x1=711)
    elif problem == "two_buttons":
        draw.rectangle((466, 532, 522, 553), green)
    elif problem == "unoutlined":
        draw.rectangle((627, 531, 684, 554), outline=paper)
    elif problem == "disabled":
        draw.rectangle((559, 532, 614, 553), "grey")
    elif problem == "blank_ok":
        draw.rectangle((577, 537, 596, 548), green)
    elif problem == "blank_cancel":
        draw.rectangle((636, 536, 675, 548), paper)
    elif problem == "solid_cancel":
        draw.rectangle((627, 531, 684, 554), ink)
    elif problem == "missing_cancel":
        draw.rectangle((627, 531, 684, 554), paper)
    elif problem == "extra_text":
        words.append(Word("Other", 430, 533, 467, 546))
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)


@pytest.mark.parametrize("button", ["ok", "cancel"])
def test_a_control_from_the_other_theme_is_refused(theme, button):
    im, window, words, labels = capture(theme=theme)
    other = capture(theme="dark" if theme == "light" else "light")[0]
    box = (559, 532, 615, 554) if button == "ok" else (627, 531, 685, 555)
    im.paste(other.crop(box), box)
    with pytest.raises(ControlError):
        preset_dialog.recognize(im, window, words, labels)
