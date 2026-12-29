"""Compare one validated plate with a fresh, authenticated status report."""
from __future__ import annotations

import math
import re
from collections import defaultdict


def rgb(color):
    if isinstance(color, str) and re.fullmatch(r"#[a-fA-F0-9]{6}(?:[a-fA-F0-9]{2})?", color):
        return tuple(bytes.fromhex(color[1:7]))
    return None


def _positive(value) -> bool:
    try:
        return not isinstance(value, bool) and math.isfinite(float(value)) and float(value) > 0
    except (ValueError, TypeError):
        return False


# How far apart two colours may be (0 to 441) and still pass for the same spool: a "white" typed in by hand is rarely
# the exact white of the project.
CLOSE_COLOUR = 60


def _number(value) -> float | None:
    """A usable remaining amount. None if the printer doesn't know, as with every spool that isn't Bambu's."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


def match_spools(filaments: list[dict], spools: list[dict], notes: list | None = None,
                 *, slots: dict[int, str] | None = None) -> tuple[list, list, list]:
    """Reserve physical slots. Match constrained requirements first, and try alternative routes.

    What the printer can't know about a spool that isn't Bambu's (how much is left, the exact product) goes in `notes`.
    What it does know and doesn't fit is a problem; what should be known but is missing is unverified."""
    notes = [] if notes is None else notes
    rows, problems, unknown = [], [], []
    stock = {s["slot"]: s for s in spools}
    if len(stock) != len(spools):
        return [], [], ["The printer reported duplicate spool slots"]
    slots = slots or {}
    unused = slots.keys() - {f.get("slot") for f in filaments}
    if unused:
        raise ValueError(f"Filament {min(unused)} isn't used by this plate. Check the sliced filament numbers.")
    options, verified = {}, {}
    for i, fil in enumerate(filaments):
        material, color, nozzle = fil.get("type"), fil.get("color"), fil.get("nozzle")
        grams, fid = fil.get("grams"), fil.get("filament_id")
        want = f"{material} {color}"
        rows.append({"filament": fil.get("slot"), "sliced_for": want, "nozzle": nozzle, "grams": grams,
                     "loaded_in": None})
        if not material or nozzle not in ("main", "auxiliary") or not _positive(grams):
            unknown.append(f"Filament {fil.get('slot')} has incomplete slice data")
            continue
        # Pin the candidate set, never the result. All the usual checks, including combined
        # weight for a shared spool, must still pass. Other filaments remain auto-matched.
        selected = slots.get(fil.get("slot"))
        if selected is not None:
            rows[-1]["requested_spool"] = selected
            if selected not in stock:
                problems.append(f"{selected} is empty or not identified. Check filament {fil['slot']}.")
                continue
            candidates = [stock[selected]]
        else:
            candidates = spools
        same = [s for s in candidates if (s.get("type") or "").upper() == material.upper()]
        reach = [s for s in same if s["feeds"] in (nozzle, "either")]
        if not reach:
            if not same:
                problems.append(f"{selected} doesn't contain {material}" if selected else f"No identified {material} is loaded")
            elif any(s["feeds"] not in ("main", "auxiliary", "either") for s in same):
                unknown.append(f"Cannot verify which nozzle the {material} spool feeds")
            else:
                problems.append(f"{want} needs the {nozzle} nozzle. The matching spools feed the other nozzle.")
            continue
        matched = [s for s in reach if not fid or not s.get("filament_id") or s["filament_id"] == fid
                   or s.get("loose_grade") or fil.get("loose_grade")]
        if not matched:
            problems.append(f"{want} needs material ID {fid}. The loaded {material} is a different grade.")
            continue

        def rank(spool):
            left = _number(spool.get("remaining_grams"))
            a, b = rgb(color), rgb(spool.get("color"))
            return (left is not None and left < float(grams), bool(fid and not spool.get("filament_id")),
                    math.dist(a, b) if a and b else math.inf, bool(fid and spool.get("filament_id") != fid),
                    left is None, spool["feeds"] == "either", spool["slot"])

        options[i] = [s["slot"] for s in sorted(matched, key=rank)]
        verified[i] = [slot for slot in options[i] if rank(stock[slot])[:3] == (False, False, 0)]

    # An augmenting path can move a flexible match to another slot, keeping an
    # "either" feed available for a nozzle with no dedicated spool.
    owner = {}

    def reserve(i, seen, candidates):
        for slot in sorted(candidates[i], key=lambda s: s in owner):
            if slot in seen:
                continue
            seen.add(slot)
            if slot not in owner or reserve(owner[slot], seen, candidates):
                owner[slot] = i
                return True
        return False

    # Prefer a complete assignment using only confirmed matches. Use approximate
    # matches for diagnostics when a verified plan cannot cover all materials.
    unmatched = []
    for i in sorted(verified, key=lambda idx: (len(verified[idx]), -float(filaments[idx]["grams"]))):
        if not reserve(i, set(), verified):
            unmatched.append(i)

    def same_requirement(i, j):
        a, b = filaments[i], filaments[j]
        return (rgb(a.get("color")) is not None and rgb(a["color"]) == rgb(b.get("color"))
                and all(a.get(k) == b.get(k) for k in ("type", "nozzle", "filament_id")))

    # The same material twice can come from one spool. Share a good one that holds enough for both before falling back to
    # a worse match, such as a nearly empty spool that happens to be loaded as well.
    shared: dict[int, str] = {}
    load = {slot: float(filaments[i]["grams"]) for slot, i in owner.items()}
    for i in list(unmatched):
        grams = float(filaments[i]["grams"])
        for slot in options[i]:
            left = _number(stock[slot].get("remaining_grams"))
            if slot in owner and same_requirement(i, owner[slot]) and (left is None or load[slot] + grams <= left):
                shared[i], load[slot] = slot, load[slot] + grams
                unmatched.remove(i)
                break
    taken = set(shared.values())
    unmatched = [i for i in unmatched if not reserve(i, set(taken), options)]
    assigned = {**{i: slot for slot, i in owner.items()}, **shared}

    for i in unmatched:
        slot = next((v for v in options[i] if v in owner and same_requirement(i, owner[v])), None)
        if slot:
            assigned[i] = slot
        else:
            problems.append(f"{rows[i]['sliced_for']} needs a separate loaded spool")
    totals = defaultdict(float)
    for i, slot in sorted(assigned.items()):
        s, f = stock[slot], filaments[i]
        rows[i]["loaded_in"] = f"{slot}: {s.get('name') or s['type']} {s.get('color', '')}"
        rows[i]["spool"] = slot
        totals[slot] += float(f["grams"])
        if f.get("filament_id") and not s.get("filament_id"):
            unknown.append(f"{slot}: verify the material grade against the sliced preset")
        elif f.get("filament_id") and s["filament_id"] != f["filament_id"]:
            notes.append(f"{slot} is set as {s.get('name') or s['type']} on the printer, but this was sliced with a different "
                         f"{f['type']} preset. Check that its temperatures suit the spool.")
        a, b = rgb(f.get("color")), rgb(s.get("color"))
        short = next((stock[v] for v in options[i] if a and rgb(stock[v].get("color")) == a and v != slot
                      and (_number(stock[v].get("remaining_grams")) or 0) < float(f["grams"])
                      and _number(stock[v].get("remaining_grams")) is not None), None)
        if short and a != b:
            unknown.append(f"{short['slot']} is the matching colour but has only about {short['remaining_grams']:g} g left. "
                           f"The next match is {slot} ({s.get('color')}).")
            continue
        if a is None or b is None:
            unknown.append(f"{slot}: verify the color against {f.get('color')} and the purge settings")
        elif a != b:
            text = f"{slot} is {s['color']}, but this was sliced as {f['color']}"
            if len(filaments) == 1:  # nothing is purged, so the colour changes nothing in the toolpath
                notes.append(f"{text}. That only affects the look; check it's the spool you want.")
            elif math.dist(a, b) <= CLOSE_COLOUR:
                notes.append(f"{text}. That's close enough for the purge amounts.")
            else:
                unknown.append(f"{text}. Purge amounts depend on the colours: slice with the real ones.")
    for slot, grams in totals.items():
        left = _number(stock[slot].get("remaining_grams"))
        if left is None:
            notes.append(f"{slot}: the printer can't tell how much is left on this spool. The print needs about {grams:.1f} g.")
        elif left < grams:
            problems.append(f"{slot}: about {left:g} g left, {grams:.1f} g required in total")
    return rows, problems, unknown


def _worded(entry) -> str:
    """One of the printer's own messages, with its code."""
    if not isinstance(entry, dict):
        return str(entry)
    return f"{entry.get('meaning') or entry.get('note') or 'no text'} ({entry.get('code')})"


def compare(plate: dict, status: dict, spools: list[dict], problems=(), unverified=(), notes=(),
            *, slots: dict[int, str] | None = None) -> dict:
    """`problems`, `unverified` and `notes`: what is already known about the slice itself."""
    filaments = plate["filaments"]
    notes = [*notes]
    plan, found, missing = match_spools(filaments, spools, notes, slots=slots)
    problems, unknown = [*problems, *found], [*unverified, *missing]
    if status.get("identity_verified") is not True or status.get("model") != "X2D":
        unknown.append("The X2D identity was not verified")
    if status.get("missing_fields"):
        unknown.append("Incomplete printer report: " + ", ".join(status["missing_fields"]))
    state = status.get("state")
    if state in ("RUNNING", "PREPARE", "PAUSE", "SLICING"):
        problems.insert(0, f"Printer state is {state}. Resolve the current job first.")
    elif state == "FAILED":  # it says this after every print that was stopped, until the next one
        notes.append("The last print was stopped or failed. Make sure that nothing of it is left on the plate or the nozzle.")
    elif state not in ("IDLE", "FINISH"):
        unknown.append(f"Cannot confirm an idle printer ({state})")
    errors = status.get("errors") or {}
    if "print_error" not in errors or not isinstance(errors.get("hms"), list):
        unknown.append("The printer did not supply all error fields")
    if errors.get("print_error"):
        problems.append(f"The printer reports an error: {_worded(errors['print_error'])}")
    for h in errors.get("hms") or []:
        code, level = (str(h.get("code", "")), h.get("level")) if isinstance(h, dict) else (str(h), None)
        if code.startswith("0500-0200-") and level != "fatal":
            notes.append(f"The printer has a message about its network connection: {_worded(h)}")
        elif level not in ("common", "info"):
            problems.append(f"The printer reports: {_worded(h)}")
        elif "AMS" in str(h.get("meaning")):  # still drying, too hot, turned off: it may not be able to feed
            unknown.append(f"Check the AMS first. The printer says: {_worded(h)}")
        else:
            notes.append(f"The printer has a message, which doesn't stop a print: {_worded(h)}")
    if not plate.get("has_toolpath") or not plate.get("objects") or not filaments:
        problems.append("Incomplete plate or missing toolpath. Slice again.")
    if plate.get("objects_outside_bed") or plate.get("skipped_objects"):
        problems.append("Objects are outside the plate or skipped")
    for w in plate.get("warnings", []):
        target = problems if w in plate.get("fatal_warnings", []) else notes
        target.append(f"Studio ({w.get('level') or 'warning'}): {w.get('msg')}")
    for f in filaments:
        side, size, flow = f.get("nozzle"), f.get("nozzle_mm"), f.get("nozzle_flow")
        fitted = (status.get("nozzles") or {}).get(side) or {}
        if not _positive(fitted.get("diameter_mm")) or not _positive(size):
            unknown.append(f"Missing diameter for the {side} nozzle")
        elif abs(float(size) - float(fitted["diameter_mm"])) > 0.01:
            problems.append(f"{side} nozzle needs {size} mm but has {fitted['diameter_mm']} mm")
        if not fitted.get("flow") or not flow:
            unknown.append(f"Missing hotend type for the {side} nozzle")
        elif fitted["flow"] != flow:
            problems.append(f"{side} nozzle needs {flow} but has {fitted['flow']}")
    if status.get("front_door_open"):
        notes.append("The front door is open")
    result = "blocked" if problems else "unknown" if unknown else "ready"
    left = {s["slot"]: _number(s.get("remaining_grams")) for s in spools}
    used = {row["loaded_in"].split(":")[0] for row in plan if row["loaded_in"]}
    return {"ready": result == "ready", "status": result,
            # False: the printer can't tell how much is left on at least one of the spools (see the notes)
            "enough_filament_verified": bool(used) and not found and all(left.get(slot) is not None for slot in used),
            "problems": list(dict.fromkeys(problems)),
            "unverified": list(dict.fromkeys(unknown)), "notes": notes, "filaments": plan,
            "print_time": plate.get("print_time"), "filament_grams": plate.get("filament_grams"),
            "sliced_for_plate": plate.get("bed_type"), "printer": state, "plate": plate["plate"],
            "next_step": (("Read the notes. " if notes else "") +
                          "Verify that the correct plate is empty. Review the revision and spools in chat or Studio."
                          if result == "ready" else "Resolve all issues and unverified checks before printing.")}
