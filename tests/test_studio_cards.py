"""Synthetic Studio material cards and OCR readback. No desktop, camera or printer."""
from dataclasses import replace

import pytest
from PIL import Image, ImageDraw

from bambu_mcp import print_guard, studio_ui as ui


JOB = "QWERTY-Fittings"
MAIN = ui.Window(8, JOB + ".gcode.3mf - Bambu Studio", 0, 0, 1120, 780)
DIALOG = ui.Window(8, ui.SEND_TITLE, 12, 23, 700, 690)
WHITE, BLACK = "#FFFFFF", "#000000"
WANT = {"job": JOB, "grams": 3.32, "filaments": [1, 2], "slots": ["A2", "A3"],
        "colors": {1: WHITE, 2: BLACK}, "plate": 1, "bed": "textured_plate"}


class Cards:
    """A full-window OCR pass can include icons. Each cropped label has independent OCR."""
    target = ui.Target("20PTEST0123", "Test printer")

    def __init__(self, cards=((BLACK, "A3"), (WHITE, "A2")), *, scale=1, arrow=" V", pencil=" 0"):
        self.image = Image.new("RGB", (DIALOG.w * scale, DIALOG.h * scale), "#EEEEEE")
        draw = ImageDraw.Draw(self.image)
        self.lines = []
        self.crops = {}

        def box(x, y, w, h):
            return x * scale, y * scale, (x + w) * scale, (y + h) * scale

        def line(text, x, y, w=80, h=12):
            self.lines.append(ui.Word(text, *box(x, y, w, h)))

        def isolated(text, x, y, w, h):
            # Identify the requested crop by a unique synthetic label at its center.
            color = (53, 71, len(self.crops) + 1)
            draw.rectangle(box(x, y, w, h), fill=color)
            self.crops[color] = [ui.Word(text, 0, 0, w * scale, h * scale)]

        isolated(JOB + ".gcode", 60, 45, 170, 12)
        line(JOB + ".gcode" + pencil, 60, 45, 193)
        line(self.target.studio_name, 380, 45)
        line("3.32 g", 100, 84)
        line("Plate 1", 230, 84)
        line("Textured PEI Plate", 370, 84)
        line("Filament", 30, 170)
        line("Main Nozzle", 30, 200)
        for i, (color, slot) in enumerate(cards):
            x = 90 + i * 96
            draw.rectangle(box(x - 30, 240, 60, 20), fill=color)
            line("PLA", x - 12, 244, 24)
            isolated(slot, x - 5, 267, 18, 12)
            line(slot + arrow, x - 6, 267, 28)
        draw.rectangle(box(590, 630, 80, 32), fill=ui.GREEN)
        line("Send", 615, 640, 30)

    def windows(self):
        return [MAIN, DIALOG]

    def picture(self, window):
        assert window == DIALOG
        return self.image

    def words(self, picture):
        if picture is self.image:
            return list(self.lines)
        return self.crops.get(picture.getpixel((picture.width // 2, picture.height // 2)), [])

    def inspect(self, want=WANT, **kwargs):
        return ui._inspect(self, MAIN, DIALOG, want, **kwargs)

    def read_cards(self, want=WANT):
        words = ui._caption_and_cards(self, self.image, DIALOG, self.lines, JOB, want)
        return ui.read_send_window(words, JOB, self.target)


@pytest.mark.parametrize("scale", [1, 2])
@pytest.mark.parametrize("arrow", ["", " V", "Y", "v", "∨", "⌄", "▾", "▼"])
def test_reversed_cards_use_the_sliced_color_not_visual_order(scale, arrow):
    desk = Cards(scale=scale, arrow=arrow)
    seen = desk.read_cards()
    assert seen["names"] == [JOB]
    assert seen["slots"] == ["A3", "A2"] and seen["filaments"] == [2, 1]
    _, point, reasons, changes = desk.inspect()
    assert point == pytest.approx((630.5, 646.5), abs=.5)
    assert reasons == changes == []


def test_nonconsecutive_numbers_and_opaque_alpha_with_unrelated_text():
    desk = Cards(pencil=" ✎")
    desk.lines.extend([ui.Word("Nozzle Offset Calibration", 65, 401, 200, 421),
                       ui.Word("PLA settings", 440, 120, 500, 140)])
    want = {**WANT, "filaments": [1, 4], "colors": {1: "#ffffffff", 4: "#000000FF"}}
    assert desk.read_cards(want)["filaments"] == [4, 1]
    assert desk.inspect(want)[2:] == ([], [])


def test_requested_change_targets_the_matched_card_then_requires_new_readback():
    desk = Cards(((BLACK, "A1"), (WHITE, "A2")))
    want = {**WANT, "requested_slots": {2: "A3"}}
    _, _, reasons, changes = desk.inspect(want, prepare=True)
    assert not reasons
    (label, word, tray), = changes
    assert (label, tray) == ("filament 2", "A3")
    assert 60 < word.x0 < word.x1 < 120  # black card on the left
    assert desk.inspect(want)[2]
    assert Cards().inspect(want)[2:] == ([], [])


@pytest.mark.parametrize("missing", ["Filament", "Main Nozzle"])
def test_no_card_inference_from_an_unrelated_layout(missing):
    desk = Cards()
    desk.lines = [line for line in desk.lines if line.text != missing]
    assert desk.inspect()[2]


@pytest.mark.parametrize("cards, colors", [
    (((BLACK, "A2"), (WHITE, "A3")), {1: WHITE, 2: BLACK}),  # slots right in screen order only
    (((WHITE, "A2"), (WHITE, "A3")), {1: WHITE, 2: BLACK}),
    (((BLACK, "A3"), (BLACK, "A2")), {1: BLACK, 2: BLACK}),
    (((WHITE, "A2"), ("#F7F7F7", "A3")), {1: WHITE, 2: "#F7F7F7"}),
    (((WHITE, "A2"), (BLACK, "A3")), {1: WHITE, 2: "#0000007F"}),
    (((WHITE, "A2"), (BLACK, "A3")), {1: WHITE}),
    (((WHITE, "A2"), (BLACK, "A2")), {1: WHITE, 2: BLACK}),
])
def test_unverified_colors_and_mismatched_assignments_do_not_pass(cards, colors):
    desk = Cards(cards)
    _, _, reasons, changes = desk.inspect({**WANT, "colors": colors})
    assert reasons and not changes


def test_both_sides_of_the_header_must_match():
    desk = Cards()
    ImageDraw.Draw(desk.image).rectangle((108, 245, 116, 255), fill=WHITE)
    assert desk.inspect()[2]


@pytest.mark.parametrize("index, replacement", [(0, JOB + "-old.gcode"), (1, "A4"), (2, "A3")])
@pytest.mark.parametrize("failure", ["wrong", "duplicate", "empty", "uncertain"])
def test_joined_icons_require_an_independent_read_of_the_exact_caption_or_tray(index, replacement, failure):
    desk = Cards()
    label = list(desk.crops.values())[index]
    if failure == "wrong":
        label[0] = replace(label[0], text=replacement)
    elif failure == "duplicate":
        label.append(label[0])
    elif failure == "empty":
        label.clear()
    else:
        label[0] = replace(label[0], confidence=.8)
    assert desk.inspect()[2]


@pytest.mark.parametrize("text", ["A2", "Filament 2: A3", "Warning", "Printer: Other", JOB, "PLA"])
def test_extra_labels_cannot_disappear_during_card_normalization(text):
    desk = Cards()
    desk.lines.append(ui.Word(text, 310, 320, 440, 337))
    assert desk.inspect()[2]


def test_two_possible_labels_at_the_same_card_are_ambiguous():
    desk = Cards()
    desk.lines.append(ui.Word("Other", 87, 267, 109, 279))
    assert desk.inspect()[2]


def test_unrelated_suffix_is_not_an_edit_icon():
    desk = Cards(pencil=" copy")
    assert desk.inspect()[2]


def test_even_one_card_cannot_fall_back_to_a_contradicted_slot():
    desk = Cards(((WHITE, "A2"),))
    want = {**WANT, "slots": ["A2"], "filaments": [1], "colors": {1: WHITE}}
    assert desk.inspect(want)[2:] == ([], [])
    tray = list(desk.crops.values())[1]
    tray[0] = replace(tray[0], text="A3")
    assert desk.inspect(want)[2]


@pytest.mark.parametrize("first, second", [("1 A2", "2 A3"), ("1: A2", "2: A3"),
                                            ("Filament 1: A2", "Filament 2: A3")])
def test_numbered_ocr_cannot_override_unverified_card_colours(first, second):
    desk = Cards(((BLACK, first), (WHITE, second)), arrow="")
    for colors in (WANT["colors"], {}, {1: WHITE}):
        _, point, reasons, changes = desk.inspect({**WANT, "colors": colors}, prepare=True)
        assert point is None and reasons and not changes


def test_unverified_numbered_card_never_opens_the_slot_picker():
    desk = Cards(((WHITE, "1: A1"), (BLACK, "2: A3")), arrow="")
    want = {**WANT, "requested_slots": {1: "A2"}}
    _, point, reasons, changes = desk.inspect(want, prepare=True)
    assert point is None and reasons and not changes


def test_legacy_layout_still_accepts_explicit_assignments():
    desk = Cards(((WHITE, "1: A2"), (BLACK, "Filament 2: A3")), arrow="")
    desk.lines = [line for line in desk.lines if line.text not in ("Filament", "Main Nozzle")]
    assert desk.inspect()[2:] == ([], [])


@pytest.mark.parametrize("first, slot", [("A2", "A2"), ("1: HT-A", "HT-A")])
def test_named_feeds_remain_explicit_and_nozzle_specific(first, slot):
    desk = Cards(((WHITE, first), (BLACK, "2: Ext Auxiliary")), arrow="")
    want = {**WANT, "slots": [slot, "external spool (auxiliary nozzle)"]}
    assert desk.inspect(want)[2:] == ([], [])
    assert desk.inspect({**want, "slots": [slot, "external spool (main nozzle)"]})[2]


@pytest.mark.parametrize("suffix", ["", ".gcode", ".3mf", ".gcode.3mf"])
def test_exact_reported_job_with_known_suffix(suffix):
    assert print_guard.matches(JOB, JOB + suffix)


@pytest.mark.parametrize("reported", [None, JOB[:6] + ".gcode", JOB + "-other.gcode", "copy-" + JOB + ".gcode",
                                       JOB + ".gcode.3mf.bak", JOB + ".gcode.gcode", JOB + ".gcode "])
def test_similar_job_cannot_confirm_the_send(reported):
    assert not print_guard.matches(JOB, reported)
