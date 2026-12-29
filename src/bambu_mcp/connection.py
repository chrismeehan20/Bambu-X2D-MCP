"""Local X2D pairing and access. Only a person at a terminal can choose which printer to trust, or allow commands to it."""
from __future__ import annotations

import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path

from . import debuglog, mac_permissions, printer as prn


class ConfigurationError(RuntimeError):
    """An action in the user's local config or an interactive pairing is necessary."""


_NO_ANSWER = {errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ENETDOWN}
_CAMERA_WAIT = 3.0
_CAMERA_BUDGET = 22.0
_CAMERA_ATTEMPTS = (7.0, 10.0)
_CAMERA_COOLDOWN = 0.5
HOME = Path(__file__).resolve().parents[2]
FEATURES = {"allow_discovery": "finding the printer on the network", "allow_camera": "camera pictures",
            "allow_gui": "opening files in Bambu Studio"}


def enabled(cfg: dict, feature: str) -> bool:
    """Only the three convenience features default to on. Control always requires a positive choice."""
    return cfg.get(feature, feature in FEATURES) is True


def how_to_pair() -> str:
    return f"In Terminal, run:  cd {shlex.quote(str(HOME))} && .venv/bin/python run_server.py --pair"


@dataclass(frozen=True)
class Device:
    ip: str
    serial: str
    code: str = field(repr=False)
    mqtt_sha256: str
    camera_sha256: str
    allow_discovery: bool


def _config(path: Path) -> dict:
    if path.is_symlink():
        raise ConfigurationError("Use a regular config.json file, not a symbolic link.")
    if not path.exists():
        return {}
    # Never follow a symlink when tightening permissions or replacing local secrets.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as src:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ConfigurationError("Use a private, regular config.json owned by your account.")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        try:
            data = json.load(src)
        except (UnicodeError, ValueError):
            raise ConfigurationError("Fix the JSON syntax in config.json.") from None
    if not isinstance(data, dict) or not isinstance(data.get("printer", {}), dict):
        raise ConfigurationError("Use the printer object shown in config.json.example.")
    if isinstance(data.get("watch_webhook"), str):
        debuglog.add_secret(data["watch_webhook"])
    return data


@contextmanager
def _locked(path: Path, *, camera: bool = False, deadline: float | None = None):
    """Serialize independent MCP clients without blocking configuration changes during a camera read."""
    path.parent.mkdir(parents=True, exist_ok=True)
    name = ".camera.lock" if camera else ".printer.lock"
    flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path.with_name(name), flags, 0o600), "w") as lock:
        st = os.fstat(lock.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or st.st_nlink != 1:
            raise ConfigurationError(f"Use a private, regular {name} owned by your account.")
        if camera:
            end = time.monotonic() + _CAMERA_WAIT
            if deadline is not None:
                end = min(end, deadline)
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    left = end - time.monotonic()
                    if left <= 0:
                        raise RuntimeError("Another connector client is reading the camera. Try again shortly.") from None
                    time.sleep(min(.05, left))
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _write(path: Path, cfg: dict) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as tmp:
        temp = Path(tmp.name)
        try:
            os.fchmod(tmp.fileno(), 0o600)
            json.dump(cfg, tmp, indent=2)
            tmp.write("\n")
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)


def _update(path: Path, previous: dict, device: Device, *, pairing: bool = False, typed_code: bool = False,
            forget: bool = False, camera: bool = False) -> bool:
    """Serialize DHCP updates and enrollment across agents. Never overwrite concurrent edits."""
    with _locked(path):
        cfg = _config(path)
        if cfg != previous:
            if pairing:
                raise ConfigurationError("config.json changed during pairing. Check it and pair again.")
            return False
        if forget:
            cfg["printer"] = {}
        p = cfg.setdefault("printer", {})
        p["ip"] = device.ip
        if pairing:
            # Approval applies only to this printer. Re-pairing also voids pending print offers,
            # even when both certificates remained the same.
            same = p.get("paired_serial") == device.serial and str(p.get("mqtt_sha256")).lower() == device.mqtt_sha256.lower()
            if not same and "allow_control" in cfg:
                cfg["allow_control"] = False
            if not same:
                p.pop("studio_name", None)
            if p.get("paired_serial") and p.get("paired_serial") != device.serial:
                p.pop("access_code", None)
            cfg["control_epoch"] = os.urandom(16).hex()
            p.update(serial=device.serial, paired_serial=device.serial, mqtt_sha256=device.mqtt_sha256,
                     camera_sha256=device.camera_sha256)
            if typed_code:
                p["access_code"] = device.code
        elif p.get("paired_serial") != device.serial or str(p.get("mqtt_sha256")).lower() != device.mqtt_sha256.lower():
            return False
        elif camera or not p.get("camera_sha256"):
            p["camera_sha256"] = device.camera_sha256
        _write(path, cfg)
        return True


def _address(ip: str) -> str:
    if not isinstance(ip, str):
        raise ConfigurationError("Use the printer's numeric LAN IPv4 address.")
    try:
        addr = ipaddress.IPv4Address(ip)
    except (ipaddress.AddressValueError, TypeError):
        raise ConfigurationError("Use the printer's numeric LAN IPv4 address.") from None
    if not any(addr in ipaddress.ip_network(n) for n in
               ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16")):
        raise ConfigurationError("The printer address must be a local private or link-local IPv4 address.")
    return str(addr)


def _serial(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"20P[A-Z0-9]{4,29}", value.strip().upper()):
        raise ConfigurationError("Set printer.serial to the X2D serial from the touchscreen (starts with 20P).")
    return value.strip().upper()


@cache
def version() -> str:
    """Keep the version loaded at startup even if the files are upgraded underneath a running client."""
    try:
        return tomllib.loads((HOME / "pyproject.toml").read_text())["project"]["version"]
    except (OSError, ValueError, KeyError):
        from importlib.metadata import PackageNotFoundError, version as installed
        try:
            return installed("bambu-x2d-mcp")
        except PackageNotFoundError:
            return "unknown"


def may_control(cfg: dict) -> bool:
    """Off unless a person turned it on."""
    return cfg.get("allow_control") is True


def needs_local_confirmation(cfg: dict, setting: str) -> bool:
    """Chat by default. Preserve explicit opt-ins and refuse to interpret malformed values as consent."""
    return cfg.get(setting, False) is not False


def set_chat_only(path: Path) -> None:
    """Update an existing installation without changing its printer, permissions or client registrations."""
    with _locked(path):
        cfg = _config(path)
        if needs_local_confirmation(cfg, "confirm_print_on_mac") or needs_local_confirmation(cfg, "confirm_custom_gcode"):
            cfg["control_epoch"] = os.urandom(16).hex()
        cfg.update(confirm_print_on_mac=False, confirm_custom_gcode=False)
        _write(path, cfg)
    print("Print starts and custom G-code imports now use chat approval. Printer control permissions are unchanged.")


def control_binding(cfg: dict) -> str | None:
    """Bind a pending command to one paired identity and permission epoch, independent of DHCP."""
    p = cfg.get("printer", {})
    serial, pin = p.get("paired_serial"), p.get("mqtt_sha256")
    if not serial or not prn.valid_pin(pin) or (p.get("serial") and _serial(p["serial"]) != serial):
        return None
    identity = json.dumps([_serial(serial), pin.lower(), p.get("studio_name"), cfg.get("control_epoch"),
                           needs_local_confirmation(cfg, "confirm_print_on_mac"), enabled(cfg, "allow_gui")])
    return hashlib.sha256(identity.encode()).hexdigest()


def studio_name(cfg: dict) -> str:
    """Optional unique display name from Studio's own printer selector."""
    name = cfg.get("printer", {}).get("studio_name", "")
    if not isinstance(name, str) or (name and (not name.isprintable() or not 3 <= len(name.strip()) <= 80)):
        raise ConfigurationError("Set a unique Studio printer name of 3 to 80 printable characters.")
    name = name.strip()
    normalized = " ".join(name.casefold().split())
    if (re.fullmatch(r"(?:bambu(?: lab)? )?x2d(?: printer)?", normalized)
            or normalized in {"printer", "send", "send print job", "bambu studio", "device", "idle", "running",
                              "finished", "failed", "offline", "disconnected", "not connected", "preparing", "slicing",
                              "printing", "paused", "print finished", "printing failed", "pause", "resume", "stop"}
            or re.fullmatch("20p[a-z0-9]{4,29}", normalized)):
        raise ConfigurationError("Use a unique printer name, not the model or a Studio menu label.")
    return name


def set_studio_name(path: Path, name: str) -> None:
    """Register an exact, user-verified Studio name for the paired printer."""
    if not at_terminal():
        raise ConfigurationError("Setting the Studio printer name needs a person at a terminal.")
    before = _config(path)
    binding = control_binding(before)
    if not binding:
        raise ConfigurationError("Pair an X2D before setting its Studio name. " + how_to_pair())
    name = studio_name({"printer": {"studio_name": name}})
    if name:
        print(f"Check that Studio shows {name!r} only for X2D {before['printer']['paired_serial']}.")
        if not _yes("Use this exact name to identify the printer in Studio? [y/N] "):
            print("Nothing was changed.")
            return
    with _locked(path):
        cfg = _config(path)
        if control_binding(cfg) != binding:
            raise ConfigurationError("Pairing changed while setting the printer name. Try again.")
        if name:
            cfg["printer"]["studio_name"] = name
        else:
            cfg["printer"].pop("studio_name", None)
        cfg["control_epoch"] = os.urandom(16).hex()
        _write(path, cfg)
    print("Studio printer name saved." if name else "Studio printer name cleared.")


def set_control(path: Path, on: bool, remember_no: bool = False) -> None:
    """Allow or forbid commands to the printer. Only from a terminal, so that an assistant can't do it by itself."""
    if not at_terminal():
        raise ConfigurationError("Turning control on or off needs a person at a terminal.")
    binding = None
    if on:
        before = _config(path)
        binding = control_binding(before)
        if not binding:
            raise ConfigurationError("Pair an X2D before enabling control. " + how_to_pair())
        print(f"Allow connected assistants to control X2D {before['printer']['paired_serial']}? This is optional.\n"
              "  - This includes starting and stopping prints, changing temperatures, fans and loading filament.\n"
              "  - Review the pre-print check, verify the physical plate and confirm the job before it starts.\n"
              "  - A camera can miss small things. Check the plate if the view is unclear and watch the first layer.\n"
              "  - Studio can briefly take focus. BBL preset updates require a separate Install or Cancel choice in chat.\n"
              "  - Stopping from the chat needs this Mac and the network. The printer's own screen always works.")
        if not needs_local_confirmation(before, "confirm_print_on_mac"):
            print("  - Chat-only print confirmation is enabled. No separate approval will appear on the Mac.")
        else:
            print("  - Starting a print also requires a confirmation on this Mac (allow_gui must be on).")
        on = _yes("Turn it on? [y/N] ")
        if not on and not remember_no:
            print("Nothing was changed.")
            return
    with _locked(path):
        cfg = _config(path)
        if binding is not None and control_binding(cfg) != binding:
            raise ConfigurationError("The paired printer or its permissions changed. Check it and try again.")
        if not on:
            cfg["control_epoch"] = os.urandom(16).hex()
        cfg["allow_control"] = on
        _write(path, cfg)
    print("Control is on. Turn it off with:  .venv/bin/python run_server.py --control off" if on else "Control is off.")


class Unreachable(ConnectionError):
    """The printer couldn't be reached, in words that say what to try."""


def _why_unreachable(ip: str, e: OSError, in_terminal: bool = False) -> str | None:
    """What a failed connection says about the cause, or None if the error already speaks for itself."""
    silent = e.errno in _NO_ANSWER or str(e) == "timed out"
    if isinstance(e, Unreachable) or not (silent or isinstance(e, ConnectionRefusedError)):
        return None
    same = "Compare the Wi-Fi name and the address on the printer's screen with this Mac's."
    if isinstance(e, ConnectionRefusedError):
        return (f"{ip} refused the connection. Either the printer has another address now, or it's on another network, such as "
                f"guest Wi-Fi, and the router blocks the way. {same}")
    detail = f"No answer from {ip}. Check that the printer is on. {same}"
    if not in_terminal:
        detail += " If they match, macOS may be blocking access. " + mac_permissions.advice("Local Network")
    return detail


def not_found() -> str:
    """Why the search may have come back empty."""
    if not prn.can_listen():
        return ("This couldn't listen for printers, because another program on this Mac keeps the port to itself. Quit Bambu "
                "Studio and try again, or use the address on the printer's screen.")
    return ("No printer announced itself. Check that it's on and on the same network as this Mac, not on guest Wi-Fi. Some "
            "networks also block these announcements. The address on the printer's screen works either way.")


def _discover() -> list[dict]:
    results = []
    for row in prn.discover(6):
        try:
            results.append({**row, "ip": _address(row["ip"]), "serial": _serial(row["serial"])})
        except ConfigurationError:
            continue
    return results


def discover_printers(path: Path) -> list[dict]:
    if not enabled(_config(path), "allow_discovery"):
        raise ConfigurationError("Network discovery is turned off (allow_discovery in config.json).")
    return _discover()


def _one(candidates: set[str], key: str) -> str:
    if len(candidates) != 1:
        reason = "Several X2Ds match" if candidates else "No X2D found"
        raise ConfigurationError(f"{reason}. Set printer.{key} explicitly in config.json using the touchscreen.")
    return next(iter(candidates))


def _studio_code(cfg: dict, serial: str) -> str:
    """The access code from config.json, else the one Bambu Studio saved for this printer."""
    p = cfg.get("printer", {})
    code = p.get("access_code") if not p.get("paired_serial") or p["paired_serial"] == serial else None
    if not code and cfg.get("use_bambu_studio_access_code", True) is True:
        try:
            code = prn.access_code_from_studio(serial)
        except (OSError, ValueError, AttributeError):
            pass
    return code.strip() if isinstance(code, str) else ""


def _studio_x2ds() -> set[str]:
    return {sn.upper() for sn in prn.known_printers_from_studio()
            if isinstance(sn, str) and re.fullmatch(r"20P[A-Z0-9]{4,29}", sn.upper())}


def _resolve(cfg: dict, *, camera: bool = False) -> Device:
    p = cfg.get("printer", {})
    discovery = enabled(cfg, "allow_discovery")
    if camera and not enabled(cfg, "allow_camera"):
        raise ConfigurationError("The camera is turned off (allow_camera in config.json).")
    if not prn.valid_pin(p.get("mqtt_sha256")):
        raise ConfigurationError(f"This X2D isn't paired yet. {how_to_pair()}")
    serial = _serial(p["serial"] if p.get("serial") else _one(_studio_x2ds(), "serial"))
    same = p.get("paired_serial") == serial
    mqtt = p.get("mqtt_sha256") if same else ""
    cam = p.get("camera_sha256") if same else ""
    if not prn.valid_pin(mqtt):
        raise ConfigurationError(f"This X2D isn't paired yet. {how_to_pair()}")
    ip = p.get("ip")
    if not ip and discovery:
        ip = _one({r["ip"] for r in _discover() if r["serial"] == serial}, "ip")
    if not ip:
        raise ConfigurationError(f"The printer's address isn't known. {how_to_pair()}")
    ip = _address(ip)
    code = _studio_code(cfg, serial)
    if not code:
        raise ConfigurationError(f"The printer's access code isn't saved on this Mac. {how_to_pair()}  It asks for the code "
                                 "there. Keep the code out of chat.")
    debuglog.add_secret(code)
    return Device(ip, serial, code, mqtt.lower(), cam.lower() if prn.valid_pin(cam) else "", discovery)


def printer_conn(path: Path) -> Device:
    return _resolve(_config(path))


def _fetch(device: Device) -> dict:
    report = prn.fetch_report(device.ip, device.serial, device.code, fingerprint=device.mqtt_sha256)
    try:
        # If the firmware supplies its own printer serial, it must agree with the selected topic.
        for module in (report.get("info") or {}).get("module") or []:
            if module.get("name") == "ota":
                sn = str(module.get("sn") or "").strip().upper()
                if (prn.model_of(sn) or re.fullmatch("[0-9]{2}[A-Z0-9]{5,30}", sn)) and sn != device.serial:
                    raise prn.IdentityError("The responding printer reported a different serial. Check the pairing.")
        result = prn.summarize(report)
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise RuntimeError("The X2D sent malformed telemetry. Check the printer and run health_check.") from None
    return {**result, "model": "X2D", "identity_verified": True}


def at_terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _choose_serial(cfg: dict, seen: list[dict], replacing: str | None = None) -> str:
    """The serial from config.json, Studio or the network. Asks only if that leaves a choice."""
    if cfg.get("printer", {}).get("serial"):
        return _serial(cfg["printer"]["serial"])
    known = sorted((_studio_x2ds() | {r["serial"] for r in seen}) - {replacing})
    if len(known) == 1:
        return known[0]
    for i, sn in enumerate(known, 1):
        name = next((r.get("name") for r in seen if r["serial"] == sn), None)
        name = "".join(c for c in str(name or "") if c.isprintable())[:80]
        print(f"  {i}. {sn}" + (f"  ({name})" if name else ""))
    answer = input("Which printer is yours? Type its number in this list: " if known else
                   "No X2D found automatically. Type its serial number (on the printer's screen, starts with 20P): ").strip()
    return _serial(known[int(answer) - 1] if answer.isdigit() and 0 < int(answer) <= len(known) else answer)


def _reach(cfg: dict, serial: str, seen: list[dict], search: Callable[[], list[dict]]) -> tuple[str, str, bool]:
    """(address, certificate fingerprint, whether the certificate names this printer), trying the known address first."""
    tried: list[str] = []

    def probe(ip: str) -> tuple[str, str, bool]:
        tried.append(ip)
        try:
            return ip, prn.certificate_fingerprint(ip, 8883, serial=serial), True
        except prn.CertificateConflict:
            raise
        except prn.IdentityError as exc:
            return ip, getattr(exc, "fingerprint", ""), False

    unnamed = None
    conflict = None
    saved = cfg.get("printer", {}).get("ip")
    if saved:
        try:
            found = probe(_address(saved))
            if found[2]:
                return found
            unnamed = found
        except prn.CertificateConflict as exc:
            conflict = exc
        except OSError:
            pass
        print(f"No sign of this printer at {saved}. Looking on the network...")
        seen = seen or search()
    for ip in sorted({r["ip"] for r in seen if r["serial"] == serial} - set(tried)):
        try:
            found = probe(ip)
        except prn.CertificateConflict as exc:
            conflict = exc
            continue
        except OSError:
            continue
        if found[2]:
            return found
        unnamed = unnamed or found
    if unnamed:
        return unnamed
    if conflict:
        raise conflict
    if enabled(cfg, "allow_discovery") and not any(r["serial"] == serial for r in seen):
        print(not_found())
    answer = input("Type the printer's IP address (on its screen, under Settings > Network): ").strip()
    if not answer:
        raise ConfigurationError("Pairing cancelled. Nothing was changed.")
    try:
        return probe(_address(answer))
    except OSError as e:
        raise ConfigurationError(_why_unreachable(answer, e, in_terminal=True) or
                                 f"What answered at {answer} isn't a Bambu printer ({type(e).__name__}).") from None


def _yes(question: str) -> bool:
    try:
        return input(question).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        return False


def pair(path: Path, include_camera: bool | None = None, new_printer: bool = False) -> None:
    """Choose which printer to trust. Finds everything it can by itself; the person confirms it's theirs.
    new_printer: start without the saved address, serial number, access code and certificates. They are replaced only
    once the new printer is paired."""
    if not at_terminal():
        raise ConfigurationError("Pairing needs a person at a terminal. " + how_to_pair())
    before = _config(path)
    cfg = {**before, "printer": {}} if new_printer else before
    if include_camera and not enabled(cfg, "allow_camera"):
        raise ConfigurationError("The camera is turned off (allow_camera in config.json).")
    if include_camera is None:
        include_camera = enabled(cfg, "allow_camera")

    def search() -> list[dict]:
        return _discover() if enabled(cfg, "allow_discovery") else []

    p = cfg.get("printer", {})
    if p.get("ip") and (p.get("serial") or len(_studio_x2ds()) == 1):
        seen = []
    else:
        print("Looking for your X2D (a few seconds)...")
        seen = search()
    try:
        replacing = before.get("printer", {}).get("paired_serial") if new_printer else None
        serial = _choose_serial(cfg, seen, replacing)
        ip, mqtt, named = _reach(cfg, serial, seen, search)
    except (EOFError, KeyboardInterrupt):
        raise ConfigurationError("Pairing cancelled. Nothing was changed.") from None
    print(f"\nFound an X2D\n  Serial number  {serial}\n  Address        {ip}\n  Certificate    {mqtt}")
    if p.get("mqtt_sha256") and str(p["mqtt_sha256"]).lower() != mqtt:
        print("  Certificate changed. Only continue after independently verifying this is your printer.")
    if not named:
        print("  Unusual: its certificate doesn't mention this serial number. Only go on if you're sure of the address.")
    print("Compare the serial number and address with the printer's own screen.")
    if include_camera:
        print("If you say yes, this checks the status and takes one test picture, which isn't kept.")
    if not _yes("Is this your printer? [y/N] "):
        raise ConfigurationError("Pairing cancelled. No access code was sent.")
    if not prn.valid_pin(mqtt):
        raise ConfigurationError("The printer's certificate could not be verified. No access code was sent.")
    if _config(path) != before:
        raise ConfigurationError("config.json changed during pairing. Check it and pair again.")

    code, typed = _studio_code(cfg, serial), False
    for attempt in range(3):
        if not code:
            from getpass import getpass
            try:
                code, typed = getpass("Access code (on the printer's screen; it stays hidden here): ").strip(), True
            except (EOFError, KeyboardInterrupt):
                code = ""
            if not code:
                raise ConfigurationError("Pairing cancelled. Nothing was saved.")
        debuglog.add_secret(code)
        device = Device(ip, serial, code, mqtt, "", enabled(cfg, "allow_discovery"))
        try:
            _fetch(device)  # checks the code on a connection pinned to that certificate, before anything is saved
            break
        except prn.AuthenticationError as e:
            if attempt == 2:
                raise
            print(e)
            code = ""
    same = p.get("paired_serial") == serial and str(p.get("mqtt_sha256")).lower() == mqtt
    trusted_camera = p["camera_sha256"].lower() if same and prn.valid_pin(p.get("camera_sha256")) else ""
    _update(path, before, replace(device, camera_sha256=trusted_camera), pairing=True, typed_code=typed, forget=new_printer)
    print("Paired. Live status works.")
    if not same and may_control(before):
        print("Control has been turned off for the new pairing. Run --control on to enable it.")
    if include_camera:
        _pair_camera(path, device, trusted_camera)


def _pair_camera(path: Path, device: Device, trusted: str) -> None:
    """Try the camera once. Its certificate is saved only if the person has seen it and a picture really came through."""
    before = _config(path)
    p = before.get("printer", {})
    if not enabled(before, "allow_camera") or (p.get("paired_serial"), str(p.get("mqtt_sha256")).lower()) != (
            device.serial, device.mqtt_sha256):
        print("Pairing or camera settings changed. Skipping the camera test.")
        return
    try:
        cam = prn.certificate_fingerprint(device.ip, prn.CAMERA_PORT, serial=device.serial, allow_unnamed=True)
    except prn.CertificateConflict as exc:
        print(f"Camera unavailable. {exc} No camera credentials were sent.")
        return
    except ConnectionRefusedError:
        print("Camera: not shared yet. On the printer's screen, turn on Settings > LAN Only Liveview (LAN Only mode itself "
              "stays off). Then ask for a picture. If the camera turns out to have a certificate of its own, you'll be asked "
              "to pair once more.")
        return
    except (OSError, prn.IdentityError) as e:
        print(f"Camera unavailable ({type(e).__name__}). Check the network and try again.")
        return
    if cam not in (device.mqtt_sha256, trusted):
        print(f"\nThe camera at the same address uses another certificate\n  Certificate    {cam}")
        if not _yes("Trust it too? Your access code is sent to it for one test picture, which isn't kept. [y/N] "):
            print("Camera: not set up. Run --pair again if you want it later.")
            return
    try:
        with _locked(path, camera=True):
            if _config(path) != before:
                print("Settings changed. No camera credentials were sent. Pair again to test the camera.")
                return
            prn.camera_snapshot(device.ip, device.code, timeout=_CAMERA_ATTEMPTS[-1], fingerprint=cam)
    except Exception as e:  # noqa: BLE001 - status is paired either way
        print(f"Camera: found, but no picture yet ({debuglog.redact_str(str(e))}). Nothing was saved for it.")
        return
    if cam != trusted and not _update(path, before, replace(device, camera_sha256=cam), camera=True):
        print("Settings changed. The camera certificate wasn't saved.")
        return
    print("Camera works. The test picture wasn't kept.")


def _learn_camera(device: Device) -> Device:
    """Trust the camera without pairing again if it presents the very certificate the user already confirmed."""
    if prn.valid_pin(device.camera_sha256):
        return device
    found = prn.certificate_fingerprint(device.ip, prn.CAMERA_PORT)
    if found != device.mqtt_sha256:
        raise ConfigurationError(f"The camera uses a certificate of its own, so it has to be paired once. {how_to_pair()}")
    return replace(device, camera_sha256=found)


def _read(path: Path, *, camera: bool):
    deadline = time.monotonic() + _CAMERA_BUDGET if camera else 0.0
    attempts = 0
    cfg = _config(path)
    device = _resolve(cfg, camera=camera)

    def check_permission():
        current = _config(path)
        if control_binding(current) != control_binding(cfg):
            raise ConfigurationError("Printer settings changed during the read. Try again.")
        if camera and (not enabled(current, "allow_camera") or current.get("printer") != cfg.get("printer")
                       or enabled(current, "allow_discovery") != device.allow_discovery
                       or _studio_code(current, device.serial) != device.code):
            raise ConfigurationError("Camera settings changed. Discarding the result.")

    def read(d: Device) -> tuple:
        nonlocal attempts
        if not camera:
            return _fetch(d), d
        # Keep the slot through the cooldown, so another client cannot compete with the reconnect.
        with _locked(path, camera=True, deadline=deadline):
            check_permission()
            if not d.camera_sha256 and time.monotonic() + 5 >= deadline:
                raise prn.NoCameraFrame("The camera read timed out before certificate verification.")
            d = _learn_camera(d)
            while True:
                check_permission()
                seconds = min(_CAMERA_ATTEMPTS[attempts], deadline - time.monotonic())
                if seconds <= 0:
                    raise prn.NoCameraFrame("The camera read timed out before a picture was available.")
                attempts += 1
                try:
                    return prn.camera_snapshot(d.ip, d.code, timeout=seconds, fingerprint=d.camera_sha256), d
                except prn.NoCameraFrame:
                    if attempts >= len(_CAMERA_ATTEMPTS) or time.monotonic() + _CAMERA_COOLDOWN >= deadline:
                        raise
                    time.sleep(_CAMERA_COOLDOWN)

    try:
        result, used = read(device)
    except (OSError, prn.IdentityError) as first:
        if camera:
            # Only an address/connectivity failure can justify a DHCP lookup. A pin mismatch,
            # local lock error or failed second attempt must never start another connection.
            if (attempts >= len(_CAMERA_ATTEMPTS) or time.monotonic() + 6 >= deadline or not (
                    isinstance(first, (TimeoutError, ConnectionRefusedError)) or getattr(first, "errno", None) in _NO_ANSWER)):
                raise
            check_permission()
        # SSDP results are only candidate addresses. They can never replace the paired identity.
        others = ({row["ip"] for row in _discover() if row["serial"] == device.serial and row["ip"] != device.ip}
                  if device.allow_discovery else set())
        if len(others) > 1:
            raise ConfigurationError("Several addresses claim this serial number. Check printer.ip manually.") from first
        if others:
            device = replace(device, ip=others.pop())
            try:
                result, used = read(device)
            except ConnectionRefusedError as retry:
                if camera and time.monotonic() + 5 < deadline:
                    _check_camera_port(device, camera, retry)
                raise
        else:
            if camera and time.monotonic() + 5 < deadline:
                _check_camera_port(device, camera, first)
            raise
    # No discovery announcement or certificate probe by itself changes the user's configured IP.
    check_permission()
    saved = cfg.get("printer", {})
    if saved.get("ip") != used.ip or (camera and not prn.valid_pin(saved.get("camera_sha256"))):
        _update(path, cfg, used, camera=camera)
    return result


def _check_camera_port(device: Device, camera: bool, error: Exception) -> None:
    if camera and isinstance(error, ConnectionRefusedError):
        # Distinguish an unreachable printer from a paired printer with live view disabled.
        prn.verify_endpoint(device.ip, 8883, device.mqtt_sha256)
        raise prn.CameraOff(prn.CAMERA_OFF) from error


def _read_or_explain(path: Path, *, camera: bool):
    try:
        return _read(path, camera=camera)
    except OSError as e:
        why = _why_unreachable(_config(path).get("printer", {}).get("ip") or "the printer", e)
        if why:
            raise Unreachable(why) from e
        raise


def status(path: Path) -> dict:
    return _read_or_explain(path, camera=False)


def camera(path: Path) -> bytes:
    return _read_or_explain(path, camera=True)
