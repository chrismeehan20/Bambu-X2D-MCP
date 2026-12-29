"""Decoding the X2D's status report (no printer or Studio needed)."""
from bambu_mcp import printer as prn


def test_nozzles_are_named_and_unpacked(report):
    n = prn.summarize(report())["nozzles"]
    assert list(n) == ["main", "auxiliary"]
    assert (n["main"]["temp_c"], n["main"]["target_c"]) == (180, 210)
    assert (n["auxiliary"]["temp_c"], n["auxiliary"]["target_c"]) == (220, 220)
    assert n["auxiliary"]["active"] and not n["main"]["active"]
    assert n["main"]["loaded_from"] == "AMS HT-A" and n["auxiliary"]["loaded_from"] == "AMS A3"
    assert n["main"]["diameter_mm"] == 0.4 and n["main"]["material"] == "hardened steel"


def test_bed_chamber_ams(report):
    s = prn.summarize(report())
    assert (s["bed_temp_c"], s["bed_target_c"], s["chamber_temp_c"]) == (55, 55, 35)
    a, ht = s["ams"]
    assert (a["unit"], a["kind"], a["humidity_percent"], a["feeds_nozzle"]) == ("A", "AMS 2 Pro", 40, "either")
    assert (ht["unit"], ht["kind"]) == ("HT-A", "AMS HT")
    assert a["trays"][0] == {"slot": "A1", "empty": True}
    assert a["trays"][1]["filament_id"] == "GFA00" and a["trays"][1]["remaining_grams"] == 1000
    assert s["firmware"]["printer"] == "01.02.00.00"


def test_ams_tied_to_one_nozzle(report):
    for info, want in (("11000103", "main"), ("11000003", "auxiliary")):
        r = report()
        r["print"]["ams"]["ams"][0]["info"] = info
        assert prn.summarize(r)["ams"][0]["feeds_nozzle"] == want


def test_external_spool_belongs_to_the_right_nozzle(report):
    r = report()
    r["print"]["vir_slot"][1].update(tray_type="TPU", tray_color="000000FF")  # id 255
    assert list(prn.summarize(r)["external_spools"]) == ["auxiliary"]


def test_stage_only_while_printing(report):
    assert prn.summarize(report())["stage"] == "printing"
    assert prn.summarize(report(gcode_state="FINISH"))["stage"] is None


def test_error_codes(report):
    e = prn.summarize(report(print_error=0x03008008, hms=[{"attr": 0x05000500, "code": 0x00010007}]))["errors"]
    assert e["print_error"]["code"] == "0300-8008"
    assert e["hms"][0]["code"] == "0500-0500-0001-0007"


def test_camera_switch(report):
    r = report()
    assert prn.summarize(r)["camera_on_network"] is True
    r["print"]["ipcam"]["rtsp_url"] = "disable"
    assert prn.summarize(r)["camera_on_network"] is False


def test_partial_updates_are_not_taken_for_a_full_report(report):
    assert not prn._complete({"gcode_state": "RUNNING", "mc_percent": 5})
    assert prn._complete(report()["print"])
    assert prn.missing_fields(report()["print"]) == []


def test_the_printer_gets_only_these_commands():
    """Everything this package can ever send. Reading and controlling are in separate modules."""
    import re
    from pathlib import Path
    folder = Path(prn.__file__).parent
    text = {p.name: p.read_text() for p in folder.glob("*.py")}
    assert re.findall(r'"command": "([^"]+)"', text["printer.py"]) == ["pushall", "get_version"]
    assert set(re.findall(r'"command": \{?"([^"]+)"', text["control.py"])) == {
        "pause", "print_speed", "ledctrl", "set_fan", "set_airduct", "set_nozzle_temp", "set_bed_temp", "set_ctt",
        "ams_change_filament", "project_file"}
    assert {name for name, src in text.items() if ".publish(" in src} == {"printer.py", "control.py"}
    everything = "\n".join(text.values())
    for word in ("gcode_line", "upgrade", "urllib.request", "api.bambulab.com", "xcam_control", "calibration"):
        assert f'"{word}"' not in everything
