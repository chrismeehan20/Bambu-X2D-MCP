"""Self-check: is everything this server depends on still working, and what changed since it last was?

bambu-mcp leans on things it does not control -- Bambu Studio's command line and menus, Studio's config
folder, and the printer's local-network services (status, camera). A Studio or firmware
update can change any of them. Instead of failing mysteriously, `run()` tests each one, read-only, and says
in plain words what broke, what the user can do, and which part of the code a maintainer (or any Claude
session) would change to adapt.

No uploads or printer controls. The camera is only tested when asked for; the picture is discarded.

After a fully passing run the versions are recorded in .cache/known_good.json. Other tools compare
against that (drift_notes) and add a one-line notice when Bambu Studio or the printer firmware has changed
since, so an update is noticed the first time it matters rather than when something quietly misbehaves.
"""
from __future__ import annotations

import ftplib
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from . import connection, control, mac_permissions, profiles, slicer
from . import printer as prn

OK, WARN, FAIL, SKIP = "ok", "warn", "fail", "skipped"
X2D = "Bambu Lab X2D 0.4 nozzle"


def _c(name: str, status: str, detail: str, fix: str = "", where: str = "") -> dict:
    out = {"check": name, "status": status, "detail": detail}
    if fix:
        out["what_to_do"] = fix
    if where:
        out["code_to_update"] = where
    return out


def _baseline_path(cache: Path) -> Path:
    return cache / "known_good.json"


def load_baseline(cache: Path) -> dict:
    try:
        data = json.loads(_baseline_path(cache).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def drift_notes(cache: Path, studio_version: str | None = None, firmware: dict | None = None) -> list[str]:
    """One-line notices for versions that differ from the last fully passing health check."""
    base = load_baseline(cache)
    if not base:
        return []
    notes = []
    if studio_version and base.get("studio_version") and studio_version != base["studio_version"]:
        notes.append(f"Bambu Studio changed from {base['studio_version']} to {studio_version} since the last "
                     "successful self-check; run health_check once to confirm everything still works.")
    old_fw = base["firmware"].get("printer") if isinstance(base.get("firmware"), dict) else None
    new_fw = (firmware or {}).get("printer")
    if old_fw and new_fw and old_fw != new_fw:
        notes.append(f"Printer firmware changed from {old_fw} to {new_fw} since the last successful self-check; "
                     "run health_check once to confirm status and camera still work.")
    return notes


def run(config: Path, cache: Path, include_camera: bool = False, include_gui: bool = False,
        include_ftps: bool = False) -> dict:
    cfg = {}
    try:
        cfg = connection._config(config)
        may = connection.may_control(cfg)
        include_gui = include_gui and connection.enabled(cfg, "allow_gui")
    except (OSError, RuntimeError, ValueError):  # printer_status below says what's wrong with it
        may = include_gui = False
    checks: list[dict] = [_c("connector", OK, f"Version {connection.version()}. Control of the printer is {'on' if may else 'off'}.")]
    versions: dict = {"studio": None, "firmware": None}
    try:
        versions["studio"] = slicer.studio_version()
    except Exception as e:
        checks.append(_c("studio_version", WARN, f"Cannot read Studio version ({type(e).__name__})."))

    # ---- Bambu Studio app
    if slicer.BAMBU.exists():
        checks.append(_c("studio_app", OK, f"Bambu Studio {versions['studio']} at {slicer.STUDIO_APP}"))
    else:
        checks.append(_c("studio_app", FAIL, "Bambu Studio is not installed (or Spotlight can't find it)",
                         "Install Bambu Studio from https://bambulab.com/en/download/studio",
                         "slicer.py find_studio_app()"))

    # ---- command line (slicing, arranging, orienting all go through it)
    if slicer.BAMBU.exists():
        try:
            if slicer.sandboxed():
                raise slicer.SlicerError(slicer.SANDBOXED)
            missing = slicer.missing_cli_flags()
            # Studio 2.9.2.65 accepts --filament-colour but omits it from --help.
            # Prove the option works by inspecting the resulting setting on a disposable model.
            detail = "Required Studio command-line options are listed"
            if missing == ["--filament-colour"]:
                library = profiles.PresetLibrary(cache / "presets")
                profile = library.trusted_machine(X2D)

                def default(field):
                    value = profile[field]
                    return value[0] if isinstance(value, list) else value

                settings = slicer.generate_settings(
                    library.flattened_path("machine", X2D),
                    library.flattened_path("process", default("default_print_profile")),
                    [library.flattened_path("filament", default("default_filament_profile"))], ["#12AB34"])
                if settings.get("filament_colour") == ["#12AB34"]:
                    missing = []
                    detail += " or verified by a temporary --filament-colour export"
            if missing:
                checks.append(_c("studio_command_line", FAIL, f"Could not verify {', '.join(missing)} in Studio.",
                                 "Check your Studio version and its command-line support.",
                                 "slicer.py REQUIRED_CLI_FLAGS, create_project(), transform_project(), slice_project()"))
            else:
                checks.append(_c("studio_command_line", OK, detail))
        except Exception as e:  # noqa: BLE001
            checks.append(_c("studio_command_line", FAIL, f"Studio CLI check failed: {e}",
                             where="slicer.py missing_cli_flags()"))

    # ---- presets (list_presets / new_project read them)
    try:
        lib = profiles.PresetLibrary(cache / "presets")
        machine = lib.trusted_machine(X2D)
        for kind, key, field in (("process", "default_print_profile", "layer_height"),
                                 ("filament", "default_filament_profile", "nozzle_temperature")):
            name = machine.get(key)
            if isinstance(name, list):
                name = name[0] if name else None
            if not name or not lib.fits_printer(kind, name, X2D):
                raise ValueError(f"The X2D default {kind} profile is missing or incompatible.")
            if not lib.resolve(kind, name).get(field):
                raise ValueError(f"The X2D default {kind} profile has no {field} setting.")
        where = "Studio's data folder" if profiles.STUDIO_DATA in profiles.SYSTEM_DIR.parents else "the app bundle"
        checks.append(_c("x2d_presets", OK, f"Resolved X2D 0.4 mm machine, default process and "
                         f"default filament presets from {where}"))
    except Exception as e:  # noqa: BLE001
        checks.append(_c("x2d_presets", FAIL, str(e), "Open Bambu Studio and check that the X2D presets are installed.",
                         "profiles.py find_system_dir() / resolve()"))

    permissions = _studio_permissions(include_gui)

    # Pairing is local-only. An unpaired server remains useful for preparing and slicing projects.
    report = None
    try:
        report = connection.status(config)
        versions["firmware"] = report.get("firmware")
        fw = (versions["firmware"] or {}).get("printer", "unknown")
        incomplete = list(report.get("missing_fields", []))
        for nozzle in ("main", "auxiliary"):
            fitted = report["nozzles"].get(nozzle) or {}
            if not (fitted.get("diameter_mm") and fitted.get("flow")):
                incomplete.append(f"{nozzle} hotend")
        if incomplete:
            checks.append(_c("printer_status", WARN, f"Incomplete X2D report ({', '.join(incomplete)}).",
                             "Preflight cannot verify missing values. Check the printer screen."))
        else:
            checks.append(_c("printer_status", OK, f"Paired X2D responded with a complete report (firmware {fw})."))
    except connection.ConfigurationError as e:
        checks.append(_c("printer_status", WARN, str(e), "You can still prepare and slice projects offline."))
    except (prn.IdentityError, prn.AuthenticationError, TimeoutError) as e:
        checks.append(_c("printer_status", FAIL, str(e)))
    except connection.Unreachable as e:
        checks.append(_c("printer_status", FAIL, str(e)))
    except OSError as e:
        checks.append(_c("printer_status", FAIL, f"Cannot reach the paired X2D ({type(e).__name__}).",
                         "Check printer.ip and Wi-Fi. " + mac_permissions.advice("Local Network")))
    except Exception as e:
        checks.append(_c("printer_status", FAIL, f"Could not read the X2D report ({type(e).__name__})."))

    checks.append(_studio_window(include_gui, report=report, permissions=permissions))
    if may:
        checks.append(_control(report, include_gui, cfg, permissions))
        checks.append(_print_confirmation(cfg, include_gui))
    if include_ftps:
        checks.append(_ftps(config, cfg, report))
    else:
        checks.append(_c("printer_ftps", SKIP, "File server login check was not requested."))
    if include_camera:
        try:
            connection.camera(config)
            checks.append(_c("printer_camera", OK, "Camera picture received and discarded."))
        except (connection.ConfigurationError, prn.CameraOff, prn.IdentityError, prn.AuthenticationError) as e:
            checks.append(_c("printer_camera", FAIL, str(e)))
        except prn.NoCameraFrame:
            checks.append(_c("printer_camera", FAIL, "No usable live frame arrived within the camera check budget.",
                             "Close other camera viewers, check LAN Only Liveview and try a fresh picture. "
                             "If the camera stays unavailable, check the bed another way."))
        except Exception as e:
            checks.append(_c("printer_camera", FAIL, f"Camera check failed ({type(e).__name__}).",
                             "Check LAN Only Liveview and close other viewers before retrying."))
    else:
        checks.append(_c("printer_camera", SKIP, "Camera check was not requested."))
    # Informational for an unpaired printer, offline operation and direct Developer Mode.
    # Only the regular-mode control check depends on these permissions.
    return {**_finish(checks, versions, cache), "studio_permissions": permissions}


def _studio_permissions(include_gui: bool) -> dict:
    """Preflight independently of printer reachability, Studio windows and Automation."""
    if not include_gui or sys.platform != "darwin":
        return {"status": SKIP, "owner": None, "accessibility": None, "screen_recording": None}
    try:
        from .mac_desk import MacDesk
        desk = MacDesk()
    except Exception:
        # The host can still be identified if native support is not installed.
        return mac_permissions.preflight(None, None)
    return mac_permissions.preflight(getattr(desk, "ax", None), getattr(desk, "quartz", None))


def _studio_window(include_gui: bool, *, report=None, permissions=None) -> dict:
    key = "studio_window"
    if not include_gui:
        return _c(key, SKIP, "Studio window checks are disabled for this request or by allow_gui.")
    try:
        from .mac_desk import MacDesk
        deadline = time.monotonic() + 8
        running = slicer.studio_gui_instances()
        if not running:
            return _c(key, SKIP, "Open Studio to check the running window.")
        desk = MacDesk()
        pids = desk.health_pids(pid for pid, _ in running)
        if not pids:
            return _c(key, WARN, "No visible Studio document without a blocking dialog could be verified.",
                      "Show the Studio window and check for an open prompt.")
        # During a confirmed active print only, the matching background document is
        # useful even if Studio is too busy to service an optional menu query.
        active = None
        if (len(running) == len(pids) == 1 and report and report.get("identity_verified") is True
                and report.get("model") == "X2D" and report.get("state") == "RUNNING"
                and permissions and permissions.get("accessibility") is True
                and permissions.get("screen_recording") is True):
            active = desk.background_job_window(pids[0], report.get("job"))
        # A stale background project must not mask an accessible document.
        # Cap both the number of probes and their combined elapsed time.
        candidates = pids[:3]
        for index, pid in enumerate(candidates):
            limit = min(deadline, time.monotonic() + 4) if index + 1 < len(candidates) else deadline
            if active:
                limit = min(limit, time.monotonic() + 3)
            g = slicer.gui_check(pid, deadline=limit)
            if g.get("automation_allowed") is False:
                return _c(key, WARN, "macOS denied access to Studio’s open window.",
                          mac_permissions.advice(g.get("permission", "Accessibility and Automation")))
            if g.get("open_project_item"):
                if g.get("verified_process"):
                    return _c(key, OK, "System Events verified the Studio process. Accessibility found the enabled Open Project menu.")
                if g.get("via_accessibility"):
                    detail = ("System Events did not respond. Automation remains unverified." if g.get("timed_out")
                              else "System Events reported no windows.")
                    return _c(key, OK, f"Accessibility found the Open Project menu. {detail}")
                return _c(key, OK, "Automation allowed and Open Project menu found.")
            if (active and g.get("menu_timeout") and g.get("automation_allowed") is True
                    and desk.background_job_window(pid, report["job"]) == active):
                return {**_c(key, SKIP, "Studio's background window matches the running X2D job. "
                             "Studio did not answer the menu check. Open Project remains unverified.",
                             "Leave the print running. Check the menu again when Studio is responsive."),
                        "active_job_visible": True, "menu_verified": False}
            if time.monotonic() >= deadline:
                break
    except Exception as exc:
        return _c(key, WARN, f"Could not inspect Studio ({type(exc).__name__}).")
    if g.get("menu_timeout"):
        return _c(key, WARN, "System Events verified Studio, but its Accessibility menu did not respond in time.",
                  "Check the Studio window for prompts when convenient. This read-only check leaves focus alone.")
    if g.get("via_accessibility") and g.get("windows"):
        return _c(key, WARN, "Accessibility found Studio's window but could not verify an enabled Open Project command.",
                  "Check Studio's File menu and any open dialogs.")
    if g.get("automation_allowed") is not True:
        detail = "Studio did not respond in time." if g.get("timed_out") else "Studio’s window could not be inspected."
        return _c(key, WARN, detail, "Bring the intended Studio window to the front, check for a prompt and retry the health check.")
    return _c(key, WARN, "Studio’s Open Project menu item could not be confirmed.",
              "Check the File menu. Files may open in a second Studio window.")


def _ftps(config: Path, cfg: dict, report: dict | None) -> dict:
    """Only log in to the paired file server when the current X2D explicitly allows direct control."""
    key = "printer_ftps"
    if not report or report.get("identity_verified") is not True or report.get("model") != "X2D":
        return _c(key, SKIP, "A verified X2D status is required before testing the file server.")
    if report.get("only_bambu_apps_may_control") is not False or report.get("missing_fields"):
        return _c(key, SKIP, "The file server check requires a complete Developer Mode report.")
    try:
        binding = connection.control_binding(cfg)
        if not binding or binding != connection.control_binding(connection._config(config)):
            return _c(key, FAIL, "Pairing changed during the check. Run the check again.")
        device = connection.printer_conn(config)
        paired = cfg["printer"]
        if (device.serial != paired["paired_serial"] or device.mqtt_sha256 != paired["mqtt_sha256"].lower()
                or binding != connection.control_binding(connection._config(config))):
            return _c(key, FAIL, "Printer identity changed before login. Check the pairing.")
        # The same implicit-TLS handshake, certificate pin and login as an upload. No data channel.
        control._FileServer(device, timeout=8.0).close()
    except prn.IdentityError:
        return _c(key, FAIL, "The file server did not match the paired certificate. Verify the printer in person.")
    except (ftplib.error_perm, prn.AuthenticationError):
        return _c(key, FAIL, "File server login or private transfer setup was refused. Check the paired access code.")
    except (OSError, EOFError, RuntimeError, ValueError, ftplib.Error) as error:
        return _c(key, FAIL, f"Could not verify file server login ({type(error).__name__}).",
                  "Check the pairing and file server availability on the printer's network.")
    return _c(key, OK, "Certificate and file server login verified. No files listed or uploaded.")


def _print_confirmation(cfg: dict, include_gui: bool) -> dict:
    if not connection.needs_local_confirmation(cfg, "confirm_print_on_mac"):
        return _c("print_confirmation", OK, "Approve each print in chat. No separate Mac dialog is enabled.")
    if not include_gui or sys.platform != "darwin":
        return _c("print_confirmation", WARN, "Local print confirmation is enabled but the Mac dialog is unavailable.",
                  "Enable allow_gui on macOS or set confirm_print_on_mac to false for chat approval.")
    return _c("print_confirmation", OK, "Starting a print requires a second confirmation on the Mac.")


def _control(report: dict | None, include_gui: bool, cfg: dict | None = None,
             permissions: dict | None = None) -> dict:
    """Which way prints can be started and stopped. Presses and sends nothing."""
    if report is None:
        return _c("printer_control", SKIP, "Needs the printer's status first.")
    if report.get("missing_fields"):
        return _c("printer_control", WARN, "The status report is incomplete. Check the printer screen.")
    mode = report.get("only_bambu_apps_may_control")
    if type(mode) is not bool:
        return _c("printer_control", WARN, "The printer didn't report a valid control mode. Check the printer screen.")
    if not mode:
        if report.get("usb_drive") is not True:
            return _c("printer_control", WARN, "Direct control reported. Starting a print requires a confirmed USB drive.",
                      "Check the USB drive and refresh the status.")
        return _c("printer_control", OK, "The printer reports direct control and a USB drive. No command was sent.")
    if sys.platform != "darwin" or not include_gui:
        return _c("printer_control", WARN, "The printer takes commands only from Bambu's apps, and Studio can't be used from here.")
    try:
        name = connection.studio_name(cfg or {})
        permissions = permissions or _studio_permissions(include_gui)
        missing = mac_permissions.missing(permissions)
    except Exception as e:  # noqa: BLE001
        return _c("printer_control", FAIL, str(e))
    if permissions["status"] == "unavailable":
        return _c("printer_control", FAIL, "Could not verify Studio control permissions.", " ".join(missing))
    if missing:
        return _c("printer_control", WARN, "The printer takes commands only from Bambu's apps, so Studio's buttons have to be "
                  "pressed. macOS doesn't allow that yet.", " ".join(missing))
    target = "its configured name" if name else "its serial number (or configure --studio-name)"
    return _c("printer_control", OK, f"Accessibility and screen recording available. Studio must identify this printer by {target}.")


def _finish(checks: list[dict], versions: dict, cache: Path) -> dict:
    statuses = {c["status"] for c in checks}
    overall = FAIL if FAIL in statuses else WARN if WARN in statuses else OK
    prev = load_baseline(cache)
    changed = drift_notes(cache, versions.get("studio"), versions.get("firmware"))
    by_name = {c["check"]: c["status"] for c in checks}
    local_ok = all(by_name.get(k) == OK for k in ("studio_app", "studio_command_line", "x2d_presets"))
    out = {"overall": overall, "checks": checks, "versions": versions,
           "capabilities": {"local_slicer": OK if local_ok else FAIL,
                            "printer_status": by_name.get("printer_status", SKIP),
                            "printer_control": by_name.get("printer_control", SKIP),
                            "print_confirmation": by_name.get("print_confirmation", SKIP),
                            "ftps": by_name.get("printer_ftps", SKIP),
                            "camera": by_name.get("printer_camera", SKIP),
                            "studio_window": by_name.get("studio_window", SKIP)}}
    if changed:
        out["changed_since_last_good"] = changed
    if prev:
        out["last_good_check"] = prev.get("checked_at")
    # Keep the last complete baseline when pairing, network or preset checks are inconclusive.
    if overall == OK and not any(c.get("menu_verified") is False for c in checks):
        base = {"studio_version": versions.get("studio") or prev.get("studio_version"),
                "firmware": versions.get("firmware") or prev.get("firmware"),
                "checked_at": time.strftime("%Y-%m-%d %H:%M")}
        try:
            cache.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=cache, delete=False) as tmp:
                temp = Path(tmp.name)
                try:
                    json.dump(base, tmp, indent=2)
                    tmp.flush()
                    os.replace(temp, _baseline_path(cache))
                finally:
                    temp.unlink(missing_ok=True)
            out["baseline_updated"] = True
        except OSError:
            pass
    return out
