"""Wrapper around Bambu Studio's command-line mode.

Each run happens in its own temporary folder (the CLI writes result.json into its working
directory), and only ever reads/writes files we pass it. A second headless process does not
touch the Bambu Studio window you have open, or its saved settings.
"""
from __future__ import annotations

import functools
import io
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from . import mac_permissions, toolpath
from .debuglog import log as log_mod, setup as _log_setup

_log_setup()

STUDIO_BUNDLE_ID = "com.bambulab.bambu-studio"
_DEFAULT_APP = Path(os.environ.get("BAMBU_STUDIO_APP") or "/Applications/BambuStudio.app")
# The command-line flags this server relies on. A Studio update that renames one is caught by health_check
# (and by run_cli's error) instead of failing mysteriously mid-slice.
REQUIRED_CLI_FLAGS = ("--slice", "--export-3mf", "--load-settings", "--load-filaments", "--arrange", "--orient", "--filament-colour")


def find_studio_app() -> Path:
    """Bambu Studio's .app: the standard location, else wherever Spotlight finds its bundle id (e.g. if it
    was installed in ~/Applications or renamed)."""
    if _DEFAULT_APP.exists():
        return _DEFAULT_APP
    try:
        r = subprocess.run(["mdfind", f"kMDItemCFBundleIdentifier == '{STUDIO_BUNDLE_ID}'"],
                           capture_output=True, text=True, timeout=10)
        for line in r.stdout.splitlines():
            if line.endswith(".app") and Path(line, "Contents/MacOS/BambuStudio").exists():
                return Path(line)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return _DEFAULT_APP


STUDIO_APP = find_studio_app()
BAMBU = STUDIO_APP / "Contents/MacOS/BambuStudio"


def studio_version() -> str | None:
    """Installed Bambu Studio version, e.g. "02.09.02.62" (a plist read: milliseconds)."""
    import plistlib
    try:
        with open(STUDIO_APP / "Contents/Info.plist", "rb") as f:
            return plistlib.load(f).get("CFBundleShortVersionString")
    except OSError:
        return None


def missing_cli_flags() -> list[str]:
    """Required CLI flags that this Studio's --help no longer lists (empty = all present)."""
    # Run in a scratch folder: the CLI writes a result.json into its working directory.
    with tempfile.TemporaryDirectory(prefix="bambu_mcp_") as tmp:
        r = subprocess.run([str(BAMBU), "--help"], cwd=tmp, capture_output=True, text=True, timeout=30,
                           stdin=subprocess.DEVNULL, errors="replace", env={**os.environ, "CFFIXED_USER_HOME": tmp})
    if r.returncode != 0 and not (r.stdout or r.stderr):
        raise SlicerError(f"Studio failed to start (exit {r.returncode}). Check macOS permissions and open Studio once.")
    text = (r.stdout or "") + (r.stderr or "")
    return [f for f in REQUIRED_CLI_FLAGS if not re.search(rf"(^|\s){re.escape(f)}\b", text, re.M)]


class SlicerError(RuntimeError):
    pass


# Studio's own error texts that need a word of explanation on a two-nozzle printer.
_HINTS = {
    "unprintable area": "Something, often the prime tower, sits where the nozzle printing it can't reach. The X2D's "
                        "auxiliary nozzle misses the first 20.5 mm on the left and the top 5 mm of the height.",
    "cannot be mapped": "A material is assigned to a nozzle that can't reach that object or can't print it. Move the "
                        "object right, or use set_filament_nozzles to put that material on the main nozzle.",
    "empty or has no object fully inside": "At least one object is off the plate; check project_summary.",
}


def _why(code: int, result: dict, log: str) -> str:
    """The most specific reason available: Studio's summary plus any plain line it printed about it. (Its
    result.json often says only "Failed slicing the model"; the actual reason is a bare line in the output.)"""
    if code in (-11, 139, -6, 134) and sandboxed():
        return SANDBOXED
    if code in (-11, 139, -6, 134):
        return ("Studio exited unexpectedly. Check launch permissions, restore-window prompts and the input file. "
                "See the CLI log for details.")
    summary = result.get("error_string") or ""
    noise = ("run found error", "usage", "bambustudio", "setup params")
    plain = [l.strip() for l in log.splitlines()
             if l.strip() and not l.startswith("[") and not l.strip().lower().startswith(noise)]
    detail = [l for l in plain[-4:] if l not in summary]
    # Studio often puts the only actionable diagnostic in a bracketed error line.
    for line in log.splitlines():
        if "[error]" in line and "Invalid T command" not in line:
            reason = line.partition("[error]")[2].strip()
            if reason and reason not in summary and reason not in detail:
                detail.append(reason[:400])
    detail = detail[-5:]
    if not summary and not detail:
        detail = [l for l in log.splitlines() if "error" in l.lower()][-6:] or [log[-800:]]
    msg = " ".join([summary, *detail]).strip()
    for needle, hint in _HINTS.items():
        if needle in msg:
            msg += " " + hint
    return msg


# Asks macOS whether this process may reach the window server. A program of its own, because the call isn't a documented
# one: whatever goes wrong with it, the answer is then "don't know" and nothing else breaks.
_SANDBOX_PROBE = """
import ctypes, os
check = ctypes.CDLL("/usr/lib/libSystem.B.dylib").sandbox_check
check.restype, check.argtypes = ctypes.c_int, [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
inside = check(os.getpid(), None, 0)
denied = check(os.getpid(), b"mach-lookup", 2, ctypes.c_char_p(b"com.apple.windowserver.active"))
print("denied" if inside == 1 and denied == 1 else "fine")
"""
SANDBOXED = ("This connector is running inside a sandbox that keeps programs away from the screen, and Studio crashes there when it "
             "builds a project. Use the connector from the app it is added to (Claude or Codex), or run the command in Terminal. "
             "Don't start it from an assistant's own command line.")


@functools.lru_cache(maxsize=1)
def sandboxed() -> bool:
    """True only if macOS clearly says that Studio could not start its graphics from here."""
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run([sys.executable, "-I", "-c", _SANDBOX_PROBE], capture_output=True, text=True, timeout=15,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.stdout.strip() == "denied"


def run_cli(args: list[str], timeout: int | None = None) -> dict:
    if not BAMBU.exists():
        raise SlicerError(f"Bambu Studio not found at {BAMBU}")
    if "--load-settings" in args and sandboxed():  # building a project draws pictures of it; slicing one needn't
        raise SlicerError(SANDBOXED)
    with tempfile.TemporaryDirectory(prefix="bambu_mcp_") as tmp:
        limit = timeout or (900 if "--slice" in args else 180)
        try:
            p = subprocess.run([str(BAMBU), *args], cwd=tmp, capture_output=True, text=True,
                               errors="replace", timeout=limit, stdin=subprocess.DEVNULL,
                               env={**os.environ, "CFFIXED_USER_HOME": tmp})
        except subprocess.TimeoutExpired:
            raise SlicerError(f"Studio did not finish within {limit}s. Check for macOS launch or restore-window "
                              "prompts. The previous project is unchanged.") from None
        result = {}
        rj = Path(tmp) / "result.json"
        if rj.exists():
            try:
                result = json.loads(rj.read_text())
            except Exception:
                pass
        log = (p.stdout or "") + (p.stderr or "")
        if p.returncode != 0 or result.get("return_code") not in (None, 0, "0"):
            log_mod.getChild("cli").warning("args=%s rc=%s tail=%s", args, p.returncode, log[-4000:])
            raise SlicerError(f"Bambu Studio CLI failed (code {p.returncode}): {_why(p.returncode, result, log)}")
        # Keep the tail where it is useful -- the debug log -- rather than on a dict no caller reads.
        log_mod.getChild("cli").debug("args=%s rc=%s tail=%s", args[:3], p.returncode, log[-1500:])
        return result


def create_project(mesh_paths: list[Path], machine: Path, process: Path, filaments: list[Path], out: Path,
                   arrange: bool = True, orient: bool = False, colors: list[str] | None = None) -> Path:
    """Build a project from model files, or (given a .3mf) re-target an existing one to other presets.
    `colors` matters beyond looks: Studio works out how much to purge between filaments from them, and without
    one per filament it leaves the purge table blank and crashes on multi-material plates."""
    args = ["--load-settings", f"{machine};{process}", "--load-filaments", ";".join(str(f) for f in filaments)]
    if colors:
        args += ["--filament-colour", ";".join(colors)]
    if arrange:
        args += ["--arrange", "1"]
    if orient:
        args += ["--orient", "1"]
    args += ["--export-3mf", str(out), *[str(m) for m in mesh_paths]]
    run_cli(args)
    return out


def generate_settings(machine: Path, process: Path, filaments: list[Path], colors: list[str]) -> dict:
    """Let Studio generate all vectors and purge tables for exactly these materials.

    Loading the old project into the CLI carries its previous slot count forward.
    A tiny temporary tetrahedron lets Studio start with a clean configuration.
    Only the resulting JSON settings are used. No mesh or metadata is imported.
    """
    from .threemf import Project
    with tempfile.TemporaryDirectory(prefix="bambu_presets_") as folder:
        model = Path(folder) / "settings.obj"
        model.write_text("v 0 0 0\nv 5 0 0\nv 0 5 0\nv 0 0 5\nf 1 3 2\nf 1 2 4\nf 2 3 4\nf 1 4 3\n")
        tmp = Path(folder) / "settings.3mf"
        create_project([model], machine, process, filaments, tmp, arrange=False, colors=colors)
        return Project(tmp).settings


def transform_project(project: Path, out: Path, arrange: bool = False, orient: bool = False) -> Path:
    args = []
    if arrange:
        args += ["--arrange", "1"]
    if orient:
        args += ["--orient", "1"]
    args += ["--export-3mf", str(out), str(project)]
    run_cli(args)
    return out


def slice_project(project: Path, out: Path, plate: int = 0, *, timeout: int | None = None) -> dict:
    """Slice (plate 0 = all plates) into a .gcode.3mf and summarise the result."""
    args = ["--slice", str(plate), "--export-3mf", str(out), str(project)]
    res = run_cli(args, timeout=timeout)
    summary = summarize_sliced(out)
    summary["cli"] = {k: v for k, v in res.items() if k in ("error_string", "return_code")}
    return summary


def slice_metadata(archive: zipfile.ZipFile) -> ET.Element:
    info = archive.getinfo("Metadata/slice_info.config")
    if info.file_size > 16 * 1024**2:
        raise SlicerError("Sliced plate information exceeds 16 MiB")
    data = archive.read(info)
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data or b"\0" in data:
        raise SlicerError("Unsupported XML declaration or encoding in slice information")
    return ET.fromstring(data)


def _quantity(value: str | None) -> float:
    number = float(value or 0)
    if not math.isfinite(number) or number < 0:
        raise SlicerError("Invalid negative or non-finite quantity in slice information")
    return number


def summarize_sliced(path: Path) -> dict:
    out = {"file": str(path), "plates": []}
    with toolpath.scanner(path) as (z, scan):
        names = set(z.namelist())
        if "Metadata/slice_info.config" not in names:
            return out
        root = slice_metadata(z)
        unchecked = {n for n in names if n.lower().endswith((".gcode", ".bgcode"))}
        plates = set()
        for pl in root.findall("plate"):
            md = {m.get("key"): m.get("value") for m in pl.findall("metadata")}
            idx = md.get("index")
            if (len(md) != len(pl.findall("metadata")) or not re.fullmatch(r"[1-9][0-9]{0,2}", idx or "")
                    or int(idx) > 256 or idx in plates):
                raise SlicerError("Ambiguous, missing or duplicate plate information")
            plates.add(idx)
            secs = int(_quantity(md.get("prediction")))
            # each filament belongs to a group, each group to a nozzle (extruder 1 = main, 2 = auxiliary)
            nozzles = {n.get("id"): {"1": "main", "2": "auxiliary"}.get(n.get("extruder_id"))
                       for n in pl.findall("nozzle") if n.get("id") is not None}
            if len(nozzles) != len(pl.findall("nozzle")):
                raise SlicerError("Ambiguous slice nozzle identifiers")
            info = {
                "plate": int(idx) if idx else None,
                "print_time": _hms(secs),
                "print_time_seconds": secs,
                "filament_grams": _quantity(md.get("weight")),
                "supports_generated": md.get("support_used") == "true",
                "objects": [o.get("name") for o in pl.findall("object")],
                "object_ids": [o.get("identify_id") for o in pl.findall("object")],
                "skipped_objects": [o.get("name") for o in pl.findall("object")
                                    if o.get("skipped", "").lower() in {"true", "1"}],
                "has_toolpath": False,
                "filaments": [{"slot": int(f.get("id") or 0), "type": f.get("type"), "color": f.get("color"),
                               "grams": _quantity(f.get("used_g")), "meters": _quantity(f.get("used_m")),
                               "nozzle": nozzles.get(f.get("group_id")), "filament_id": f.get("tray_info_idx"),
                               "nozzle_mm": f.get("nozzle_diameter"), "nozzle_flow": f.get("volume_type")}
                              for f in pl.findall("filament")],
                "warnings": [{"msg": w.get("msg"), "level": w.get("level")} for w in pl.findall("warning")],
                "objects_outside_bed": md.get("outside") == "true",
            }
            info["fatal_warnings"] = [w for w in info["warnings"]
                                      if (w["level"] or "").lower() in {"fatal", "error", "critical", "block"}]
            slots = [f["slot"] for f in info["filaments"]]
            if len(set(slots)) != len(slots) or any(s < 1 or s > 256 for s in slots):
                raise SlicerError(f"Plate {idx}: invalid or duplicate filament slot")
            gname = f"Metadata/plate_{idx}.gcode"
            if gname in names:
                unchecked.remove(gname)
                path_read = scan(int(idx))
                check = gname + ".md5"
                if check in names and (z.getinfo(check).file_size > 1024
                                       or path_read.md5 != z.read(check).decode().lower().strip()):
                    raise SlicerError(f"Plate {idx} toolpath failed Studio's checksum")
                info["has_toolpath"] = path_read.prints
                info["toolpath_problems"] = path_read.problems()
                # With one filament nothing is purged, so everything the file claims to use has to be printed.
                claimed = sum(f["meters"] for f in info["filaments"]) * 1000
                if len(info["filaments"]) == 1 and path_read.prints and path_read.printed_mm < 0.8 * claimed:
                    info["toolpath_problems"].append(f"The toolpath prints {path_read.printed_mm / 1000:.1f} m of filament, but the "
                                                     f"file says {claimed / 1000:.1f} m")
                info["toolpath"] = path_read.facts()
                info["toolpath"]["complete"] = not info["toolpath_problems"]
                info["layers"] = len(path_read.layers)
                if path_read.pauses:
                    info["pauses"] = len(path_read.pauses)
                # slice_info's support flag is unreliable; count actual support extrusion instead
                info["support_layers"] = path_read.support_layers
                info["support_extrusion_mm"] = round(path_read.support_extrusion_mm, 3)
                info["supports_generated"] = bool(path_read.support_layers)
            info["printer_model"] = md.get("printer_model_id")
            try:
                member = z.getinfo(f"Metadata/plate_{idx}.json")
                if member.file_size > 16 * 1024**2:
                    raise SlicerError(f"Plate {idx} metadata exceeds 16 MiB")
                extra = json.loads(z.read(member))
                if not isinstance(extra, dict):
                    raise SlicerError(f"Plate {idx} has invalid metadata")
                info["bed_type"] = extra.get("bed_type")
                info["prime_tower"] = any(b.get("name") == "wipe_tower" for b in extra.get("bbox_objects", []))
            except (KeyError, ValueError):
                pass
            out["plates"].append(info)
        if unchecked:
            raise SlicerError("The file contains a toolpath without matching plate information. Export it again in Studio.")
    return out


def sliced_plates(path: Path) -> list[int]:
    with zipfile.ZipFile(path) as z:
        return sorted(int(m[1]) for n in z.namelist() if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n)))


def toolpath_facts(path: Path, plate: int) -> dict:
    """The highest temperatures and the pauses in a toolpath, read from the commands themselves."""
    read = toolpath.scan(path, plate)
    return {**read.facts(), "pauses": len(read.pauses)}


def _hms(s: int) -> str:
    h, rem = divmod(s, 3600)
    m, _ = divmod(rem, 60)
    return f"{h}h {m}m" if h else f"{m}m"


def thumbnail(sliced: Path, plate: int) -> bytes:
    """Studio's picture of a plate, checked to be one. A missing or damaged one raises FileNotFoundError."""
    from PIL import Image as Picture
    toolpath.check_size(sliced)
    try:
        with zipfile.ZipFile(sliced) as z:
            name = f"Metadata/plate_{plate}.png"
            if name not in z.namelist() or z.getinfo(name).file_size > 20_000_000:
                raise FileNotFoundError("No usable thumbnail for that plate")
            data = z.read(name)
        with Picture.open(io.BytesIO(data), formats=["PNG"]) as picture:
            if max(picture.size) > 4096:
                raise ValueError("too large")
            picture.load()
            if "A" in picture.getbands() and not picture.getchannel("A").getbbox():
                raise ValueError("empty thumbnail")
            out = io.BytesIO()
            picture.save(out, "PNG")
            return out.getvalue()
    except Exception as e:  # noqa: BLE001 - Pillow raises many kinds for damaged files
        raise FileNotFoundError(f"The thumbnail for that plate is damaged ({type(e).__name__})") from None


def studio_gui_instances() -> list[tuple[int, str | None]]:
    """Open Bambu Studio windows (not our headless slicing runs): (pid, file it was started with or None)."""
    out = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, timeout=2).stdout
    found: list[tuple[int, str | None]] = []
    for line in out.splitlines():
        pid, _, cmd = line.strip().partition(" ")
        if not cmd.startswith(str(BAMBU)) or not pid.isdigit():
            continue
        rest = cmd[len(str(BAMBU)):].strip()
        if rest.startswith("--"):
            continue
        found.append((int(pid), rest or None))
    return found


def studio_is_running() -> bool:
    return bool(studio_gui_instances())


# ---------------------------------------------------------------- open in the running Studio
# The title must change to the full revision name. Leave the user's own dialogs and questions alone.
# Address the path field and Open button via accessibility. Stop on a focus or dialog change.
OPEN_PROJECT_TITLES = ("Open Project...", "Open Project…", "Open Project")
_OPEN_RULES = r'''
-- wxWidgets and macOS can expose different ellipses through Accessibility.
-- Match a single complete title, never a prefix or a menu position.
on openProjectName(menuNames)
  set foundTitle to missing value
  considering case, punctuation and white space
    repeat with candidate in menuNames
      set candidateTitle to contents of candidate
      if candidateTitle is in {%s} then
        if foundTitle is not missing value then return missing value
        set foundTitle to candidateTitle
      end if
    end repeat
  end considering
  return foundTitle
end openProjectName

on isDialogRole(sr)
  return sr is in {"AXDialog", "AXSystemDialog"}
end isDialogRole
''' % ", ".join(json.dumps(title, ensure_ascii=False) for title in OPEN_PROJECT_TITLES)

_OPEN_MENU = _OPEN_RULES + r'''
on openItem(p)
  tell application "System Events"
    set fileMenu to a reference to menu 1 of menu bar item "File" of menu bar 1 of p
    set menuNames to name of every menu item of fileMenu
    set wantedTitle to my openProjectName(menuNames)
    if wantedTitle is missing value then error "Could not identify a unique Open Project menu item"
    set openCommand to a reference to menu item wantedTitle of fileMenu
    if (name of openCommand) is not wantedTitle then error "The File menu changed"
    return openCommand
  end tell
end openItem
'''

_LOAD_SCRIPT = _OPEN_MENU + r'''
-- "" = clear | "open_panel" = our file chooser | "modal:<title>" = a prompt that holds the app
-- A dialog the user can leave open (not AXMain) is NOT treated as blocking; the File menu decides that.
on dialogState(p)
  tell application "System Events"
    repeat with w in (windows of p)
      set nm to ""
      try
        set nm to name of w
      end try
      set sr to ""
      try
        set sr to subrole of w
      end try
      set isDlg to my isDialogRole(sr)
      -- our own chooser, checked BEFORE its sheets: its "Go to the folder" sheet is not a user prompt
      if isDlg and nm is "Open" then return "open_panel"
      try
        if (count of sheets of w) > 0 then
          set sn to ""
          try
            set sn to name of item 1 of (sheets of w)
          end try
          if sn is "" then set sn to "a prompt on " & nm
          return "modal:" & sn
        end if
      end try
      if isDlg then
        set isMain to false
        try
          set isMain to (value of attribute "AXMain" of w) as boolean
        end try
        if isMain then
          if nm is "" then set nm to "an unnamed dialog"
          return "modal:" & nm
        end if
      end if
    end repeat
  end tell
  return ""
end dialogState

-- Title of the biggest ordinary window: Studio names it after the loaded project.
on mainTitle(p)
  tell application "System Events"
    set best to ""
    set bestArea to -1
    repeat with w in (windows of p)
      set sr to ""
      try
        set sr to subrole of w
      end try
      if not (my isDialogRole(sr)) then
        try
          set sz to size of w
          set a to (item 1 of sz) * (item 2 of sz)
          if a > bestArea then
            set bestArea to a
            set best to name of w
          end if
        end try
      end if
    end repeat
    return best
  end tell
end mainTitle

-- Studio puts "* " before the name while a project has unsaved changes.
on plainTitle(t)
  if t starts with "* " and (length of t) > 2 then return text 3 thru -1 of t
  return t
end plainTitle

on isLoaded(t, want)
  set t to my plainTitle(t)
  return (t is want) or (t starts with (want & " - ")) or (t starts with (want & ".3mf"))
end isLoaded

-- Use the same dialog roles for inspection, path entry and cleanup.
on openChooser(p)
  tell application "System Events"
    set foundChooser to missing value
    repeat with w in (windows of p whose name is "Open")
      if my isDialogRole(subrole of w) then
        if foundChooser is not missing value then return missing value
        set foundChooser to contents of w
      end if
    end repeat
    return foundChooser
  end tell
end openChooser

-- Closes the file chooser this script opened, so a failed attempt never leaves Studio looking frozen.
-- Only ever called after this script opened it, and only touches a dialog named "Open".
on closeOurChooser(p)
  tell application "System Events"
    repeat 3 times
      if (my dialogState(p)) is not "open_panel" then return
      try
        set c to my openChooser(p)
        if c is missing value then return
        if (count of sheets of c) > 0 then
          if frontmost of p then key code 53
        else
          click button "Cancel" of c
        end if
      end try
      delay 0.5
    end repeat
  end tell
end closeOurChooser

on run argv
  set thePid to (item 1 of argv) as integer
  set outcome to my loadProject(thePid, item 2 of argv, item 3 of argv)
  if outcome starts with "chooser " then
    tell application "System Events"
      set processId to id of first process whose unix id is thePid
      set p to a reference to application process id processId
      if (unix id of p) is not thePid then error "Studio process changed"
      my closeOurChooser(p)
    end tell
    return text 9 thru -1 of outcome
  end if
  return outcome
end run

-- Results that start with "chooser " mean: our own file chooser may still be open.
on loadProject(thePid, filePath, wantTitle)
  tell application "System Events"
    set processId to id of first process whose unix id is thePid
    set p to a reference to application process id processId
    if (unix id of p) is not thePid then error "Studio process changed"
    set oldTitle to my mainTitle(p)
    set dlg to my dialogState(p)
    -- "blocked" means nothing was touched. The caller then opens the file in a window of its own instead.
    if dlg starts with "modal:" then return "blocked:Studio is asking about " & (text 7 thru -1 of dlg)
    if dlg is "open_panel" then return "blocked:An Open dialog is already in use"
    if oldTitle is "" then return "blocked:Could not verify the current Studio project"
    if oldTitle starts with "* " then return "blocked:The project open in Studio has unsaved changes"

    -- Bring Studio forward and WAIT for it: every keystroke below goes to the system-frontmost app.
    set frontmost of p to true
    repeat 20 times
      if frontmost of p then exit repeat
      delay 0.1
    end repeat
    if not (frontmost of p) then return "error: Bambu Studio would not come to the front"

    -- Only use a verified menu item. An existing chooser or prompt belongs to the user.
    if (my dialogState(p)) is not "" then return "blocked:Studio's dialog changed"
    try
      set itemToOpen to my openItem(p)
      if not (enabled of itemToOpen) then return "blocked:The Open Project menu is disabled"
      if not (frontmost of p) then return "blocked:Studio lost focus"
      click itemToOpen
    on error errm
      return "error: Cannot use Open Project [" & errm & "]"
    end try
    set dlg to "timeout"
    repeat 40 times
      delay 0.2
      set s to my dialogState(p)
      if s is not "" then
        set dlg to s
        exit repeat
      end if
    end repeat
    if dlg starts with "modal:" then return "blocked:Studio first asked about " & (text 7 thru -1 of dlg) & ". Cancel that question to leave your open project as it is"
    if dlg is not "open_panel" then return "error: the Open dialog never appeared (Studio may be busy)"

    if not (frontmost of p) then return "chooser error: Bambu Studio lost focus before the path could be entered"

    -- The path field must belong to a freshly opened chooser in this process.
    set chooser to my openChooser(p)
    if chooser is missing value then return "chooser blocked:Could not identify a unique Open dialog"
    set sheetUp to false
    repeat 2 times
      if (my dialogState(p)) is not "open_panel" then return "chooser blocked:The Open dialog changed"
      if (count of sheets of chooser) is not 0 then return "chooser blocked:Check the Open dialog"
      if not (frontmost of p) then return "chooser error: Bambu Studio lost focus before the path could be entered"
      keystroke "g" using {command down, shift down}
      repeat 30 times
        try
          if (count of sheets of chooser) > 0 then
            set sheetUp to true
            exit repeat
          end if
        end try
        delay 0.1
      end repeat
      if sheetUp then exit repeat
      delay 0.5
    end repeat
    if not sheetUp then return "chooser error: the chooser's Go-to-folder field never appeared"

    if not (frontmost of p) then return "chooser blocked:Studio lost focus before path entry"
    if (my dialogState(p)) is not "open_panel" then return "chooser blocked:The Open dialog changed"
    if (count of sheets of chooser) is not 1 then return "chooser blocked:Check the Open dialog"
    set entry to value of attribute "AXFocusedUIElement" of p
    if (role of entry) is not "AXTextField" and (role of entry) is not "AXComboBox" then return "chooser blocked:Check path field"
    if not (frontmost of p) then return "chooser blocked:Studio lost focus"
    if (value of attribute "AXFocusedUIElement" of p) is not entry then return "chooser blocked:The focused field changed"
    set value of entry to filePath
    delay 0.4
    if not (frontmost of p) then return "chooser blocked:Studio lost focus"
    if (my dialogState(p)) is not "open_panel" then return "chooser blocked:The Open dialog changed"
    if (count of sheets of chooser) is not 1 or (value of entry) is not filePath then return "chooser blocked:Check path field"
    if (value of attribute "AXFocusedUIElement" of p) is not entry then return "chooser blocked:The focused field changed"
    if not (frontmost of p) then return "chooser blocked:Studio lost focus"
    key code 36
    delay 0.7
    if (my dialogState(p)) is "open_panel" then
      if (count of sheets of chooser) is not 0 then return "chooser blocked:Check the Go to Folder sheet"
      if not (frontmost of p) then return "chooser blocked:Studio lost focus"
      click button "Open" of chooser
    end if

    -- Confirm the project really loaded. A prompt here (typically "save changes?") means it did NOT.
    repeat 160 times
      delay 0.25
      set s to my dialogState(p)
      if s starts with "modal:" then return "needs_answer:" & (text 7 thru -1 of s)
      set currentTitle to my mainTitle(p)
      if s is "" and currentTitle is not oldTitle then
        if my isLoaded(currentTitle, wantTitle) then return "loaded:" & (my plainTitle(currentTitle))
      end if
    end repeat

    set s to my dialogState(p)
    if s is "open_panel" then return "chooser error: the Open dialog did not accept the path"
    return "error: Studio did not load the project (window still says " & (my mainTitle(p)) & ")"
  end tell
end loadProject
'''


_GUI_CHECK_SCRIPT = _OPEN_MENU + r'''
on run argv
  set thePid to (item 1 of argv) as integer
  tell application "System Events"
    set processId to id of first process whose unix id is thePid
    set p to a reference to application process id processId
    if (unix id of p) is not thePid then error "Studio process changed"
    set n to count of windows of p
    set hasItem to "no"
    try
      set itemToOpen to my openItem(p)
      if enabled of itemToOpen then set hasItem to "yes"
    on error errm number errnum
      if errnum is in {-1743, -25211, -1712, -25204} then error errm number errnum
    end try
    return "ok:" & hasItem & ":" & n
  end tell
end run
'''


def gui_check(pid: int, *, deadline: float | None = None) -> dict:
    """Inspect a single Studio window. Native menu visibility does not grant Automation permission."""
    end = time.monotonic() + 4 if deadline is None else deadline
    remaining = end - time.monotonic()
    if remaining <= 0:
        return {"automation_allowed": None, "open_project_item": None, "timed_out": True}
    result = _probe_gui(pid, timeout=min(2.0, remaining))
    if result["automation_allowed"] is False or not (result.get("timed_out") or result.get("windows") == 0):
        return result
    # System Events can be slow or see no windows in a background instance.
    # An independent read has its own small share of the same overall budget.
    if time.monotonic() < end:
        try:
            from .mac_desk import MacDesk
            count, found = MacDesk().open_project_menu(pid, deadline=min(end, time.monotonic() + 2))
            if count:
                result.update(windows=count, open_project_item=found, via_accessibility=True)
        except (ImportError, RuntimeError, OSError, AttributeError, TypeError, ValueError):
            pass
    return result


def _denied_permission(error: str) -> str | None:
    if "-1743" in error:
        return "Automation"
    if "-25211" in error or "assistive" in error.lower():
        return "Accessibility"
    return None


def _probe_gui(pid: int, *, timeout: float) -> dict:
    try:
        r = subprocess.run(["osascript", "-", str(pid)], input=_GUI_CHECK_SCRIPT,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"automation_allowed": None, "open_project_item": None, "timed_out": True}
    if r.returncode != 0:
        err = r.stderr.strip()[-200:]
        denied = _denied_permission(err)
        if denied:
            return {"automation_allowed": False, "open_project_item": None, "timed_out": False, "permission": denied}
        return {"automation_allowed": None, "open_project_item": None, "timed_out": "-1712" in err or "-25204" in err}
    match = re.fullmatch(r"ok:(yes|no):([0-9]+)", r.stdout.strip())
    if not match:
        return {"automation_allowed": None, "open_project_item": None}
    count = int(match[2])
    return {"automation_allowed": True, "open_project_item": count > 0 and match[1] == "yes", "windows": count}


def _expected_title(path: Path) -> str:
    """A fresh, revision-specific file is opened every time, even when old titles look similar."""
    return path.stem


def _frontmost_pid() -> int | None:
    """The app in front (0 if unknown), or None if macOS doesn't answer: it is still asking the user whether this
    connector may control other apps."""
    try:
        r = subprocess.run(["osascript", "-e",
                            'tell application "System Events" to get unix id of '
                            '(first process whose frontmost is true)'],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None
    except OSError:
        return 0
    out = r.stdout.strip()
    return int(out) if out.isdigit() else 0


def _load_in_running_studio(pid: int, path: Path) -> str:
    want = _expected_title(path)
    try:
        r = subprocess.run(["osascript", "-", str(pid), str(path), want],
                           input=_LOAD_SCRIPT, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        log_mod.getChild("open_in_studio").warning("pid=%s path=%s TIMED OUT", pid, path)
        return "error: timed out driving Bambu Studio"
    log_mod.getChild("open_in_studio").info("pid=%s path=%s want=%r rc=%s out=%r err=%r",
                                        pid, path, want, r.returncode, r.stdout.strip(),
                                        r.stderr.strip()[-400:])
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["osascript failed"])[-1]
        denied = _denied_permission(tail)
        if denied:
            return "error: macOS denied access to the open window. " + mac_permissions.advice(denied)
        return "error: " + tail
    return r.stdout.strip()


def _own_window(path: Path, before: set[int]) -> str:
    """Give the file to macOS the way a double-click does. A Studio that is already running then starts a second window
    for it (GUI_App::MacOpenFiles), leaving the first one alone. This needs no Accessibility permission.
    Returns "confirmed" once a new Studio was started with this very file, "requested" if a new one is there but doesn't
    say which file it has, and "" if nothing appeared."""
    for extra in ([], ["-n"]):  # -n: start a new copy even if the running one doesn't respond
        try:
            subprocess.run(["open", *extra, "-a", str(STUDIO_APP), str(path)], check=True, timeout=20)
        except (OSError, subprocess.SubprocessError) as e:
            log_mod.getChild("open_in_studio").warning("open %s failed: %s", extra, type(e).__name__)
            continue
        blank = False
        for _ in range(20):
            new = [file for pid, file in studio_gui_instances() if pid not in before]
            if any(file and path.name in file for file in new):  # the name is unique to this request
                return "confirmed"
            blank = blank or None in new
            time.sleep(0.5)
        if blank:
            return "requested"
    return ""


def _reuses_one_window() -> bool:
    """Studio's own "only one instance" preference: it then loads every file into the window that is already open."""
    try:
        from .printer import _read_studio_conf
        return _read_studio_conf().get("app", {}).get("single_instance") in ("true", True, "1")
    except (OSError, ValueError, AttributeError):
        return False


def open_in_studio(path: Path) -> tuple[str, str]:
    """Open `path` in Bambu Studio, in the window that is already open if possible.

    Returns (status, detail):
      'opened'         no Studio was running; launched it with the file
      'loaded'         loaded into the running Studio (detail = the window title it now shows)
      'second_window'  the open window was busy or couldn't be driven (detail = why), so the file has its own
      'requested'      Studio was asked to open the file, but nothing here shows that it did (detail = why)
      'needs_answer'   Studio was given the file and is asking the user something (detail = the prompt's title); nothing
                       was answered for them
      'revealed'       none of that worked (detail = why); the file is selected in Finder
    """
    running = studio_gui_instances()
    if not running:
        try:
            subprocess.run(["open", "-a", str(STUDIO_APP), str(path)], check=True, timeout=20)
            return "opened", ""
        except (OSError, subprocess.SubprocessError):
            subprocess.run(["open", "-R", str(path)], check=True, timeout=20)
            return "revealed", f"macOS couldn't start {STUDIO_APP}"

    # Drive the copy the user is actually looking at; else one started with this file; else the oldest.
    pids = [p for p, _ in running]
    front = _frontmost_pid()
    pid = front if front in pids else next((p for p, f in running if f == str(path)), running[0][0])

    result = ("error: The window check timed out. Check whether macOS is asking about System Events. "
              + mac_permissions.advice("Automation")
              if front is None else _load_in_running_studio(pid, path))
    status, _, detail = result.partition(":")
    detail = detail.strip()
    log_mod.getChild("open_in_studio").info("instances=%d pid=%d status=%s detail=%r",
                                        len(running), pid, status, detail)
    if status in ("loaded", "needs_answer"):
        if len(running) > 1:
            detail = (detail + " | " if detail else "") + \
                     f"{len(running)} Studio windows are open. Check the revision in the title"
        return status, detail
    if _reuses_one_window():
        subprocess.run(["open", "-a", str(STUDIO_APP), str(path)], check=True, timeout=20)
        return "requested", f"{detail}. Studio is set to use one window, so answer what it shows there"
    seen = _own_window(path, set(pids))
    if seen:
        return ("second_window" if seen == "confirmed" else "requested"), detail
    subprocess.run(["open", "-R", str(path)], check=True, timeout=20)
    return "revealed", detail
