"""Read Bambu Studio's printer/process/filament presets (read-only) and flatten them.

Bambu Studio presets inherit from each other ("inherits": "fdm_process_common", ...).
The command-line slicer does not resolve that chain for files passed with
--load-settings, so we resolve it here and write fully-flattened copies into our
own cache folder. Bambu Studio's own folders are never written to.

Since Studio 2.9 a preset can also pull in template files ("include": [...]). For the X2D that is where the
real start / end / filament-change G-code and the per-nozzle filament values live. Skipping them does not
fail: it silently leaves the generic single-nozzle start G-code of the base preset in place, which must never
reach an X2D. So includes are resolved the way Studio does it (PresetBundle.cpp: parent first, then each
include in order, then the preset's own keys), a missing include is an error, and check_machine() refuses a
printer preset that still carries the generic start G-code.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path

STUDIO_DATA = Path(os.environ.get("BAMBU_STUDIO_DATA") or Path.home() / "Library/Application Support/BambuStudio")
USER_DIR = STUDIO_DATA / "user"
KINDS = ("machine", "process", "filament")


def _has_presets(d: Path) -> bool:
    """True if `d` holds readable presets (False when macOS denies access to the folder)."""
    try:
        return any(True for _ in (d / "machine").glob("*.json")) and any(True for _ in (d / "process").glob("*.json"))
    except OSError:
        return False


def find_system_dir() -> Path:
    """Bambu's own presets: the copy in Studio's data folder (kept up to date by Studio), else the one shipped
    inside the app itself, which stays readable when macOS keeps other apps out of the data folder."""
    from .slicer import STUDIO_APP
    data = STUDIO_DATA / "system/BBL"
    if _has_presets(data):
        return data
    for d in (STUDIO_APP / "Contents/Resources/profiles/BBL", STUDIO_APP / "profiles/BBL"):
        if _has_presets(d):
            return d
    return data


SYSTEM_DIR = find_system_dir()


class PresetError(RuntimeError):
    """A preset can't be turned into something safe to slice with."""


@dataclass
class Preset:
    name: str
    kind: str
    path: Path
    source: str  # "system" or "user"
    data: dict


def _load_json(p: Path) -> dict:
    with open(p, encoding="utf-8") as f:
        return json.load(f)


class PresetLibrary:
    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._presets: dict[str, dict[str, Preset]] = {k: {} for k in KINDS}
        self.reload()

    def reload(self) -> None:
        self._presets = {k: {} for k in KINDS}
        self._machine_keys: dict[str, frozenset[str]] = {}
        self._material_names: dict[str, str] | None = None
        for kind in KINDS:
            for p in sorted((SYSTEM_DIR / kind).glob("*.json")):
                try:
                    d = _load_json(p)
                except Exception:
                    continue
                name = d.get("name", p.stem)
                self._presets[kind][name] = Preset(name, kind, p, "system", d)
        # A user preset must not replace a system preset, including a parent or template.
        try:
            accounts = sorted(USER_DIR.iterdir()) if USER_DIR.exists() else []
        except OSError:  # macOS denied access; the system presets still work
            accounts = []
        if accounts:
            for acct in accounts:
                for kind in KINDS:
                    for p in sorted((acct / kind).glob("*.json")):
                        try:
                            d = _load_json(p)
                        except Exception:
                            continue
                        name = d.get("name", p.stem)
                        existing = self._presets[kind].get(name)
                        if existing and existing.source == "system":
                            continue
                        self._presets[kind][name] = Preset(name, kind, p, "user", d)

    # ---- lookup -------------------------------------------------------------
    def get(self, kind: str, name: str) -> Preset:
        try:
            return self._presets[kind][name]
        except KeyError:
            raise KeyError(f"No {kind} preset named {name!r}") from None

    _META = ("name", "inherits", "include", "instantiation", "type", "from", "setting_id", "filament_id",
             "description", "compatible_printers", "compatible_prints")

    def _merge(self, kind: str, name: str, stack: tuple[str, ...] = ()) -> dict:
        """Parent (with its own includes), then each include in order, then the preset's own keys."""
        if name in stack:
            raise PresetError(f"Preset loop: {' -> '.join((*stack, name))}")
        stack = (*stack, name)
        d = self.get(kind, name).data
        merged: dict = {}
        if d.get("inherits"):
            merged.update(self._merge(kind, d["inherits"], stack))
        includes = d.get("include") or []
        for inc in [includes] if isinstance(includes, str) else includes:
            if inc not in self._presets[kind]:
                raise PresetError(f"{name!r} needs the template {inc!r}, which isn't in {SYSTEM_DIR}. Not slicing with "
                                  "an incomplete preset; open Bambu Studio once so it repairs its presets.")
            merged.update({k: v for k, v in self._merge(kind, inc, stack).items() if k not in self._META})
        merged.update(d)
        return merged

    def resolve(self, kind: str, name: str) -> dict:
        """Return the fully-merged settings dict for a preset."""
        merged = self._merge(kind, name)
        merged.pop("include", None)
        top = self.get(kind, name)
        merged["name"] = name
        merged["inherits"] = ""
        merged["from"] = "system" if top.source == "system" else "User"
        merged["instantiation"] = "true"
        merged.setdefault("type", kind)
        if kind == "machine":
            self.check_machine(merged)
        elif top.source == "user":
            # A material can inherit Studio's filament scripts, but a custom preset must
            # not introduce commands of its own, even during settings-only CLI exports.
            base = top
            while base.source == "user" and base.data.get("inherits"):
                base = self.get(kind, base.data["inherits"])
            system = self._merge(kind, base.name) if base.source == "system" else {}
            for key, value in merged.items():
                if ("gcode" in key.lower() or "post_process" in key.lower()) and value != system.get(key):
                    if value and value != [""]:
                        raise PresetError(f"Custom {key} in {name!r}. Review this preset in Studio first.")
        return merged

    def generic_start_gcode(self) -> set[str]:
        """Start G-code of the abstract base presets: placeholders no real printer should be sent."""
        return {pr.data["machine_start_gcode"].strip() for pr in self._presets["machine"].values()
                if pr.name.startswith("fdm_") and (pr.data.get("machine_start_gcode") or "").strip()}

    def check_machine(self, data: dict) -> None:
        code = data.get("machine_start_gcode")
        code = (code[0] if isinstance(code, list) and code else code or "").strip()
        if not code or code in self.generic_start_gcode():
            raise PresetError(f"The preset {data.get('name')!r} came out without this printer's own start G-code. "
                              "Refusing to slice: the generic one is for a different kind of machine.")

    def is_x2d(self, name: str | None) -> bool:
        """A concrete local Bambu X2D machine preset. Archive labels alone are insufficient."""
        preset = self._presets["machine"].get(name)
        return bool(preset and preset.source == "system" and preset.data.get("instantiation") == "true"
                    and self._inherited("machine", name, "printer_model") == "Bambu Lab X2D")

    def standard_x2d(self, name: str | None) -> str | None:
        """The Bambu X2D preset that `name` is, or that the user's own printer preset is based on."""
        seen = set()
        while name and name not in seen:
            if self.is_x2d(name):
                return name
            seen.add(name)
            preset = self._presets["machine"].get(name)
            name = preset.data.get("inherits") if preset and preset.source == "user" else None
        return None

    def trusted_machine(self, name: str) -> dict:
        if not self.is_x2d(name):
            raise PresetError(f"{name!r} is not an installed Bambu X2D machine preset. "
                              "Use change_presets to choose a standard X2D nozzle size.")
        settings = self.resolve("machine", name)
        if (not settings.get("printer_variant") or settings.get("nozzle_diameter") != [settings["printer_variant"]] * 2
                or not all(settings.get(k) for k in ("machine_start_gcode", "machine_end_gcode",
                                                      "change_filament_gcode", "extruder_printable_area",
                                                      "extruder_printable_height"))):
            raise PresetError(f"Incomplete X2D system preset {name!r}. Repair the local Studio installation.")
        return settings

    # Settings that describe the printer or the spool, or that Studio works out by itself. Everything else that
    # isn't part of the printer preset or a script is the user's to change, as it is in Studio.
    MANAGED = frozenset("""
        ams_filament_load_time_ams ams_filament_load_time_ams_lite ams_filament_load_time_n3f_s
        ams_filament_unload_time_ams ams_filament_unload_time_ams_lite ams_filament_unload_time_n3f_s ams_nozzle_idx
        aux_fan_independent_control aux_fan_standard_side bed_heat_soak_area compatible_printers
        compatible_printers_condition default_ams_type default_filament_profile default_print_profile
        enable_filament_dynamic_map filament_diameter filament_diameter_map filament_extruder_compatibility
        filament_extruder_variant filament_id filament_is_mixed filament_mixed_components filament_mixed_gradient
        filament_mixed_gradient_curve filament_mixed_gradient_per_part filament_mixed_gradient_range
        filament_mixed_sublayer_ratios filament_nozzle_map filament_printable filament_settings_id filament_type
        filament_vendor filament_volume_map filename_format flush_volumes_vector from has_filament_switcher include
        inherits inherits_group instantiation name print_compatible_printers print_extruder_id print_extruder_variant
        print_settings_id setting_id start_end_points sync_auxiliary_fan_to_second_fan thumbnail_size type
        use_firmware_retraction use_relative_e_distances version wrapping_detection_layers
        """.split())

    def why_not_editable(self, key: str, printer: str) -> str | None:
        """None if the user may change this setting, else the reason."""
        if printer not in self._machine_keys:
            try:
                self._machine_keys[printer] = frozenset(self._merge("machine", printer))
            except (PresetError, KeyError):  # not installed here; slicing needs an installed X2D preset anyway
                self._machine_keys[printer] = frozenset()
        if key in self._machine_keys[printer]:
            return "belongs to the printer preset, which this connector leaves as Bambu ships it"
        if key in self.MANAGED:
            return "is set by Bambu Studio or by the printer and filament presets"
        return None

    def check_project(self, settings: dict) -> None:
        """Revalidate the materialized settings, including those from imported archives."""
        name = settings.get("printer_settings_id")
        if not isinstance(name, str):
            raise PresetError("Missing X2D machine identity. Convert the project with change_presets.")
        machine = self.trusted_machine(name)

        def canonical(value):
            if isinstance(value, list):
                return [canonical(v) for v in value]
            # Some Studio releases trim trailing spaces from point coordinates.
            return value.replace("\r\n", "\n").strip() if isinstance(value, str) else value

        def require(key: str, expected) -> None:
            if key not in settings or canonical(settings[key]) != canonical(expected):
                raise PresetError(f"{key} differs from the installed X2D presets. "
                                  "Review custom settings in Studio or rebuild with change_presets.")

        for key in ("printer_model", "printer_variant", "printable_area", "printable_height", "bed_exclude_area",
                    "extruder_printable_area", "extruder_printable_height", "extruder_type", "extruder_offset",
                    "extruder_variant_list", "nozzle_diameter", "physical_extruder_map", "printer_extruder_id",
                    "printer_extruder_variant", "master_extruder_id"):
            require(key, machine[key])
        for key, value in machine.items():
            if "gcode" in key or key.startswith(("machine_max_", "machine_min_")):
                require(key, value)

        process = settings.get("print_settings_id")
        if not self.fits_printer("process", process, name):
            raise PresetError(f"Unknown or incompatible print preset {process!r}. Use change_presets.")
        process_data = self.resolve("process", process)
        for key in ("print_extruder_id", "print_extruder_variant"):
            require(key, process_data[key])

        filaments = settings.get("filament_settings_id")
        if not isinstance(filaments, list) or not filaments:
            raise PresetError("No material presets. Use change_presets to specify filaments.")
        for filament in filaments:
            if not self.fits_printer("filament", filament, name):
                raise PresetError(f"Unknown or incompatible filament preset {filament!r}. Use change_presets.")
        materials = [self.resolve("filament", f) for f in filaments]
        for key in ("filament_start_gcode", "filament_end_gcode", "filament_type"):
            require(key, [f[key][0] for f in materials])
        require("filament_ids", [f.get("filament_id", "") for f in materials])
        variants = [v for f in materials for v in f["filament_extruder_variant"]]
        require("filament_extruder_variant", variants)
        require("filament_self_index", [str(i) for i, f in enumerate(materials, 1)
                                        for _ in f["filament_extruder_variant"]])
        for key in ("nozzle_temperature", "nozzle_temperature_initial_layer", "filament_max_volumetric_speed"):
            if not isinstance(settings.get(key), list) or len(settings[key]) != len(variants):
                raise PresetError(f"Invalid {key} array for these materials. Rebuild with change_presets.")
        for key, value in settings.items():
            if (("gcode" in key.lower() or "post_process" in key.lower()) and key not in machine and key not in
                    ("filament_start_gcode", "filament_end_gcode", "gcode_add_line_number") and value):
                raise PresetError(f"Unverified custom {key} in project. Review it in Studio or use change_presets.")

        flows = settings.get("nozzle_volume_type")
        if not isinstance(flows, list) or len(flows) != 2 or any(
            f"{kind} {flow}" not in variants.split(",")
            for kind, flow, variants in zip(machine["extruder_type"], flows, machine["extruder_variant_list"])
        ):
            raise PresetError("Unsupported hotend configuration for this X2D nozzle size.")
        stats = [f"{v}#1" for v in flows]
        for key, value in {
            "extruder_nozzle_diameter": machine["nozzle_diameter"], "extruder_nozzle_volume_type": flows,
            "extruder_nozzle_slot": ["0", "1"], "extruder_nozzle_count": ["1", "1"],
            "extruder_nozzle_stats": stats, "extruder_nozzle_stats_new": stats,
        }.items():
            # Missing declarations can be synthesized from the verified geometry when slicing.
            if settings.get(key) not in (None, []):
                require(key, value)
        count = len(materials)
        if (not isinstance(settings.get("filament_colour"), list)
                or len(settings["filament_colour"]) != count
                or not isinstance(settings.get("flush_volumes_matrix"), list)
                or len(settings["flush_volumes_matrix"]) != 2 * count * count):
            raise PresetError("Missing material colours or purge volumes. Rebuild with change_presets.")

    def flattened_path(self, kind: str, name: str, overrides: dict | None = None) -> Path:
        data = self.resolve(kind, name)
        if overrides:
            data.update({k: v for k, v in overrides.items()})
        # Immutable, content-addressed entries isolate overrides, punctuation and simultaneous clients.
        payload = json.dumps(data, indent=1).encode("utf-8")
        out = self.cache_dir / kind / f"{hashlib.sha256(payload).hexdigest()}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        if out.is_file() and out.read_bytes() == payload:
            return out
        with tempfile.NamedTemporaryFile(dir=out.parent, delete=False) as f:
            tmp = Path(f.name)
            try:
                f.write(payload)
                f.flush()
                tmp.replace(out)
            finally:
                tmp.unlink(missing_ok=True)
        return out

    # ---- listing ------------------------------------------------------------
    def visible(self, kind: str, printer: str | None = None) -> list[Preset]:
        """Presets a person would see in the dropdown (instantiable, compatible)."""
        out = []
        for pr in self._presets[kind].values():
            if pr.source == "system" and pr.data.get("instantiation") != "true":
                continue
            if printer and kind != "machine":
                compat = self._compatible_printers(kind, pr.name)
                if compat and printer not in compat:
                    continue
            out.append(pr)
        return sorted(out, key=lambda p: (p.source != "user", p.name))

    def find(self, kind: str, name: str, printer: str | None = None) -> str:
        """Exact preset name for `name`, which may leave out the printer suffix ("Bambu PETG HF")."""
        if name in self._presets[kind] and (not printer or kind == "machine" or self.fits_printer(kind, name, printer)):
            return name
        options = [p.name for p in self.visible(kind, printer)]
        low = name.lower().strip()
        base = [n for n in options if n.split(" @")[0].lower() == low]
        if len(base) == 1:
            return base[0]
        near = base or [n for n in options if low in n.lower()] or \
            difflib.get_close_matches(name, options, n=6, cutoff=0.4)
        raise KeyError(f"No {kind} preset called {name!r} for {printer or 'this printer'}. Closest: {near[:8]}")

    def has(self, kind: str, name: str | None) -> bool:
        return bool(name) and name in self._presets[kind]

    def filament_by_id(self, filament_id: str, printer: str) -> str | None:
        """The preset for the material code a spool reports (e.g. GFA00 = Bambu PLA Basic)."""
        hits = [p for p in self.visible("filament", printer) if self._inherited("filament", p.name, "filament_id") == filament_id]
        hits.sort(key=lambda p: p.source != "system")
        return hits[0].name if hits else None

    def filament_name(self, filament_id: str) -> str | None:
        """What a material code stands for on any printer ("GFL99" -> "Generic PLA")."""
        if self._material_names is None:
            self._material_names = {}
            for p in sorted(self._presets["filament"].values(), key=lambda p: p.source != "system"):
                code = p.data.get("filament_id")
                if code:
                    self._material_names.setdefault(code, p.name.split(" @")[0])
        return self._material_names.get(filament_id)

    def same_filament(self, name: str, printer: str) -> str | None:
        """The same material's preset for another printer ("Bambu PLA Matte @BBL P1S" -> "... @BBL X2D ...")."""
        try:
            return self.find("filament", name.split(" @")[0], printer)
        except KeyError:
            return None

    def similar(self, process: str, printer: str) -> str | None:
        """The process preset with the same layer height and kind for another printer."""
        try:
            return self.find("process", process.split(" @")[0], printer)
        except KeyError:
            pass
        height = process.split("mm")[0]
        same = [p.name for p in self.visible("process", printer) if p.name.split("mm")[0] == height]
        return next((n for n in same if "Standard" in n), same[0] if same else None)

    def _inherited(self, kind: str, name: str, key: str):
        cur: str | None = name
        seen = set()
        while cur:
            if cur in seen:
                raise PresetError(f"Preset inheritance loop at {cur!r}")
            seen.add(cur)
            pr = self._presets[kind].get(cur)
            if pr is None:
                return None
            if pr.data.get(key):
                return pr.data[key]
            cur = pr.data.get("inherits") or None
        return None

    def fits_printer(self, kind: str, name: str, printer: str) -> bool:
        if not isinstance(name, str) or name not in self._presets[kind]:
            return False
        pr = self.get(kind, name)
        if pr.source == "system" and pr.data.get("instantiation") != "true":
            return False
        compat = self._compatible_printers(kind, name)
        return not compat or printer in compat

    def _compatible_printers(self, kind: str, name: str) -> list[str]:
        return self._inherited(kind, name, "compatible_printers") or []


def describe_value(v) -> str:
    if isinstance(v, list):
        return v[0] if len(v) == 1 else json.dumps(v)
    return str(v)


if __name__ == "__main__":  # quick manual check
    lib = PresetLibrary(Path(os.environ.get("TMPDIR", "/tmp")) / "bambu_mcp_cache")
    printer = "Bambu Lab X2D 0.4 nozzle"
    print([p.name for p in lib.visible("process", printer)][:10])
    print([p.name for p in lib.visible("filament", printer) if "PLA" in p.name][:10])
