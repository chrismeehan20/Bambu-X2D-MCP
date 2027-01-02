"""Custom G-code approval, files that hold only a finished slice, and handing files to Studio.
Window tests use a simulated Mac. The last part uses real Studio on the command line."""
import json
import re
import time
import zipfile
from dataclasses import replace
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from bambu_mcp import confirm
from bambu_mcp import layer_gcode as lg
from bambu_mcp import slicer, studio_session as session, studio_ui, studio_window
from bambu_mcp import threemf as mf
from bambu_mcp.control import ControlError
from test_everyday_projects import CUSTOM, PAUSE, add, events
from test_x2d_regressions import api, checked, idle_status, make_project
from test_x2d_studio_regressions import PETG, PLA, create, studio


# ---------------------------------------------------------------- custom G-code
@pytest.mark.parametrize("line", ["M106 P2 S255", "M107", "G4 S5", "G4 P500", "M400", "M400 S1", "M117 Hello there",
                                  "M300 S440 P200", "M1006 A53 B9 L50 C53 D9 M50 E53 F9 N50", "M960 S5 P1"])
def test_harmless_commands(line):
    assert lg.harmless([line])


@pytest.mark.parametrize("line", ["M104 S230", "G1 Z10", "G28", "T1", "M106 S300", "M106 P1 S0 M104 S300", "M106 P1 S0 M106 P1 S9",
                                  "M106 S{x}", "N10 M106 S1*5", "G4 S600", "G4 P-5", "M960 S1 P1", "M1006 S1 M104 S300",
                                  "M117 HI M104 S300", "M106.2 S1", "M1171 S1", "UNKNOWN", "M109"])
def test_everything_else_needs_approval(line):
    assert not lg.harmless([line]) and lg.explain(line)


def test_long_waits_add_up():
    assert lg.harmless(["G4 S60"] * 2) and not lg.harmless(["G4 S60"] * 3)


def test_what_is_shown_is_what_studio_gets():
    # Studio writes line breaks into attributes unescaped; a plain XML reader would join these into one line.
    raw = (b'<custom_gcodes_per_layer>\n<plate>\n<plate_info id="1"/>\n<layer top_z="4" type="4" extruder="1" color="" '
           b'extra="m106 p2 s99 ; fan\nM104  S230\r\n;only words\nM117 a | b" gcode="x\ny"/>\n</plate>\n</custom_gcodes_per_layer>')
    layer = next(ET.fromstring(mf._clean_events(raw, False)[0]).iter("layer"))
    assert layer.get("extra").split("\n") == ["M106 P2 S99", "M104 S230", "M117 a b"] and layer.get("gcode") == ""
    # Studio inserts the text of kinds it doesn't know as well
    odd = mf._clean_events(events({"top_z": "4", "type": "9", "extra": "M104 S299"}), False)[0]
    assert next(ET.fromstring(odd).iter("layer")).get("type") == str(mf.CUSTOM)


def test_approval_covers_only_that_text_at_that_height(api, monkeypatch):
    monkeypatch.setattr(confirm, "on_this_mac", lambda *_: confirm.ALLOWED)
    source = make_project(api).path
    add(source, **{mf.LAYER_EVENTS: events(PAUSE, CUSTOM, {**CUSTOM, "top_z": "7", "extra": "M106 S99"})})
    asked = api.import_project(str(source), "Hot")
    assert asked["status"] == "needs_approval" and not (api.WORKSPACE / "Hot").exists()
    (entry,) = asked["custom_gcode"]  # the fan at 7 mm is harmless
    assert entry["commands"] == [{"command": "M104 S299", "does": lg.explain("M104 S299")}]
    assert entry["approve_with"] == "plate 1, 4 mm: M104 S299"
    for wrong in ("plate 1, 4 mm: M104 S200", "plate 1, 5 mm: M104 S299", "M104 S299", "all"):
        with pytest.raises(api.ToolError, match="Not in this file as approved"):
            api.import_project(str(source), "Hot", approve_custom_gcode=[wrong])
    out = api.import_project(str(source), "Hot", approve_custom_gcode=[entry["approve_with"]])
    assert [e["event"] for e in out["layer_events"]] == ["pause", "custom G-code", "custom G-code"]
    api.export_project("Hot", "approved.3mf")
    # changed behind the connector's back: the approval no longer fits
    project = api._load("Hot")
    project.files[mf.LAYER_EVENTS] = project.files[mf.LAYER_EVENTS].replace(b"S299", b"S300")
    project.save()
    for call in (lambda: api.export_project("Hot", "changed.3mf"), lambda: api.slice("Hot"),
                 lambda: api.open_in_bambu_studio("Hot", sliced=False)):
        monkeypatch.setattr(api.lib(), "is_x2d", lambda *_: True)
        with pytest.raises(api.ToolError, match="hasn't been approved"):
            call()


# ---------------------------------------------------------------- files with only a slice
def test_a_foreign_slice_is_never_called_ready(api, checked, monkeypatch, tmp_path):
    path, status = checked
    make = json.loads(zipfile.ZipFile(api._pdir("Sample") / "project.3mf").read(mf.PROJECT_SETTINGS))
    foreign = tmp_path / "p1s.gcode.3mf"
    with zipfile.ZipFile(path) as z, zipfile.ZipFile(foreign, "w") as o:
        for n in z.namelist():
            o.writestr(n, z.read(n))
        if mf.PROJECT_SETTINGS not in z.namelist():
            o.writestr(mf.PROJECT_SETTINGS, json.dumps({**make, "printer_settings_id": "Bambu Lab P1S 0.4 nozzle"}))
        if mf.MODEL not in z.namelist():
            o.writestr(mf.MODEL, ET.tostring(ET.Element(mf.C + "model")))
    monkeypatch.setattr(api.lib(), "is_x2d", lambda name: "X2D" in str(name))
    out = api.inspect_sliced_file(str(foreign))
    assert out["check"]["ready"] is False and "P1S" in out["check"]["problems"][0]


def test_temperatures_come_from_the_toolpath(tmp_path):
    path = tmp_path / "x.gcode.3mf"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("Metadata/plate_1.gcode", "; M104 S999\nM104 S0\nM109 S231 A ; S400\n  M140 S65\nM400 U1\nM400 U10\n")
    facts = slicer.toolpath_facts(path, 1)
    assert {k: facts[k] for k in ("nozzle_max_c", "bed_max_c", "chamber_max_c", "pauses", "complete")} == {
        "nozzle_max_c": 231, "bed_max_c": 65, "chamber_max_c": None, "pauses": 1, "complete": False}


# ---------------------------------------------------------------- opening files in Studio
LOADING = "Loading..."


@pytest.fixture
def mac(monkeypatch, tmp_path):
    """A personal window plus one Studio process per preview. The clock only moves when the connector waits."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    state = SimpleNamespace(windows=[(100, None)], previews={}, launches=[], single=False, launch_as="{file}",
                            birth=time.time(), sources=[], quits=[], refuses=set(), loading=[], dialogs={},
                            births={}, now=1000., real_root=session._root)
    clock = SimpleNamespace(monotonic=lambda: state.now, time=lambda: state.birth + state.now - 1000)

    def open_review(code="ABCDEF", project="P", suffix=".gcode.3mf"):
        review = tmp_path / "projects" / project / "review"
        review.mkdir(parents=True, exist_ok=True)
        path = review / f"{code}-Knob{suffix}"
        path.write_bytes(code.encode())
        state.sources.append(path)
        return slicer.open_in_studio(path)

    def launch(path):
        state.launches.append(path)
        if isinstance(state.launch_as, OSError):
            raise state.launch_as
        pid = 199 + len(state.launches)
        state.births[pid] = clock.time()
        argument = state.launch_as and state.launch_as.format(file=path)
        state.windows.append((pid, argument))
        if argument == str(path):
            state.previews[pid] = studio_window.StudioWindow(path.stem, False, False, None, 100 + pid)

    def visible():
        """One row per window. While a file loads, each look consumes the next (title, dialogs, inspection)."""
        rows = [dict(kCGWindowOwnerPID=100, kCGWindowLayer=0, kCGWindowName="Personal")]
        state.step = state.loading.pop(0) if state.loading else None
        for pid, window in state.previews.items():
            title, dialogs, _ = state.step or (window.title, state.dialogs.get(pid, []), None)
            rows.append(dict(kCGWindowOwnerPID=pid, kCGWindowLayer=0, kCGWindowName=title))
            rows += [dict(kCGWindowOwnerPID=pid, kCGWindowLayer=8, kCGWindowName=name) for name in dialogs]
        return rows

    def inspect(pid):
        assert pid != 100  # never look into the personal window
        seen = state.previews[pid]
        if isinstance(seen, Exception):
            raise seen
        override = state.step and state.step[2]
        if isinstance(override, Exception):
            raise override
        return replace(seen, **(override or {"blocked": seen.blocked or bool(state.dialogs.get(pid))}))

    def quit_app(pid):
        assert pid != 100
        state.quits.append(pid)
        if pid not in state.refuses:
            state.windows[:] = [(p, f) for p, f in state.windows if p != pid]
            del state.previews[pid]
        return True

    def pause():
        state.now += .25

    state.step = None
    monkeypatch.setattr(session, "time", clock)
    monkeypatch.setattr(session, "_root", lambda path: root)
    monkeypatch.setattr(session, "_birth", state.births.__getitem__)
    monkeypatch.setattr(session, "_gone", lambda pid: pid not in dict(state.windows))
    monkeypatch.setattr(session, "_pause", pause)
    monkeypatch.setattr(session, "_launch", launch)
    monkeypatch.setattr(session, "_visible", visible)
    monkeypatch.setattr(session, "_inspect", inspect)
    monkeypatch.setattr(session, "_quit", quit_app)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: list(state.windows))
    monkeypatch.setattr(slicer, "_reuses_one_window", lambda: state.single)
    state.open = open_review
    return state


def frames(n, title, dialogs=(), inspection=None):
    return [(title, list(dialogs), inspection)] * n


def test_a_title_during_loading_is_not_a_finished_document(mac):
    """January 2027: Studio showed the file name while its Loading window was still open. One early look refused it."""
    name = "ABCDEF-Knob.gcode"
    mac.loading = (frames(4, "Untitled") + frames(20, name, [LOADING], {"blocked": True})
                   + frames(3, name, [], ControlError("Studio didn't respond to the window check in time."))
                   + frames(1, name, [], {"window_id": None}))
    status, detail = mac.open()
    assert (status, mac.loading) == ("opened", []), detail
    assert len(mac.launches) == 1 and mac.now - 1000 > 28 * .25
    session.verify_copy(mac.sources[0], 200, session.ws.digest(mac.sources[0]), inspect=True)


def test_a_slow_file_gets_time_but_not_forever(mac):
    mac.loading = frames(1000, "ABCDEF-Knob.gcode", [LOADING], {"blocked": True})
    status, detail = mac.open()
    assert status == "blocked" and "90 seconds" in detail and "covers the preview" in detail
    assert mac.now - 1000 == pytest.approx(session.LOAD_SECONDS, abs=1)


@pytest.mark.parametrize("title", ["Untitled", "ABCDEF-Knob.gcode"])
def test_a_question_is_named_quickly_and_left_to_the_user(mac, title):
    """Studio asks about custom profiles before it shows the file. This used to run into a two-minute timeout."""
    mac.loading = frames(1000, title, ["Customized Preset"], {"blocked": True})
    status, detail = mac.open()
    assert status == "needs_answer" and "Customized Preset" in detail and "filament" in detail
    assert mac.now - 1000 < 10 and not mac.quits
    # The same file again would only ask again. Nothing new opens until the question is answered.
    mac.loading, mac.dialogs = [], {200: ["Customized Preset"]}
    assert mac.open("GHJKLM")[0] == "needs_answer" and len(mac.launches) == 1
    # Once answered, the same copy can be resumed.
    mac.dialogs = {}
    assert session.resume_candidates(mac.sources[0]) == [(200, str(mac.sources[0]))]


def test_a_dialog_that_closes_by_itself_is_no_question(mac):
    name = "ABCDEF-Knob.gcode"
    mac.loading = frames(8, name, ["Checking"], {"blocked": True}) + frames(8, name, ["Preparing"], {"blocked": True})
    assert mac.open()[0] == "opened"


def test_configuration_update_keeps_its_own_review(mac):
    mac.loading = frames(50, "Untitled", ["Configuration update"])
    with pytest.raises(studio_ui.PresetQuestion) as asked:
        mac.open()
    assert asked.value.pid == 200


def test_each_preview_replaces_the_last_unchanged_slice(mac):
    for code in ("ABCDEF", "GHJKLM", "STUVWX"):
        status, detail = mac.open(code)
        assert status == "opened" and "still open" not in detail
    assert mac.quits == [200, 201] and mac.windows == [(100, None), (202, str(mac.launches[2]))]
    assert [path.exists() for path in mac.launches] == [False, False, True]
    assert [source.read_bytes() for source in mac.sources] == [b"ABCDEF", b"GHJKLM", b"STUVWX"]


def test_projects_in_one_workspace_share_one_preview(mac, monkeypatch, tmp_path):
    # Exercise the actual workspace key in a private test home.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(session, "_root", mac.real_root)
    assert mac.open()[0] == "opened"
    first, = mac.launches
    assert first.is_relative_to(tmp_path / "Library") and first.read_bytes() == b"ABCDEF"
    assert mac.open("GHJKLM", project="Another")[0] == "opened"
    assert mac.quits == [200] and not first.exists() and mac.launches[1].read_bytes() == b"GHJKLM"
    assert session.resume_candidates(mac.sources[0]) == [(201, str(mac.sources[1]))]


def left_open(mac, pid=200):
    """The old window and its file are untouched, and the new preview works anyway."""
    status, detail = mac.open("GHJKLM")
    assert status == "opened" and "earlier preview is still open" in detail
    assert pid in dict(mac.windows) and len(mac.launches) == 2
    session.verify_copy(mac.sources[-1], 201, session.ws.digest(mac.sources[-1]), inspect=True)
    assert mac.launches[0].exists() and (100, None) in mac.windows


def test_an_editable_copy_is_never_closed(mac):
    assert mac.open(suffix=".3mf")[0] == "opened"
    left_open(mac)
    assert not mac.quits


@pytest.mark.parametrize("case", ["modified", "blocked", "window_id", "title", "document", "frozen", "pid"])
def test_an_earlier_preview_in_any_state_cannot_stop_a_new_one(mac, monkeypatch, case):
    assert mac.open()[0] == "opened"
    if case == "pid":  # another process has the same PID and arguments
        mac.births[200] += 1
    elif case == "frozen":
        mac.previews[200] = ControlError("Studio didn't respond to the window check in time.")
        monkeypatch.setattr(session, "_dialogs", lambda pid, rows=None: [])
        window = studio_window.StudioWindow("GHJKLM-Knob.gcode", False, False, None, 301)
        monkeypatch.setattr(session, "_wait", lambda pid, path: window)
    else:
        changes = dict(modified=True, blocked=True, window_id=999, title="Personal", document=mac.sources[0])
        mac.previews[200] = replace(mac.previews[200], **{case: changes[case]})
    left_open(mac)
    assert not mac.quits


def test_a_window_that_stays_open_keeps_its_file_until_it_closes(mac):
    assert mac.open()[0] == "opened"
    mac.refuses.add(200)
    left_open(mac)
    assert mac.quits == [200]
    assert mac.open("STUVWX")[0] == "opened" and mac.quits == [200, 201]  # asked once only
    assert mac.launches[0].exists()
    mac.windows[:] = [row for row in mac.windows if row[0] != 200]
    del mac.previews[200]
    assert mac.open("YZABCD")[0] == "opened" and not mac.launches[0].exists()


def test_work_saved_into_an_old_preview_is_kept(mac):
    assert mac.open(suffix=".3mf")[0] == "opened"
    mac.launches[0].write_bytes(b"saved by the user in Studio")
    left_open(mac)
    mac.windows[:] = [row for row in mac.windows if row[0] != 200]
    del mac.previews[200]
    assert mac.open("STUVWX")[0] == "opened"
    assert mac.launches[0].read_bytes() == b"saved by the user in Studio"


def test_a_file_that_finished_late_is_replaced(mac):
    mac.loading = frames(1000, "ABCDEF-Knob.gcode", [LOADING], {"blocked": True})
    assert mac.open()[0] == "blocked"
    mac.loading = []
    assert mac.open("GHJKLM")[0] == "opened" and mac.quits == [200]


def test_an_older_process_cannot_be_claimed_by_matching_its_argument(mac, monkeypatch):
    monkeypatch.setattr(session, "_birth", lambda pid: mac.birth - 120)
    assert mac.open()[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.quits


@pytest.mark.parametrize("case", ["tamper", "symlink", "linked_folder"])
def test_changed_staging_file_blocks_send_and_cleanup(mac, tmp_path, case):
    assert mac.open()[0] == "opened"
    staged, = mac.launches
    source, = mac.sources
    digest = session.ws.digest(source)
    session.verify_copy(source, 200, digest)
    if case == "tamper":
        staged.write_bytes(b"edited")
    elif case == "symlink":
        staged.unlink()
        staged.symlink_to(source)  # Same bytes, different file.
    else:
        moved = tmp_path / "moved"
        staged.parent.rename(moved)
        staged.parent.symlink_to(moved, target_is_directory=True)
    with pytest.raises(ControlError):
        session.verify_copy(source, 200, digest)
    left_open(mac)
    assert not mac.quits and source.read_bytes() == b"ABCDEF" and staged.exists()


def test_single_instance_mode_preserves_the_personal_window(mac):
    mac.single = True
    assert mac.open()[0] == "blocked"
    assert mac.windows == [(100, None)] and not mac.launches


def test_single_instance_mode_can_replace_its_own_preview(mac):
    mac.single = True
    mac.windows.clear()
    assert mac.open()[0] == "opened"
    assert mac.open("GHJKLM")[0] == "opened" and mac.quits == [200]
    mac.refuses.add(201)
    status, detail = mac.open("STUVWX")
    assert status == "blocked" and "one instance" in detail and len(mac.launches) == 2


def test_studio_launch_failure_does_not_retry(mac):
    mac.windows.clear()
    mac.launch_as = OSError("could not start Studio")
    assert mac.open()[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.windows


def test_an_unconfirmed_launch_only_holds_back_the_next_one_briefly(mac):
    mac.launch_as = None
    assert mac.open()[0] == "blocked"
    status, detail = mac.open("GHJKLM")
    assert status == "blocked" and "90 seconds" in detail and len(mac.launches) == 1
    mac.launch_as, mac.now = "{file}", mac.now + 90  # a personal window is still open and must not matter
    assert mac.open("STUVWX")[0] == "opened" and len(mac.launches) == 2


def test_studio_exits_at_startup_and_immediate_retry_does_not_launch_again(mac, monkeypatch):
    """A failed launch must never be interpreted as permission to retry in another window."""
    gone = iter([False, True])
    monkeypatch.setattr(session, "_gone", lambda pid: next(gone, True))
    mac.loading = frames(10, "Untitled")
    assert mac.open()[0] == "blocked"
    mac.windows[:] = [(100, None)]
    decision, message = mac.open("GHJKLM")
    assert decision == "blocked" and "90 seconds" in message
    assert len(mac.launches) == 1 and not mac.quits


def test_a_file_from_an_older_release_is_picked_up(mac):
    """0.3.6 loaded later files into the first process, so its launch file differs from its document."""
    assert mac.open()[0] == "opened"
    root = mac.launches[0].parents[1]
    state = json.loads((root / "window.json").read_text())
    del state["left"]
    state["current"] = session._stage(root, mac.sources[0])
    (root / "window.json").write_text(json.dumps(state))
    assert mac.open("GHJKLM")[0] == "opened" and mac.quits == [200]


def test_every_outcome_reaches_the_log(mac, monkeypatch):
    lines = []
    monkeypatch.setattr(session._log, "log", lambda level, text, *args: lines.append(text % args))
    mac.open()
    mac.loading = frames(1000, "Untitled")
    mac.open("GHJKLM")
    assert "result=opened" in lines[0]
    assert "result=blocked" in lines[1] and "never showed the file name" in lines[1] and "elapsed=90" in lines[1]


# ---------------------------------------------------------------- with real Studio
def slice_only(sliced, out, *, extra=None):
    """What Studio's "export plate sliced file" leaves: the slice and its settings, no model."""
    with zipfile.ZipFile(sliced) as z, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as o:
        for n in z.namelist():
            data = z.read(n)
            if n.startswith("3D/Objects"):
                continue
            if n == mf.MODEL:
                root = ET.fromstring(data)
                for tag in ("resources", "build"):
                    node = root.find(mf.C + tag)
                    for child in list(node):
                        node.remove(child)
                data = ET.tostring(root)
            elif n == mf.PROJECT_SETTINGS:
                settings = json.loads(data)
                settings.pop("different_settings_to_system", None)
                data = json.dumps(settings)
            o.writestr(n, data)
        for n, data in (extra or {}).items():
            o.writestr(n, data)
    return out


def test_settings_of_a_slice_only_file_can_be_reused(studio, models, tmp_path, monkeypatch):
    create(studio, models)
    studio.set_settings("Check", {"wall_loops": 4, "flush_into_infill": 1, "flush_multiplier": 0.7, "curr_bed_type": "High Temp Plate"})
    studio.set_settings("Check", {"nozzle_temperature": 238}, filament=2)
    first = studio.slice("Check")
    only = slice_only(first["file"], tmp_path / "only.gcode.3mf", extra={mf.LAYER_EVENTS: events(PAUSE, CUSTOM)})
    with pytest.raises(studio.ToolError, match="only a finished slice"):
        studio.import_project(str(only), "No")
    monkeypatch.setattr(studio, "_status", lambda: {**idle_status(), "ams": []})
    seen = studio.inspect_sliced_file(str(only))
    assert "settings_from" in seen["to_edit"] and seen["slice"]["filament_grams"] == first["plates"][0]["filament_grams"]
    assert any("outside this connector" in n for n in seen["check"]["notes"]) and not seen["check"]["ready"]
    assert studio.preview_sliced_file(str(only)).data[:4] == b"\x89PNG"
    opened = []
    monkeypatch.setattr(studio.slicer, "open_in_studio", lambda path: opened.append(path) or ("opened", ""))
    assert studio.open_sliced_file(str(only))["status"] == "opened"
    assert opened[0].name.endswith("-only.gcode.3mf") and opened[0].read_bytes() == only.read_bytes()

    out = studio.new_project("Again", [str(models / "base.stl")], settings_from=str(only))
    assert {"wall_loops", "flush_into_infill", "flush_multiplier", "nozzle_temperature (filament 2)"} <= set(out["settings_taken_over"])
    assert [e["event"] for e in out["layer_events"]] == ["pause"] and any("custom G-code was not" in n for n in out["notes"])
    a, b = studio._load("Check").settings, studio._load("Again").settings
    assert [k for k in a if a[k] != b.get(k) and k != "different_settings_to_system"] == []
    other = studio.new_project("Finer", [str(models / "base.stl")], settings_from=str(only), process="0.16mm Standard")
    assert set(other["settings_taken_over"]) == set(out["settings_taken_over"])  # not the 0.20 mm preset's own values


def test_approved_commands_reach_the_toolpath_line_by_line(studio, models, tmp_path, monkeypatch):
    monkeypatch.setattr(confirm, "on_this_mac", lambda *_: confirm.ALLOWED)
    create(studio, models, n=1)
    source = tmp_path / "hot.3mf"
    source.write_bytes((studio._pdir("Check") / "project.3mf").read_bytes())
    add(source, **{mf.LAYER_EVENTS: events({"top_z": "4", "type": "4", "extra": "M106 P2 S99\nM104 S221 ; warmer"})})
    text = studio.import_project(str(source), "Hot")["custom_gcode"][0]["approve_with"]
    studio.import_project(str(source), "Hot", approve_custom_gcode=[text])
    studio.auto_arrange("Hot")
    studio.change_presets("Hot", process="0.16mm Standard")
    with zipfile.ZipFile(studio.slice("Hot")["file"]) as z:
        toolpath = z.read("Metadata/plate_1.gcode").decode()
    assert len(re.findall(r"^M106 P2 S99\nM104 S221$", toolpath, re.M)) == 1 and "warmer" not in toolpath
