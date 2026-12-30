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
from bambu_mcp import slicer, studio_session as session, studio_window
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
@pytest.fixture
def mac(monkeypatch, tmp_path):
    """Keep a personal window open while process arguments and visible preview titles evolve independently."""
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    state = SimpleNamespace(windows=[(100, None)], previews={}, launches=[], loads=[], single=False,
                            launch_as="{file}", load_answer=None, birth=time.time(), sources=[],
                            closes=[], confirm_close=None, real_root=session._root)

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
        state.windows.append((pid, state.launch_as and state.launch_as.format(file=path)))

    def wait(pid, path):
        assert pid != 100
        window = studio_window.StudioWindow(path.stem, False, False, None, 100 + pid)
        state.previews[pid] = window
        return window

    def load(pid, path, expected_title):
        assert pid != 100 and expected_title == state.previews[pid].title
        state.loads.append((pid, path, expected_title))
        return state.load_answer or "loaded:" + path.stem

    def close(pid, expected):
        if state.confirm_close is None:
            pytest.fail("unexpected window close")
        assert pid != 100 and expected == state.previews[pid]
        state.closes.append(pid)
        if state.confirm_close:
            state.windows[:] = [(p, f) for p, f in state.windows if p != pid]
            del state.previews[pid]

    monkeypatch.setattr(session, "_root", lambda path: root)
    monkeypatch.setattr(session, "_birth", lambda pid: state.birth)
    monkeypatch.setattr(session, "_gone", lambda pid: pid not in dict(state.windows))
    monkeypatch.setattr(session, "_pause", lambda: None)
    monkeypatch.setattr(session, "_launch", launch)
    monkeypatch.setattr(session, "_wait", wait)
    monkeypatch.setattr(session, "_inspect", lambda pid: state.previews[pid])
    monkeypatch.setattr(session, "_load", load)
    monkeypatch.setattr(studio_window, "close_window", close)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: list(state.windows))
    monkeypatch.setattr(slicer, "_reuses_one_window", lambda: state.single)
    state.open = open_review
    return state


def test_only_the_connector_window_is_reused(mac):
    assert mac.open()[0] == "opened"
    assert mac.windows == [(100, None), (200, str(mac.launches[0]))] and not mac.loads
    # Opening another review changes the title, but the OS still reports the original launch argument.
    assert mac.open("GHJKLM")[0] == "loaded"
    assert mac.open("STUVWX")[0] == "loaded"
    assert len(mac.launches) == 1 and mac.windows[0] == (100, None)
    assert [(pid, title) for pid, _, title in mac.loads] == [
        (200, mac.launches[0].stem), (200, mac.loads[0][1].stem)]


def test_projects_in_one_workspace_share_one_preview(mac, monkeypatch, tmp_path):
    # Exercise the actual workspace key in a private test home.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(session, "_root", mac.real_root)
    assert mac.open()[0] == "opened"
    first, = mac.launches
    assert first.is_relative_to(tmp_path / "Library") and first.read_bytes() == b"ABCDEF"
    assert mac.open("GHJKLM", project="Another")[0] == "loaded"
    assert len(mac.launches) == 1 and mac.loads[0][0] == 200 and not mac.closes
    assert session.resume_candidates(mac.sources[0]) == [(200, str(mac.sources[1]))]
    assert not first.exists() and mac.loads[0][1].read_bytes() == b"GHJKLM"
    assert [source.read_bytes() for source in mac.sources] == [b"ABCDEF", b"GHJKLM"]


DISABLED_MENU = "blocked:The Open Project menu is disabled"


def test_disabled_menu_replaces_only_the_verified_slice_preview(mac):
    assert mac.open()[0] == "opened"
    mac.load_answer = DISABLED_MENU
    mac.confirm_close = True
    assert mac.open("GHJKLM")[0] == "opened"
    assert mac.closes == [200] and len(mac.launches) == 2
    assert mac.windows == [(100, None), (201, str(mac.launches[1]))]
    assert not mac.launches[0].exists() and mac.launches[1].read_bytes() == b"GHJKLM"
    assert mac.sources[0].read_bytes() == b"ABCDEF"


@pytest.mark.parametrize("case", ["editable", "single", "uncertain"])
def test_disabled_menu_leaves_unverified_or_unreplaceable_previews_alone(mac, case):
    assert mac.open(suffix=".3mf" if case == "editable" else ".gcode.3mf")[0] == "opened"
    mac.single = case == "single"
    mac.load_answer = "error:The Open Project menu is disabled" if case == "uncertain" else DISABLED_MENU
    assert mac.open("GHJKLM")[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.closes and mac.launches[0].is_file()


def test_unconfirmed_close_prevents_replacement_and_duplicate_close(mac):
    assert mac.open()[0] == "opened"
    mac.load_answer = DISABLED_MENU
    mac.confirm_close = False
    assert mac.open("GHJKLM")[0] == "blocked"
    assert mac.open("STUVWX")[0] == "blocked"
    assert mac.closes == [200] and len(mac.launches) == len(mac.loads) == 1
    assert mac.windows == [(100, None), (200, str(mac.launches[0]))]


def test_missing_process_listing_alone_does_not_confirm_a_close(mac, monkeypatch):
    assert mac.open()[0] == "opened"
    mac.load_answer = DISABLED_MENU
    mac.confirm_close = True
    monkeypatch.setattr(session, "_gone", lambda pid: False)
    assert mac.open("GHJKLM")[0] == "blocked"
    assert mac.open("STUVWX")[0] == "blocked"
    assert mac.closes == [200] and len(mac.launches) == 1 and mac.launches[0].exists()


def test_an_older_process_cannot_be_claimed_by_matching_its_argument(mac):
    mac.birth -= 120
    assert mac.open()[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.loads and not mac.previews


def test_process_identity_is_rechecked_before_cleanup(mac, monkeypatch):
    assert mac.open()[0] == "opened"

    def load(pid, path, expected_title):
        mac.birth += 1
        return DISABLED_MENU

    monkeypatch.setattr(session, "_load", load)
    assert mac.open("GHJKLM")[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.closes and mac.launches[0].is_file()


@pytest.mark.parametrize("case", ["modified", "blocked", "window_id", "title", "document", "pid", "argument"])
def test_changed_identity_prevents_loading_or_closing(mac, case):
    assert mac.open()[0] == "opened"
    if case == "pid":
        mac.birth += 1  # Another process has recycled the original PID and arguments.
    elif case == "argument":
        mac.windows[1] = (200, "/personal.3mf")
    else:
        changes = dict(modified=True, blocked=True, window_id=999, title="Personal", document=mac.sources[0])
        mac.previews[200] = replace(mac.previews[200], **{case: changes[case]})
    mac.load_answer = DISABLED_MENU
    assert mac.open("GHJKLM")[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.loads and not mac.closes


@pytest.mark.parametrize("case", ["tamper", "symlink", "linked_folder"])
def test_changed_staging_file_blocks_send_reuse_and_cleanup(mac, tmp_path, case):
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
    mac.load_answer = DISABLED_MENU
    assert mac.open("GHJKLM")[0] == "blocked"
    assert not mac.loads and not mac.closes and len(mac.launches) == 1
    assert source.read_bytes() == b"ABCDEF" and staged.exists()


@pytest.mark.parametrize("answer", ["blocked:The project open in Studio has unsaved changes", "blocked:Studio is asking about Update",
                                    "error: the Open dialog never appeared", "error: macOS denied access", "surprise"])
def test_failed_load_does_not_open_another_window(mac, answer):
    assert mac.open()[0] == "opened"
    mac.load_answer = answer
    assert mac.open("GHJKLM")[0] == "blocked"
    assert len(mac.launches) == len(mac.loads) == 1 and len(mac.windows) == 2


def test_single_instance_mode_preserves_the_personal_window(mac):
    mac.single = True
    assert mac.open()[0] == "blocked"
    assert mac.windows == [(100, None)] and not mac.launches and not mac.loads


def test_studio_launch_failure_does_not_retry(mac):
    mac.windows.clear()
    mac.launch_as = OSError("could not start Studio")
    assert mac.open()[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.windows and not mac.loads


def test_retry_after_an_unconfirmed_open_waits_for_the_original_preview(mac):
    mac.launch_as = None
    assert mac.open()[0] == "blocked"
    assert mac.open("GHJKLM")[0] == "blocked"
    assert len(mac.launches) == 1 and not mac.loads


def test_unconfirmed_load_requires_the_new_title_before_reuse(mac):
    assert mac.open()[0] == "opened"
    mac.load_answer = "error: timed out"
    assert mac.open("GHJKLM")[0] == "blocked"
    mac.load_answer = None
    assert mac.open("STUVWX")[0] == "blocked"
    assert len(mac.loads) == len(mac.launches) == 1
    # The delayed request finally completes in exactly the original window.
    delayed = mac.loads[0][1]
    mac.previews[200] = replace(mac.previews[200], title=delayed.stem)
    assert mac.open("YZABCD")[0] == "loaded"
    assert len(mac.loads) == 2 and mac.loads[1][2] == delayed.stem
    assert len(mac.launches) == 1 and not mac.closes


def test_a_question_about_the_file_is_left_to_the_user(mac):
    assert mac.open()[0] == "opened"
    mac.load_answer = "needs_answer:Save changes?"
    status, detail = mac.open("GHJKLM")
    assert status == "needs_answer" and "Save changes?" in detail
    assert len(mac.launches) == len(mac.loads) == 1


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


def test_studio_exits_at_startup_and_immediate_retry_does_not_launch_again(mac, monkeypatch):
    """A failed launch must never be interpreted as permission to retry in another window."""
    def exited(pid, target):
        mac.windows[:] = [row for row in mac.windows if row[0] != pid]
        raise ControlError("Studio exited during startup.")

    monkeypatch.setattr(session, "_wait", exited)
    assert mac.open()[0] == "blocked"
    decision, message = mac.open("GHJKLM")
    assert decision == "blocked" and "90 seconds" in message
    assert len(mac.launches) == 1 and mac.windows == [(100, None)] and not mac.loads and not mac.closes


def test_wait_for_title_before_accessibility(monkeypatch, tmp_path):
    target = tmp_path / "ABCDEF-Knob.gcode.3mf"
    calls = []
    rows = iter([[], [{"kCGWindowOwnerPID": 7, "kCGWindowName": "Untitled"},
                      {"kCGWindowOwnerPID": 9, "kCGWindowName": target.name}],
                 [{"kCGWindowOwnerPID": 7, "kCGWindowName": target.stem}]])
    monkeypatch.setattr(session, "_visible", lambda: next(rows))
    monkeypatch.setattr(session, "_gone", lambda pid: False)
    monkeypatch.setattr(session, "_pause", lambda: calls.append("pause"))
    monkeypatch.setattr(session, "_inspect", lambda pid: calls.append(pid))
    session._wait(7, target)
    assert calls == ["pause", "pause", 7]


def test_crash_while_waiting_stops_before_ax(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_gone", lambda pid: True)
    monkeypatch.setattr(session, "_visible", lambda: pytest.fail("unexpected read"))
    monkeypatch.setattr(session, "_inspect", lambda pid: pytest.fail("unexpected AX read"))
    with pytest.raises(ControlError, match="exited during startup"):
        session._wait(7, tmp_path / "ABCDEF-Knob.gcode.3mf")


def test_visible_preset_question_is_routed_to_its_own_pid(monkeypatch, tmp_path):
    monkeypatch.setattr(session, "_gone", lambda pid: False)
    monkeypatch.setattr(session, "_visible", lambda: [{"kCGWindowOwnerPID": 12,
                                                     "kCGWindowName": session.studio_ui.PRESET_TITLE}])
    with pytest.raises(session.studio_ui.PresetQuestion) as exc:
        session._wait(12, tmp_path / "ABCDEF-Knob.gcode.3mf")
    assert exc.value.pid == 12
