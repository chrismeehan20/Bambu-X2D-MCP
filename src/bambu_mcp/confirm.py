"""Optional local approvals for printing and custom G-code imports."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ALLOWED, DECLINED, NO_ANSWER = "allowed", "declined", "no answer"
_WAIT = 100  # seconds; assistants give up on a tool call after about two minutes
_MAX_SHOWN = 25  # lines that fit in a dialog

_DIALOG = '''on run argv
  set answer to display dialog (item 1 of argv) with title (item 2 of argv) buttons {"Don't import", "Allow"} ¬
    default button 1 with icon caution giving up after (item 3 of argv as integer)
  if gave up of answer then return "no answer"
  if button returned of answer is "Allow" then return "allowed"
  return "declined"
end run
'''


def describe(events: list[dict]) -> str:
    out = []
    for e in events:
        out.append(f"Plate {e['plate']}, at {e['height_mm']:.7g} mm:")
        out += [f"    {c['command']}   ({c['does']})" for c in e["commands"]]
    return "\n".join(out)


def on_this_mac(file_name: str, events: list[dict]) -> str:
    """Show every command in a dialog. NO_ANSWER if nobody clicked, or no dialog can be shown here."""
    if sys.platform != "darwin" or sum(len(e["commands"]) + 1 for e in events) > _MAX_SHOWN:
        return NO_ANSWER
    text = (f"{file_name} sends these commands to your printer during the print:\n\n{describe(events)}\n\n"
            "Allow them only if you know why they are there.")
    try:
        r = subprocess.run(["osascript", "-", text, "Bambu X2D connector", str(_WAIT)], input=_DIALOG, capture_output=True,
                           text=True, timeout=_WAIT + 15)
    except (OSError, subprocess.SubprocessError):
        return NO_ANSWER
    answer = r.stdout.strip()
    return answer if r.returncode == 0 and answer in (ALLOWED, DECLINED) else NO_ANSWER


# Answers given in Terminal, kept until the file is imported. Tied to the file's exact content.
def _answer_file(store: Path, sha256: str) -> Path:
    return store / f"{sha256}.json"


def remember(store: Path, sha256: str, approvals: list[str]) -> None:
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = _answer_file(store, sha256)
    path.write_text(json.dumps({"approved": sorted(approvals)}, indent=2), encoding="utf-8")
    path.chmod(0o600)


def remembered(store: Path, sha256: str) -> set[str]:
    try:
        return set(json.loads(_answer_file(store, sha256).read_text(encoding="utf-8"))["approved"])
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def before_print(*, job: str, serial: str, plate: int, bed: str, filaments: list[dict], way: str,
                 options: dict[str, str] | None = None) -> bool:
    """Independent user approval. No tool can supply the answer to this dialog."""
    if sys.platform != "darwin":
        return False
    lines = [f"Start {job} on X2D …{serial[-6:]} via {way}?", f"Plate {plate}  ·  {bed or 'check build plate'}"]
    lines.extend(f"{f['filament']}  →  {f['spool']}  ·  {f['nozzle']} nozzle  ·  {f['grams']:g} g" for f in filaments)
    lines.extend(f"{key.replace('_', ' ').capitalize()}  ·  {value}" for key, value in (options or {}).items())
    lines.extend(["", "Check the selected printer, spools and print notes. Is the plate empty and ready?"])
    dialog = _DIALOG.replace("Don't import", "Cancel").replace("Allow", "Print")
    try:
        result = subprocess.run(["/usr/bin/osascript", "-", "\n".join(lines), "Bambu X2D print", str(_WAIT)],
                                input=dialog, capture_output=True, text=True, timeout=_WAIT + 15)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.strip() == ALLOWED
