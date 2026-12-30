"""AppKit fakes only. Never activate an actual app."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from bambu_mcp import studio_focus


class App:
    def __init__(self, pid, bundle):
        self.pid = pid
        self.bundle = bundle
        self.path = Path("/synthetic", bundle)
        self.processIdentifier = lambda: self.pid
        self.bundleIdentifier = lambda: self.bundle
        self.executableURL = lambda: SimpleNamespace(path=lambda: self.path)
        self.isEqual_ = lambda other: other is self
        self.isTerminated = self.isHidden = lambda: False
        self.isFinishedLaunching = lambda: True
        self.activationPolicy = lambda: 0
        self.activations = []
        self.activateWithOptions_ = self.activations.append


class Mac:
    NSWorkspaceDidActivateApplicationNotification = "activated"
    NSWorkspaceApplicationKey = "app"
    NSApplicationActivationPolicyProhibited = 2
    NSApplicationActivateIgnoringOtherApps = 2

    def __init__(self):
        self.front = self.previous = App(10, "editor")
        self.studio = App(20, "studio")
        self.other = App(30, "browser")
        self.running = {app.pid: app for app in (self.previous, self.studio, self.other)}
        self.buttons = 0
        self.observer = None
        self.NSWorkspace = SimpleNamespace(sharedWorkspace=lambda: self)
        self.NSRunningApplication = SimpleNamespace(runningApplicationWithProcessIdentifier_=self.running.get)
        self.NSEvent = SimpleNamespace(pressedMouseButtons=lambda: self.buttons)
        self.frontmostApplication = lambda: self.front
        self.notificationCenter = lambda: self

    def addObserverForName_object_queue_usingBlock_(self, name, obj, queue, callback):
        self.observer = callback
        return callback

    def removeObserver_(self, token):
        assert token is self.observer
        self.observer = None

    def switch(self, app):
        self.front = app
        if self.observer:
            self.observer(SimpleNamespace(userInfo=lambda: {"app": app}))


@pytest.fixture
def mac(monkeypatch):
    api = Mac()
    monkeypatch.setattr(studio_focus, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(studio_focus, "_mac", lambda: (api, "studio", Path("/synthetic/studio")))
    monkeypatch.setattr(studio_focus, "_front_pid", lambda: api.front.pid if api.front else None)
    yield api
    assert api.observer is None
    assert not api.studio.activations and not api.other.activations


def test_restores_only_at_exit(mac):
    with studio_focus.return_to_previous_app() as focus:
        mac.switch(mac.studio)
        focus.studio_pid = mac.studio.pid
        assert not mac.previous.activations
    assert mac.previous.activations == [mac.NSApplicationActivateIgnoringOtherApps]


@pytest.mark.parametrize("case", ["unbound", "pid", "bundle", "executable", "mouse", "away", "away-and-back",
                                  "studio", "reused", "closed", "terminated", "hidden", "launching", "prohibited"])
def test_leaves_focus_alone_when_evidence_changes(mac, case):
    if case == "studio":
        mac.front = mac.studio
    original = mac.front
    with studio_focus.return_to_previous_app() as focus:
        mac.switch(mac.studio)
        if case != "unbound":
            focus.studio_pid = 21 if case == "pid" else mac.studio.pid
        if case == "bundle":
            mac.studio.bundle = "other"
        elif case == "executable":
            mac.studio.path = Path("/synthetic/other")
        elif case == "mouse":
            mac.buttons = 8
        elif case == "away":
            mac.front = mac.other  # no notification delivered
        elif case == "away-and-back":
            mac.switch(mac.other)
            mac.switch(mac.studio)
        elif case == "reused":
            mac.running[10] = App(10, "editor")
        elif case == "closed":
            del mac.running[10]
        elif case == "terminated":
            original.isTerminated = lambda: True
        elif case == "hidden":
            original.isHidden = lambda: True
        elif case == "launching":
            original.isFinishedLaunching = lambda: False
        elif case == "prohibited":
            original.activationPolicy = lambda: mac.NSApplicationActivationPolicyProhibited
    assert not original.activations and not any(app.activations for app in mac.running.values())


@pytest.mark.parametrize("body_raises", [False, True])
def test_restore_cannot_change_outcome(mac, body_raises):
    def fail(_):
        raise RuntimeError("activation failed")

    mac.previous.activateWithOptions_ = fail
    error = ValueError("original result")

    def run():
        with studio_focus.return_to_previous_app() as focus:
            mac.switch(mac.studio)
            focus.studio_pid = mac.studio.pid
            if body_raises:
                raise error
            return "success"

    if body_raises:
        with pytest.raises(ValueError) as caught:
            run()
        assert caught.value is error
    else:
        assert run() == "success"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_no_native_environment(monkeypatch, platform):
    calls = []

    def unavailable():
        calls.append(True)
        raise ImportError("no AppKit")

    monkeypatch.setattr(studio_focus, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(studio_focus, "_mac", unavailable)
    with studio_focus.return_to_previous_app() as focus:
        focus.studio_pid = 20
    assert calls == ([True] if platform == "darwin" else [])


def test_stale_workspace_cache_cannot_hide_foreground_change(mac):
    mac.frontmostApplication = lambda: mac.previous
    with studio_focus.return_to_previous_app() as focus:
        focus.studio_pid = mac.studio.pid
        mac.switch(mac.studio)
    assert mac.previous.activations == [2]


@pytest.mark.parametrize("valid", [False, True])
def test_return_to_another_studio_instance_only_if_verified(mac, valid):
    mac.previous.bundle = "studio"
    if valid:
        mac.previous.path = mac.studio.path
    with studio_focus.return_to_previous_app() as focus:
        focus.studio_pid = mac.studio.pid
        mac.switch(mac.studio)
    assert mac.previous.activations == ([2] if valid else [])


@pytest.mark.parametrize("handle, info, final, expected", [
    ("ASN:0x0-0xabc:", '"pid"=37', "ASN:0x0-0xabc:", 37),
    ("ASN:0x0-0xabc:", '"pid"=37', "ASN:0x0-0xdef:", None),
    ("ASN:0x0-0xabc:", '"pid"=invalid', "ASN:0x0-0xabc:", None),
    ("ASN:0x0-0xabc:", '"pid"=37\n"pid"=38', "ASN:0x0-0xabc:", None),
    ("--unexpected", '"pid"=37', "--unexpected", None),
])
def test_native_lookup_is_bounded_and_checks_for_app_switch(monkeypatch, handle, info, final, expected):
    answers = iter([handle, info, final])

    def run(cmd, **kwargs):
        assert cmd[0] == "/usr/bin/lsappinfo" and kwargs["timeout"] == 1
        return SimpleNamespace(stdout=next(answers))

    monkeypatch.setattr(studio_focus.subprocess, "run", run)
    assert studio_focus._front_pid() == expected


@pytest.mark.parametrize("change", ["mouse", "away", "switched_back", "no_change"])
def test_delayed_activation_needs_the_original_app_and_an_idle_mouse(mac, change):
    with studio_focus.return_to_previous_app() as focus:
        assert focus.can_wake()
        if change == "mouse":
            mac.buttons = 1
        if change == "away":
            mac.front = mac.other
        if change == "switched_back":
            mac.switch(mac.other)
            mac.switch(mac.previous)
        assert focus.can_wake() == (change == "no_change")


def test_interrupted_preview_tracks_focus_and_respects_user_switch(mac):
    with studio_focus.return_to_previous_app() as focus:
        assert studio_focus.track_preview(mac.studio.pid, waking=True)
        assert focus.studio_pid == mac.studio.pid
        mac.switch(mac.other)
        assert not studio_focus.track_preview(mac.studio.pid, waking=True)
    assert studio_focus.track_preview(mac.studio.pid, waking=True)
    assert not mac.previous.activations
