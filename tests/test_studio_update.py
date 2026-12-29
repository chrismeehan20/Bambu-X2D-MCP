"""Exercise preset review and dispatch without any desktop, network or device access."""
from dataclasses import replace
from time import monotonic

import pytest

from bambu_mcp import studio_update as update
from bambu_mcp.control import ControlError
from bambu_mcp.studio_ui import BeforeInput, PRESET_TITLE, Window


PID = 123
DOC = Window(PID, "Example", 0, 0, 1200, 800, object())
PROMPT = Window(PID, PRESET_TITLE, 100, 50, 700, 600, object())
OTHER = replace(PROMPT, title="Another question", identity=object())
DETAILS = dict(version="1.2.3", notes="New settings", install=(577, 553), cancel=(645, 553))


class Desk:
    def __init__(self):
        self.pid = PID
        self.open = [DOC, PROMPT]
        self.children = [dict(AXRole="AXStaticText", AXValue=text) for text in
                         (PRESET_TITLE, "Question", "BBL", DETAILS["version"], DETAILS["notes"])]
        self.children.append(dict(AXRole="AXImage"))
        self.roles = {PROMPT.identity: "AXDialog", DOC.identity: "AXStandardWindow", OTHER.identity: "AXDialog"}
        self.image = object()
        self.details = dict(DETAILS)
        self.log = []
        self.clicks = []
        self.after = [DOC]
        self.during_read = None
        self.pauses = 0

    def select_preset_process(self, pid):
        self.log.append(("select", pid))
        return self.pid

    def windows(self):
        if self.clicks:
            if isinstance(self.after, Exception):
                raise self.after
            if callable(self.after):
                return self.after()
            return list(self.after)
        return list(self.open)

    def _get(self, element, key):
        if isinstance(element, dict):
            return element[key]
        if key == "AXSubrole":
            return self.roles.get(element, "AXDialog")
        assert key == "AXChildren" and element is PROMPT.identity
        return self.children

    def _front(self, window):
        self.log.append(("front", window))

    def picture(self, window):
        assert window == PROMPT
        return self.image

    def words(self, image):
        assert image is self.image
        return ["synthetic"]

    def recognize(self, image, dialog, words, labels):
        assert image is self.image and dialog == PROMPT and words == ["synthetic"]
        assert labels == [item["AXValue"] for item in self.children if item["AXRole"] == "AXStaticText"]
        self.log.append("recognize")
        if self.during_read:
            self.during_read()
        return self.details

    def permission(self):
        self.log.append("check")

    def click(self, window, x, y, *, deadline):
        self.log.append("click")
        self.clicks.append((window, x, y, deadline))

    def pause(self, seconds):
        self.pauses += 1


@pytest.fixture
def desk(monkeypatch, tmp_path):
    fake = Desk()
    monkeypatch.setattr(update.profiles, "STUDIO_DATA", tmp_path)
    monkeypatch.setattr(update.preset_dialog, "recognize", fake.recognize)
    return fake


@pytest.mark.parametrize("action,status", [("install", "install_requested"), ("cancel", "cancelled")])
def test_inspection_never_activates_and_decision_rechecks_before_one_click(desk, action, status):
    review, image = update.inspect(desk)
    labels = tuple(item["AXValue"] for item in desk.children if item["AXRole"] == "AXStaticText")
    assert image is desk.image and review == update.Review(PROMPT, DOC, labels=labels, **DETAILS)
    assert desk.log == [("select", None), "recognize"] and not desk.clicks
    until = monotonic() + 60
    result = update.choose(desk, review, action, until, desk.permission)
    assert (result["status"], result["action"], result["version"], result["package"]) == (
        status, action, DETAILS["version"], "BBL")
    assert desk.log[2:] == [("select", PID), ("front", PROMPT), "recognize", "check", "click"]
    assert desk.clicks == [(PROMPT, *DETAILS[action], until)]


def test_absent_prompt_cannot_be_replayed(desk):
    review, _ = update.inspect(desk)
    desk.pid = None
    assert update.inspect(desk) == (None, None)
    with pytest.raises(ControlError):
        update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert not desk.clicks and ("front", PROMPT) not in desk.log


@pytest.mark.parametrize("action,expiry", [("dismiss", 60), ("install", -1), ("cancel", -1)])
def test_expired_or_unknown_choice_does_not_activate(desk, action, expiry):
    review, _ = update.inspect(desk)
    desk.log.clear()
    with pytest.raises(ControlError):
        update.choose(desk, review, action, monotonic() + expiry, desk.permission)
    assert not desk.log and not desk.clicks


def test_permission_revoked_after_readback(desk):
    review, _ = update.inspect(desk)

    def denied():
        assert desk.log.count("recognize") == 2
        raise ControlError("permission revoked")

    with pytest.raises(ControlError, match="permission revoked"):
        update.choose(desk, review, "cancel", monotonic() + 60, denied)
    assert not desk.clicks


@pytest.mark.parametrize("change", ["labels", "dialog", "extra"])
def test_last_permission_check_cannot_change_the_reviewed_prompt(desk, change):
    review, _ = update.inspect(desk)

    def changed():
        if change == "labels":
            desk.children[3]["AXValue"] = "2.0.0"
        elif change == "dialog":
            desk.open[1] = replace(PROMPT, identity=object())
        else:
            desk.open.append(OTHER)

    with pytest.raises(ControlError):
        update.choose(desk, review, "install", monotonic() + 60, changed)
    assert not desk.clicks


def test_expiry_during_permission_recheck(desk):
    # A deterministic deadline, without sleeping or patching the system clock.
    class Deadline:
        expired = False

        def __le__(self, now):
            return self.expired

    deadline = Deadline()
    review, _ = update.inspect(desk)
    with pytest.raises(ControlError, match="expired"):
        update.choose(desk, review, "install", deadline, lambda: setattr(deadline, "expired", True))
    assert deadline.expired and not desk.clicks


@pytest.mark.parametrize("windows", [
    [], [OTHER], [DOC, PROMPT, OTHER], [PROMPT, OTHER], [PROMPT, PROMPT],
    [replace(PROMPT, pid=456)], [replace(PROMPT, identity=None)], [DOC, replace(PROMPT, x=99)],
    [DOC, replace(PROMPT, identity=object())], [replace(DOC, identity=object()), PROMPT],
])
def test_changed_or_ambiguous_windows_are_never_activated(desk, windows):
    review, _ = update.inspect(desk)
    desk.open = windows
    with pytest.raises(ControlError):
        update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert ("front", PROMPT) not in desk.log and not desk.clicks


@pytest.mark.parametrize("failure", ["wrong role", "extra child", "unknown child", "label change", "new question"])
def test_unknown_or_changing_controls_block_review(desk, failure):
    if failure == "wrong role":
        desk.roles[PROMPT.identity] = "AXStandardWindow"
    elif failure == "extra child":
        desk.children.append(dict(AXRole="AXImage"))
    elif failure == "unknown child":
        desk.children[-1]["AXRole"] = "AXTextField"
    elif failure == "label change":
        desk.during_read = lambda: desk.children[3].update(AXValue="2.0.0")
    else:
        desk.during_read = lambda: desk.open.append(OTHER)
    with pytest.raises(ControlError):
        update.inspect(desk)
    assert not desk.clicks


@pytest.mark.parametrize("change", [dict(version="2.0.0"), dict(notes="Other"), dict(install=(577, 550)),
                                    dict(cancel=(643, 553))])
def test_package_and_both_button_positions_are_bound_to_the_review(desk, change):
    review, _ = update.inspect(desk)
    desk.details.update(change)
    with pytest.raises(ControlError):
        update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert not desk.clicks


@pytest.mark.parametrize("after", [[], [PROMPT, DOC], [OTHER, DOC], [replace(DOC, identity=object())],
                                    [replace(PROMPT, identity=object()), DOC], OSError("readback failed")])
def test_unconfirmed_outcomes_never_cause_another_click(desk, after):
    review, _ = update.inspect(desk)
    desk.after = after
    result = update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed"
    assert len(desk.clicks) == 1 and desk.pauses <= 8


@pytest.mark.parametrize("replaced", [False, True])
def test_only_the_original_prompt_may_take_time_to_close(desk, replaced):
    review, _ = update.inspect(desk)
    prompt = replace(PROMPT, identity=object()) if replaced else PROMPT
    desk.after = lambda: [prompt, DOC] if desk.pauses == 1 else [DOC]
    result = update.choose(desk, review, "cancel", monotonic() + 60, desk.permission)
    assert result["status"] == ("not_confirmed" if replaced else "cancelled")
    assert desk.pauses == (1 if replaced else 2) and len(desk.clicks) == 1


def test_dialog_without_a_parent_does_not_prove_success_by_disappearing(desk):
    desk.open, desk.after = [PROMPT], []
    review, _ = update.inspect(desk)
    assert review.document is None
    result = update.choose(desk, review, "cancel", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed" and len(desk.clicks) == 1


@pytest.mark.parametrize("error", [BeforeInput("blocked"), OSError("post failed")])
def test_pre_input_refusal_is_distinct_from_uncertain_post(desk, error):
    review, _ = update.inspect(desk)
    calls = []

    def fail(*args, **kwargs):
        calls.append(args)
        raise error

    desk.click = fail
    if isinstance(error, BeforeInput):
        with pytest.raises(BeforeInput, match="blocked"):
            update.choose(desk, review, "cancel", monotonic() + 60, desk.permission)
    else:
        result = update.choose(desk, review, "cancel", monotonic() + 60, desk.permission)
        assert result["status"] == "not_confirmed"
    assert len(calls) == 1 and desk.pauses == 0


def test_same_window_reused_for_a_followup_is_unconfirmed(desk):
    current, _ = update.inspect(desk)

    def followup():
        desk.children[1]["AXValue"] = "A different question"
        return [DOC, PROMPT] if desk.pauses == 1 else [DOC]

    desk.after = followup
    result = update.choose(desk, current, "cancel", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed" and len(desk.clicks) == 1


@pytest.fixture
def installed_manifest(desk, tmp_path):
    desk.details["version"] = desk.children[3]["AXValue"] = "2.9.0.93"
    path = tmp_path / "system" / "BBL.json"
    path.parent.mkdir()
    path.write_text('{"version": "02.09.00.92"}')
    return path


@pytest.mark.parametrize("mark_edited", [False, True])
def test_install_readback_accepts_only_the_same_document_and_a_new_system_version(desk, installed_manifest, mark_edited):
    review, _ = update.inspect(desk)

    def apply():
        if desk.pauses == 1:
            return [DOC, PROMPT]
        if desk.pauses == 2:
            installed_manifest.write_text('{"version":')  # Studio is still writing the manifest.
        else:
            installed_manifest.write_text('{"version": "02.09.00.93"}')
        return [replace(DOC, title="* " + DOC.title)] if mark_edited else [DOC]

    desk.after = apply
    result = update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert result["status"] == "installed" and result["version"] == "2.9.0.93"
    assert "health_check" in result["next_step"] and desk.pauses == 3 and len(desk.clicks) == 1


@pytest.mark.parametrize("change", [
    dict(title="* Other"), dict(title="*Example"), dict(title="* * Example"),
    dict(identity=object()), dict(pid=456), dict(x=12),
])
def test_new_version_does_not_confirm_a_different_window(desk, installed_manifest, change):
    review, _ = update.inspect(desk)

    def changed():
        installed_manifest.write_text('{"version":"02.09.00.93"}')
        return [replace(DOC, **change)]

    desk.after = changed
    result = update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed" and len(desk.clicks) == 1


@pytest.mark.parametrize("case", ["staged", "same", "format", "missing_before", "missing_after", "bad", "wrong",
                                  "short", "link", "large", "replacement"])
def test_edited_title_is_insufficient_without_confirmed_install(desk, installed_manifest, tmp_path, case):
    staged = tmp_path / "ota" / "BBL.json"
    staged.parent.mkdir()
    staged.write_text('{"version":"02.09.00.93"}')
    if case == "missing_before":
        installed_manifest.unlink()
    elif case in ("same", "format"):
        installed_manifest.write_text('{"version":"2.9.0.93"}')
    review, _ = update.inspect(desk)

    def unproven():
        if desk.pauses == 1:
            if case in ("format", "missing_before"):
                installed_manifest.write_text(staged.read_text())
            elif case in ("missing_after", "link"):
                installed_manifest.unlink()
                if case == "link":
                    installed_manifest.symlink_to(staged)
            elif case == "bad":
                installed_manifest.write_text('{"version": 93}')
            elif case == "wrong":
                installed_manifest.write_text('{"version":"2.9.0.930"}')
            elif case == "short":
                installed_manifest.write_text('{"version":"2.9.93"}')
            elif case == "large":
                installed_manifest.write_text(staged.read_text() + " " * (4 * 1024 * 1024))
        elif case == "replacement":
            installed_manifest.write_text(staged.read_text())
            return [DOC, PROMPT] if desk.pauses == 2 else [DOC]
        return [replace(DOC, title="* " + DOC.title)]

    desk.after = unproven
    result = update.choose(desk, review, "install", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed" and desk.pauses <= 8 and len(desk.clicks) == 1


def test_cancel_never_reads_installed_profiles_or_accepts_an_edited_document(desk, monkeypatch):
    monkeypatch.setattr(update, "_installed_version", lambda: pytest.fail("unexpected manifest read"))
    review, _ = update.inspect(desk)
    desk.after = [replace(DOC, title="* " + DOC.title)]
    result = update.choose(desk, review, "cancel", monotonic() + 60, desk.permission)
    assert result["status"] == "not_confirmed" and len(desk.clicks) == 1
