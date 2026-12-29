"""Custom G-code approval, files that hold only a finished slice, and handing files to Studio. The Mac's `open` and
`osascript` are stand-ins; the last part uses real Studio on the command line."""
import json
import re
import subprocess
import zipfile
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

from bambu_mcp import confirm
from bambu_mcp import layer_gcode as lg
from bambu_mcp import slicer
from bambu_mcp import threemf as mf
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
    """One Studio window is open. `answer` is what the script reports; `opens` says which requests start another one."""
    state = SimpleNamespace(answer="loaded:x", front="0", opens=[["-a"]], windows=[(100, None)], calls=[], single=False)

    def run(cmd, **kw):
        state.calls.append(cmd[:-2] if cmd[0] == "open" and cmd[1] != "-R" else cmd[:2])
        if cmd[0] == "open" and cmd[1] != "-R":
            if cmd[1:-2] in state.opens:
                state.windows.append((200 + len(state.windows), cmd[-1]))
            return SimpleNamespace(returncode=0)
        if cmd[0] == "osascript":
            if state.front is None and cmd[1] == "-e":
                raise subprocess.TimeoutExpired(cmd, 10)
            return SimpleNamespace(returncode=0, stdout=state.front if cmd[1] == "-e" else state.answer, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(slicer.subprocess, "run", run)
    monkeypatch.setattr(slicer.time, "sleep", lambda _: None)
    monkeypatch.setattr(slicer, "studio_gui_instances", lambda: list(state.windows))
    monkeypatch.setattr(slicer, "_reuses_one_window", lambda: state.single)
    state.open = lambda: slicer.open_in_studio(tmp_path / "Knob.gcode.3mf")
    return state


def test_the_open_window_is_reused_when_possible(mac):
    assert mac.open() == ("loaded", "x") and len(mac.windows) == 1


@pytest.mark.parametrize("answer", ["blocked:The project open in Studio has unsaved changes", "blocked:Studio is asking about Update",
                                    "error: the Open dialog never appeared", "surprise"])
def test_otherwise_the_file_gets_a_second_window(mac, answer):
    mac.answer = answer
    status, why = mac.open()
    assert status == "second_window" and len(mac.windows) == 2 and ["open", "-R"] not in mac.calls
    assert not why.startswith(("error", " "))


def test_a_permission_prompt_does_not_stop_it(mac):
    mac.front = None
    status, why = mac.open()
    assert status == "second_window" and "macOS is asking" in why


def test_the_last_resorts(mac):
    mac.answer, mac.opens = "error: x", [["-n", "-a"]]
    assert mac.open()[0] == "second_window"
    mac.opens, mac.windows = [], [(100, None)]
    assert mac.open()[0] == "revealed"
    mac.single = True  # Studio's own preference: everything goes to the one window, and nothing shows whether it did
    assert mac.open()[0] == "requested"


def test_studio_that_cannot_start_shows_the_file(mac, monkeypatch):
    mac.windows, real = [], slicer.subprocess.run

    def run(cmd, **kw):
        if cmd[:2] == ["open", "-a"]:
            raise subprocess.CalledProcessError(1, cmd)
        return real(cmd, **kw)

    monkeypatch.setattr(slicer.subprocess, "run", run)
    assert mac.open()[0] == "revealed" and ["open", "-R"] in mac.calls


def test_a_question_about_the_file_is_left_to_the_user(mac):
    mac.answer = "needs_answer:Save changes?"
    assert mac.open() == ("needs_answer", "Save changes?") and len(mac.windows) == 1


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
