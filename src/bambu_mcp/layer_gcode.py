"""Custom G-code that a project runs at a height: which commands are harmless, and what the others do.

Bambu Studio copies this text into the toolpath as it is, so it reaches the printer unchecked. Fans, short waits, sounds
and messages are fine by themselves. Anything else needs the user's approval of the exact text (see import_project).
"""
from __future__ import annotations

import re

MAX_LINES = 200  # more than anyone would read before approving
MAX_WAIT = 120  # seconds per height: longer than that, a hot nozzle leaves a mark

_WORD = re.compile(r"([A-Z])\s*(-?(?:\d+\.?\d*|\.\d+))?")
_WHAT = {
    "M106": "sets a fan speed", "M107": "turns a fan off", "G4": "waits", "M400": "waits for the current move to finish",
    "M117": "shows a message", "M300": "beeps", "M1006": "plays a sound", "M960": "switches a lamp or laser",
    "M104": "sets the nozzle temperature and carries on", "M109": "sets the nozzle temperature and waits for it",
    "M140": "sets the bed temperature and carries on", "M190": "sets the bed temperature and waits for it",
    "M141": "sets the chamber temperature and carries on", "M191": "sets the chamber temperature and waits for it",
    "G0": "moves the toolhead or bed", "G1": "moves the toolhead or bed, or pushes filament", "G2": "moves in an arc",
    "G3": "moves in an arc", "G28": "homes the printer, which can hit a part on the bed",
    "G29": "measures the bed, which can hit a part on it", "G90": "switches to absolute positions",
    "G91": "switches to relative positions", "G92": "redefines the current position",
    "M82": "switches to absolute filament amounts", "M83": "switches to relative filament amounts",
    "M17": "turns the motors on", "M18": "turns the motors off, which loses the position",
    "M84": "turns the motors off, which loses the position", "M201": "changes the maximum acceleration",
    "M203": "changes the maximum speed", "M204": "changes the acceleration", "M205": "changes the jerk",
    "M211": "changes the travel limits that protect the printer", "M220": "changes the speed of the whole print",
    "M221": "changes the filament flow of the whole print", "M302": "allows pushing cold filament",
    "M500": "saves settings in the printer", "M501": "reloads the printer's saved settings",
    "M502": "resets the printer to factory settings", "M600": "changes filament", "M620": "changes filament in the AMS",
    "M621": "changes filament in the AMS", "M900": "changes pressure advance", "M970": "tests vibration", "M973": "controls the toolhead camera",
    "M975": "switches vibration compensation", "M1002": "sets a printer flag or status",
    "M2": "ends the print", "M30": "ends the print", "M112": "emergency stop", "M999": "restarts the printer",
}


def commands(text: str) -> list[str]:
    """The commands as they will be written to the toolpath: one per line, without comments or odd characters.
    What the user is shown and what the printer gets are both made from this list, so they can't differ."""
    out = []
    for line in re.split(r"[\r\n]+", text or ""):
        line = line.partition(";")[0]
        line = " ".join("".join(c if " " <= c <= "~" and c != "|" else " " for c in line).split())
        if line:
            out.append(line if line.upper().startswith("M117") else line.upper())
    return out


def _words(line: str) -> list[tuple[str, str]] | None:
    """[("M", "106"), ("S", "255")], or None if the line holds anything but plain letter-number words."""
    found = _WORD.findall(line)
    return found if "".join(a + b for a, b in found) == line.replace(" ", "") else None


def _wait_seconds(args: dict[str, float]) -> float:
    return args.get("S", 0) + args.get("P", 0) / 1000


def is_harmless(line: str) -> bool:
    if re.match(r"M117(?!\d)", line, re.I):
        return not re.search(r"[GMT]\s*\d", line[4:], re.I)  # a command posing as part of the message
    words = _words(line)
    if not words:
        return False
    name = "".join(words[0])
    letters = [a for a, _ in words[1:]]
    if len(set(letters)) != len(letters):
        return False  # a second value for the same letter, or a second command on the line
    if name == "M1006":
        return set(letters) <= set("ABCDEFLMNSW")
    try:
        args = {a: float(b) for a, b in words[1:]}
    except ValueError:
        return False
    within = {
        "M106": lambda: set(args) <= {"P", "S"} and 0 <= args.get("S", 0) <= 255 and args.get("P", 0) in range(11),
        "M107": lambda: set(args) <= {"P"},
        "G4": lambda: set(args) <= {"P", "S"} and 0 <= _wait_seconds(args) <= MAX_WAIT and min(args.values(), default=0) >= 0,
        "M400": lambda: set(args) <= {"P", "S"} and 0 <= _wait_seconds(args) <= MAX_WAIT and min(args.values(), default=0) >= 0,
        "M300": lambda: set(args) <= {"P", "S"},
        "M960": lambda: args.get("S") == 5 and set(args) <= {"S", "P"},  # the logo lamp; S1 and S2 are the laser
    }.get(name)
    return bool(within and within())


def is_pause(lines: list[str]) -> bool:
    return lines == ["M400 U1"]


def harmless(lines: list[str]) -> bool:
    total = 0.0
    for line in lines:
        if not is_harmless(line):
            return False
        words = _words(line) or []
        if words and "".join(words[0]) in ("G4", "M400"):
            total += _wait_seconds({a: float(b) for a, b in words[1:]})
    return total <= MAX_WAIT


def explain(line: str) -> str:
    first = re.match(r"[A-Z]\d+", line.replace(" ", "") if re.match(r"[A-Z] \d", line) else line)
    name = first[0] if first else ""
    if re.fullmatch(r"T\d+", name):
        what = "switches to another filament or nozzle"
    else:
        what = _WHAT.get(name)
    if name not in ("M117", "M1006") and len(re.findall(r"[GMT]\s*\d", line)) > 1:
        return "holds more than one command, so check each part: " + (what or "the first one isn't known here")
    if name == "M400" and " U1" in line:
        return "pauses until you resume"
    if name in ("G4", "M400") and not is_harmless(line):
        return f"waits, for longer than {MAX_WAIT} seconds or in a way not known here"
    return what or "isn't known to this connector. Look it up before you approve it"


def approval(plate: int, height: float, lines: list[str]) -> str:
    """What the user approves: this text, at this height, on this plate. Nothing else is covered."""
    return f"plate {plate}, {height_text(height)} mm: " + " | ".join(lines)


def height_text(z: float) -> str:
    return f"{z:.7g}"  # as precise as it is stored: 4.0001 and 4.0004 mm are different approvals
