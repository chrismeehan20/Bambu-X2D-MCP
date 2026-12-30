"""Read-only access to a Bambu Lab printer on your local network.

Nothing here sends print or motion commands, and nothing is uploaded. The only messages we publish are
"pushall" and "get_version", which ask the printer to send its status report and firmware versions (the same
requests Bambu Studio and the Handy app make). Connections are short-lived: connect, read, disconnect, so we
don't hold one of the printer's connection slots.

Works with the printer in its normal (cloud) mode: you keep Bambu Studio, Handy and
cloud printing exactly as they are.
"""
from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import socket
import ssl
import threading
import time
from contextlib import suppress
from pathlib import Path

import paho.mqtt.client as mqtt

from .debuglog import log as _dlog

_mlog = _dlog.getChild("printer")

STUDIO_CONF = Path(os.environ.get("BAMBU_STUDIO_DATA") or Path.home() / "Library/Application Support/BambuStudio") / "BambuStudio.conf"

# MQTT stg_cur identifiers. Group by activity for readable status and notifications.
# See THIRD_PARTY_NOTICES.md for the protocol reference. Unknown IDs stay visible.
STAGES = {
    -1: "idle", 255: "idle", 0: "printing",
    # Build surface and first layer
    1: "probing the bed for level",
    2: "warming the bed",
    9: "mapping the print surface",
    10: "checking layer one",
    11: "reading the plate identifier",
    40: "probing the hot bed for level",
    44: "checking the build platform",
    47: "leveling the bed (first pass)",
    48: "leveling the bed (second pass)",
    50: "bringing the bed to temperature",
    54: "waiting for the bed temperature to settle",
    57: "taking surface measurements",
    58: "conditioning the bed for layer one",
    73: "checking plate alignment",
    74: "checking for obstacles on the bed",
    75: "checking for obstacles under the bed",
    # Material path and toolhead
    4: "switching spools",
    7: "warming the hotend",
    8: "tuning pressure advance",
    13: "finding the toolhead origin",
    14: "wiping the nozzle",
    15: "verifying hotend temperature",
    19: "tuning the extrusion multiplier",
    22: "retracting the spool",
    24: "feeding the new spool",
    39: "aligning the nozzles",
    51: "laying down test lines",
    52: "checking the filament",
    55: "checking where the filament is seated",
    62: "testing hotend pickup and release",
    64: "getting the hotend ready",
    65: "locating the nozzle buildup sensor",
    68: "heading to the purge chute",
    69: "waiting for the nozzle to cool",
    70: "centering the toolhead over the bed",
    72: "identifying the installed hotend",
    76: "priming the nozzle",
    77: "initializing the AMS",
    # Pauses and faults
    5: "waiting at an M400 command",
    6: "paused for an empty spool",
    16: "paused on request",
    17: "paused because the front cover came loose",
    20: "paused for a nozzle temperature fault",
    21: "paused for a bed temperature fault",
    23: "paused after missed motor steps",
    26: "paused after losing contact with the AMS",
    27: "paused because the hotend fan is slow",
    28: "paused for a chamber temperature fault",
    30: "paused by a custom command",
    32: "paused for material buildup on the nozzle",
    33: "paused for a filament cutter fault",
    34: "paused after a first-layer fault",
    35: "paused for a blocked nozzle",
    # Enclosure, motion and sensors
    3: "tuning vibration suppression",
    12: "setting up the lidar sensor",
    18: "fine-tuning the lidar sensor",
    25: "tuning the motors for quieter motion",
    29: "bringing the chamber temperature down",
    31: "demonstrating motor noise levels",
    36: "testing motion repeatability",
    37: "refining motion repeatability",
    38: "checking positioning accuracy",
    41: "checking the quick-release latch",
    42: "checking the door and lid",
    43: "aligning the laser",
    45: "locating the overhead camera",
    46: "aligning the overhead camera",
    49: "warming the enclosure",
    53: "aligning the live camera",
    56: "aligning the cutting attachment",
    59: "finding the blade holder origin",
    60: "measuring camera displacement",
    61: "aligning the blade holder",
    63: "waiting for uniform heat in the chamber",
    66: "filtering enclosure air",
    67: "checking the rotary accessory dimensions",
    71: "fitting arcs to the motion path",
}

# First characters of the serial number -> model (sn_prefix in Studio's resources/printers/*.json).
MODELS = {"20P": "X2D", "01P": "P1S", "01S": "P1P", "00M": "X1C", "22E": "P2S", "094": "H2D"}


def model_of(serial: str) -> str | None:
    return MODELS.get((serial or "")[:3].upper())


def _read_studio_conf() -> dict:
    t = STUDIO_CONF.read_text(errors="ignore")
    return json.loads(t[: t.rfind("}") + 1])


def known_printers_from_studio() -> list[str]:
    """Serial numbers Bambu Studio has stored (no secrets returned)."""
    try:
        d = _read_studio_conf()
    except Exception:
        return []
    if not isinstance(d, dict):
        return []
    return sorted({key for section in ("access_code", "user_access_code") if isinstance(d.get(section), dict)
                   for key in d[section]})


def access_code_from_studio(serial: str) -> str | None:
    d = _read_studio_conf()
    return d.get("user_access_code", {}).get(serial) or d.get("access_code", {}).get(serial)


# ------------------------------------------------------------------ discovery
def _listener(port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        s.bind(("", port))
        s.settimeout(0.5)
    except OSError:
        s.close()
        raise
    return s


def can_listen() -> bool:
    """False if another program keeps the port where printers announce themselves to itself."""
    try:
        _listener(2021).close()
        return True
    except OSError:
        return False


def discover(timeout: float = 6.0, wanted: str | None = None) -> list[dict]:
    """Listen for Bambu printers' SSDP announcements on the LAN (they broadcast every few seconds).
    `wanted`: a serial number. Stops as soon as that printer is found."""
    found: dict[tuple[str, str], dict] = {}
    socks = []
    for port in (2021, 1990):
        try:
            socks.append(_listener(port))
        except OSError:
            pass
    try:
        q = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        q.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        msg = ("M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1990\r\nMAN: \"ssdp:discover\"\r\n"
               "MX: 3\r\nST: urn:bambulab-com:device:3dprinter:1\r\n\r\n").encode()
        for dst in (("239.255.255.250", 1990), ("255.255.255.255", 2021)):
            try:
                q.sendto(msg, dst)
            except OSError:
                pass
        socks.append(q)
        q.settimeout(0.5)
    except OSError:
        pass
    end = time.monotonic() + timeout
    while time.monotonic() < end and socks:
        for s in socks:
            try:
                data, addr = s.recvfrom(4096)
            except (socket.timeout, OSError):
                continue
            text = data.decode(errors="ignore")
            # Our own M-SEARCH (and other machines' searches) echo back and mention "bambu" too; only a
            # printer's NOTIFY / search response describes a device.
            if "bambu" not in text.lower() or text.startswith("M-SEARCH"):
                continue
            h = {}
            for line in text.split("\r\n"):
                if ":" in line:
                    k, v = line.split(":", 1)
                    h[k.strip().lower()] = v.strip()
            serial = h.get("usn", "")
            if not serial:
                continue  # not a printer announcement (a printer always sends its serial as USN)
            # A self-reported Location header must never redirect the following connection.
            found[serial, addr[0]] = {
                "ip": addr[0], "serial": serial, "model_code": h.get("devmodel.bambu.com"),
                "name": h.get("devname.bambu.com"), "connect_mode": h.get("devconnect.bambu.com"),
                "firmware": h.get("devversion.bambu.com"),
            }
            if serial == wanted:
                end = 0
    for s in socks:
        s.close()
    return list(found.values())


class IdentityError(RuntimeError):
    """The endpoint is not enrolled or no longer has the enrolled certificate."""


class CertificateConflict(IdentityError):
    """A device certificate explicitly identifies a different printer."""


class UnnamedCertificate(IdentityError):
    """Keep the exact certificate that was inspected for manual verification."""

    def __init__(self, fingerprint: str):
        super().__init__("This printer's certificate doesn't mention that serial number.")
        self.fingerprint = fingerprint


class AuthenticationError(RuntimeError):
    """A known printer did not accept the local credentials."""


def valid_pin(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-fA-F0-9]{64}", value) is not None


def _enrollment_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    # Some Bambu firmware (seen on the P2S) never answers a TLS 1.3 greeting, so the connection just hangs. All models
    # answer 1.2, which is what the Home Assistant integration uses for every printer too.
    ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _tls(fingerprint: str) -> ssl.SSLContext:
    """Pin the entire leaf certificate, including on Paho's deferred TLS handshake.

    These are LAN devices with non-public certificates and DHCP addresses. The trust
    anchor is the explicitly enrolled certificate, not a DNS name or public CA. An
    unpinned context is ONLY used to display a certificate for interactive pairing.
    """
    ctx = _enrollment_context()
    if not valid_pin(fingerprint):
        raise IdentityError("This printer isn't paired yet.")

    class PinnedSocket(ssl.SSLSocket):
        def do_handshake(self, *args, **kwargs):
            super().do_handshake(*args, **kwargs)
            peer = self.getpeercert(binary_form=True)
            if not peer or not hmac.compare_digest(hashlib.sha256(peer).hexdigest(), fingerprint.lower()):
                self.close()
                raise IdentityError("Printer certificate changed. Check the printer address and identity "
                                    "before pairing again locally.")

    ctx.sslsocket_class = PinnedSocket
    return ctx


def _connect_tls(ip: str, port: int, context: ssl.SSLContext, timeout: float = 5.0) -> ssl.SSLSocket:
    with socket.create_connection((ip, port), timeout=timeout) as raw:
        return context.wrap_socket(raw, server_hostname=ip)


def _certificate_names(der: bytes) -> set[str]:
    """Use certificate identity fields, never arbitrary bytes in an unrelated extension."""
    from cryptography import x509

    try:
        cert = x509.load_der_x509_certificate(der)
        names = [str(a.value) for oid in (x509.NameOID.COMMON_NAME, x509.NameOID.SERIAL_NUMBER)
                 for a in cert.subject.get_attributes_for_oid(oid)]
        try:
            san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            names.extend(san.get_values_for_type(x509.DNSName))
        except x509.ExtensionNotFound:
            pass
    except (ValueError, x509.DuplicateExtension):
        raise CertificateConflict("Cannot read the device identity from its certificate.") from None
    return {token for name in names for token in re.findall(r"[A-Z0-9]{7,32}", name.upper()) if model_of(token)}


def certificate_fingerprint(ip: str, port: int, serial: str | None = None, *, allow_unnamed: bool = False) -> str:
    """Read an endpoint's certificate without sending anything else. With `serial`, it must also name that printer."""
    with _connect_tls(ip, port, _enrollment_context()) as sock:
        cert = sock.getpeercert(binary_form=True)
        if not cert:
            raise CertificateConflict("The endpoint did not present a certificate.")
        fingerprint = hashlib.sha256(cert).hexdigest()
        if serial:
            names = _certificate_names(cert)
            if names - {serial}:
                raise CertificateConflict("The certificate identifies another printer. Verify its address and serial.")
            if not names and not allow_unnamed:
                raise UnnamedCertificate(fingerprint)
        return fingerprint


def verify_endpoint(ip: str, port: int, fingerprint: str) -> None:
    with _connect_tls(ip, port, _tls(fingerprint)):
        pass


# ------------------------------------------------------------------ status
def _complete(p: dict) -> bool:
    """Never combine unrelated partial updates into a fictitious full X2D report."""
    return isinstance(p, dict) and not missing_fields(p)


def fetch_report(ip: str, serial: str, access_code: str, timeout: float = 12.0, *, fingerprint: str) -> dict:
    got: dict = {}
    done = threading.Event()
    have_version = threading.Event()
    last_missing: list[str] = []
    topic = f"device/{serial}/report"

    def fail(error):
        got.setdefault("_error", error)
        done.set()
        have_version.set()

    def on_connect(c, userdata, flags, rc, props=None):
        if rc != 0:
            if getattr(rc, "value", rc) in (4, 5, 134, 135):
                fail(AuthenticationError("The printer refused the access code. It changes when you refresh it on the printer's screen."))
            else:
                fail(ConnectionError("The printer refused the status connection. Check that the printer is available."))
            return
        try:
            subscription = c.subscribe(topic)
            if subscription is not None and subscription[0] != mqtt.MQTT_ERR_SUCCESS:
                fail(ConnectionError("Could not subscribe to the printer's status."))
                return
            requests = ({"pushing": {"sequence_id": "0", "command": "pushall"}},
                        {"info": {"sequence_id": "1", "command": "get_version"}})
            for request in requests:
                info = c.publish(f"device/{serial}/request", json.dumps(request))
                if info is not None and info.rc != mqtt.MQTT_ERR_SUCCESS:
                    fail(ConnectionError("Could not send the status request to the printer."))
                    return
        except (OSError, RuntimeError, ValueError):
            fail(ConnectionError("The printer disconnected during the status request."))

    def on_subscribe(c, userdata, mid, reasons, props=None):
        if any(getattr(reason, "is_failure", reason == 128) for reason in reasons or ()):
            fail(ConnectionError("The printer declined the status subscription."))

    def on_message(c, userdata, msg):
        if msg.topic != topic or msg.retain:
            return
        try:
            d = json.loads(msg.payload)
        except (ValueError, TypeError, RecursionError):
            return
        if not isinstance(d, dict):
            return
        report = d.get("print")
        if isinstance(report, dict) and report.get("command") in (None, "push_status") and not done.is_set():
            missing = missing_fields(report)
            if not missing:
                got["print"] = report
                done.set()
            elif not last_missing or len(missing) < len(last_missing):
                last_missing[:] = missing
        info = d.get("info")
        if isinstance(info, dict) and info.get("command") == "get_version":
            got["info"] = info
            have_version.set()

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"x2d-{os.urandom(8).hex()}",
                    reconnect_on_failure=False)
    c.tls_set_context(_tls(fingerprint))
    c.username_pw_set("bblp", access_code)
    c.on_connect = on_connect
    c.on_subscribe = on_subscribe
    c.on_message = on_message
    try:
        c.connect(ip, 8883, keepalive=30)
        c.loop_start()
        if done.wait(timeout):
            have_version.wait(min(2.0, timeout))
    finally:
        try:
            c.disconnect()
        finally:
            c.loop_stop()
    if "_error" in got:
        raise got["_error"]
    if "print" not in got:
        detail = f" Missing or invalid fields: {', '.join(last_missing)}." if last_missing else ""
        raise TimeoutError(f"No complete, fresh X2D report arrived within {timeout:g} seconds.{detail}")
    return got


def _word(value, bits: int) -> int | None:
    """Unsigned telemetry word. Preserve the distinction between unknown and all bits clear."""
    if isinstance(value, str) and 0 < len(value) <= (bits + 3) // 4 and re.fullmatch(r"[a-fA-F0-9]+", value):
        value = int(value, 16)
    if type(value) is int and 0 <= value < 1 << bits:
        return value
    return None


def _flag(value, bit: int) -> bool | None:
    word = _word(value, 64)
    return bool(word & (1 << bit)) if word is not None else None


def _has_usb(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if type(value) is int and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        return {"1": True, "true": True, "0": False, "false": False}.get(value.strip().lower())
    return None


def _bits(value, start: int, count: int = 1) -> int:
    """Bits from a number, or from the hex text the printer uses for its flag fields."""
    try:
        n = int(value, 16) if isinstance(value, str) else int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return (n >> start) & ((1 << count) - 1)


def _temps(packed) -> tuple[int | None, int | None]:
    """(current, target): two 16-bit numbers packed into one."""
    word = _word(packed, 32)
    return (word & 0xFFFF, word >> 16) if word is not None else (None, None)


# On the status report the X2D's nozzle 0 is the auxiliary one and nozzle 1 the main one -- the reverse of the
# slicer's 1 = main, 2 = auxiliary (Studio's printers/N6.json tool_head_display_names; physical_extruder_map).
REPORT_NOZZLES = {0: "auxiliary", 1: "main"}
# Bambu's ids for the two external spool holders: 255 feeds report-nozzle 0, 254 feeds 1.
EXTERNAL = {255: "auxiliary", 254: "main"}
AMS_KINDS = {1: "AMS", 2: "AMS lite", 3: "AMS 2 Pro", 4: "AMS HT", 5: "AMS lite"}
_NOZZLE_FLOW = {"S": "Standard", "A": "Standard", "X": "Standard", "H": "High Flow", "E": "High Flow",
                "U": "TPU High Flow", "T": "TPU285", "B": "E3D High Flow"}
_NOZZLE_STEEL = {"00": "stainless steel", "01": "hardened steel", "05": "tungsten carbide"}
_FANS = {1: "part_cooling", 2: "left_auxiliary", 3: "exhaust", 10: "right_auxiliary"}


def ams_label(ams_id: int, slot: int | None = None) -> str:
    """A, B, C, D as on the printer's screen; HT-A... for the single-spool dryers."""
    if ams_id >= 128:
        return f"HT-{chr(65 + ams_id - 128)}"
    return chr(65 + ams_id) + ("" if slot is None else str(slot + 1))


def _loaded(packed) -> str | None:
    """What feeds a nozzle right now, from the packed AMS/slot number."""
    word = _word(packed, 16)
    if word is None:
        return None
    ams, slot = word >> 8, word & 255
    if ams in EXTERNAL:
        return None if slot == 0xFF else "external spool"
    if not (ams < 26 and slot < 4 or 128 <= ams < 154 and slot == 0):
        return None
    return f"AMS {ams_label(ams, slot)}"


def _nozzle_kind(code: str) -> tuple[str | None, str | None]:
    """"HS01" -> ("Standard", "hardened steel")"""
    if not isinstance(code, str) or len(code) < 4 or code[0] != "H":
        return None, None
    return _NOZZLE_FLOW.get(code[1]), _NOZZLE_STEEL.get(code[2:4])


def hms_code(h: dict) -> str:
    """The code as Bambu's wiki and the printer's screen write it, e.g. 0500-0500-0001-0007."""
    if not isinstance(h, dict) or not all(re.fullmatch(r"[0-9]{1,10}", str(h.get(key)))
                                         and int(h[key]) <= 0xFFFFFFFF for key in ("attr", "code")):
        return "unknown"
    a, c = int(h["attr"]), int(h["code"])
    return f"{a >> 16:04X}-{a & 0xFFFF:04X}-{c >> 16:04X}-{c & 0xFFFF:04X}"


_hms_texts: dict[str, dict[str, str]] = {}


def _texts(prefix: str) -> dict[str, str]:
    """Bambu's own wording for each error code, from the list Studio keeps on disk for this printer model."""
    if prefix in _hms_texts:
        return _hms_texts[prefix]
    from .slicer import STUDIO_APP
    name = f"hms_en_{prefix}.json"
    out: dict[str, str] = {}
    for f in (STUDIO_CONF.parent / "hms" / name, STUDIO_CONF.parent / "hms/local" / name,
              STUDIO_APP / "Contents/Resources/hms" / name):
        try:
            data = json.loads(f.read_text(encoding="utf-8")).get("data", {})
        except (OSError, ValueError):
            continue
        for part in ("device_hms", "device_error"):
            for row in (data.get(part) or {}).get("en") or []:
                if row.get("ecode") and row.get("intro"):
                    out.setdefault(row["ecode"].upper(), row["intro"])
        break
    _hms_texts[prefix] = out
    return out


NETWORK = "0500-0200-"  # the printer's own Wi-Fi, internet and account messages


def explain(code: str, prefix: str = "20P") -> dict:
    """{"code": "0300-...", "meaning": "..."} (no meaning if Bambu's list doesn't have it). Codes of four groups also
    have a level, the third group: Studio's HMSMessageLevel."""
    text = _texts(prefix).get(code.replace("-", "").upper())
    out = {"code": code, **({"meaning": text} if text else {})}
    if code.count("-") == 3:
        out["level"] = {"0001": "fatal", "0002": "serious", "0003": "common", "0004": "info"}.get(code.split("-")[2], "unknown")
        if not text:
            out["note"] = "Bambu gives no text for this code." + (
                " It belongs to the printer's network connection." if code.startswith(NETWORK) else "")
    return out


def _nozzles(p: dict) -> dict:
    dev = p.get("device") or {}
    ext = dev.get("extruder") or {}
    fitted = {n.get("id"): n for n in (dev.get("nozzle") or {}).get("info") or []}
    info = [e for e in ext.get("info") or [] if isinstance(e, dict)]
    state = _word(ext.get("state"), 32)
    active = _bits(state, 4, 4) if state is not None else None
    if active not in REPORT_NOZZLES:
        active = None
    out = {}
    for e in info:
        if type(e.get("id")) is not int or e["id"] not in REPORT_NOZZLES:
            continue
        name = REPORT_NOZZLES[e["id"]]
        cur, target = _temps(e["temp"]) if "temp" in e else (None, None)
        hot = fitted.get(e.get("hnow"), {})
        flow, steel = _nozzle_kind(hot.get("type", ""))
        try:
            diameter = float(hot.get("diameter"))
        except (ValueError, TypeError):
            diameter = None
        out[name] = {"temp_c": cur, "target_c": target, "active": e.get("id") == active if active is not None else None,
                     "loaded_from": _loaded(e.get("snow", 0xFFFF)),
                     "diameter_mm": diameter if diameter and 0.1 <= diameter <= 2 else None,
                     "flow": flow, "material": steel}
    return dict(sorted(out.items(), key=lambda kv: kv[0] != "main"))


def _ams_feeds(unit: dict, two_nozzles: bool) -> str:
    """Which nozzle an AMS is plumbed to."""
    if not two_nozzles or not _word(unit.get("info"), 32):
        return "unknown"
    n = _bits(unit["info"], 8, 4)
    if n == 0xE:  # not tied to one nozzle: connected through a Filament Track Switch, or not set up yet
        return "either" if _bits(unit["info"], 24, 4) in (0, 1) else "not set up"
    return REPORT_NOZZLES.get(n, "unknown")


def _tray(t: dict) -> dict:
    if not t.get("tray_type"):
        # state bit 0-1: a spool is physically there but the printer wasn't told what it is
        known = "empty" if _bits(t.get("state", 0), 0, 2) in (0, 1, 2) else "unidentified spool"
        return {known.replace(" ", "_"): True}
    left = t.get("remain")
    identifier = _spool_id(t)
    out = {"type": t["tray_type"], "name": t.get("tray_sub_brands") or t["tray_type"],
           "color": "#" + (t.get("tray_color") or "")[:6],
           "remaining_percent": left if type(left) is int and 0 <= left <= 100 and identifier else
           "unknown",
           "nozzle_temp_range": [t.get("nozzle_temp_min"), t.get("nozzle_temp_max")],
           "filament_id": t.get("tray_info_idx") or None}
    if identifier:
        out["spool_id"] = identifier
    if isinstance(out["remaining_percent"], int) and re.fullmatch(r"[0-9]{1,5}", str(t.get("tray_weight") or "")):
        out["remaining_grams"] = int(t["tray_weight"]) * left // 100
    return out


def _spool_id(t: dict) -> str | None:
    """Compare physical spools between approval and dispatch without exposing their raw tags."""
    for key in ("tag_uid", "tray_uuid"):
        value = str(t.get(key) or "").strip().lower().replace("-", "")
        if re.fullmatch("[a-f0-9]{8,64}", value) and value.strip("0"):
            return hashlib.sha256(f"{key}:{value}".encode()).hexdigest()
    return None


def summarize(report: dict) -> dict:
    p = report.get("print", {})
    dev = p.get("device") or {}
    nozzles = _nozzles(p)
    two = len(nozzles) == 2
    stage = p.get("stg_cur")
    ams_units = []
    for unit in (p.get("ams") or {}).get("ams", []) or []:
        if not re.fullmatch("[0-9]{1,3}", str(unit.get("id"))):
            continue
        uid = int(unit["id"])
        if not (uid < 26 or 128 <= uid < 154):
            continue
        trays = []
        for t in unit.get("tray", []):
            if not re.fullmatch("[0-3]" if uid < 128 else "0", str(t.get("id"))):
                continue
            slot = int(t["id"])
            trays.append({"slot": ams_label(uid) if uid >= 128 else ams_label(uid, slot), **_tray(t)})
        row = {"unit": ams_label(uid), "kind": AMS_KINDS.get(_bits(unit.get("info", "1"), 0, 4), "AMS"),
               "feeds_nozzle": _ams_feeds(unit, two), "temp_c": unit.get("temp"), "trays": trays}
        if unit.get("humidity_raw") not in (None, ""):
            row["humidity_percent"] = int(unit["humidity_raw"])
        else:
            row["humidity_level_1_dry_to_5_wet"] = unit.get("humidity")
        if unit.get("dry_time"):
            row["drying_minutes_left"] = unit["dry_time"]
        ams_units.append(row)
    ext = {}
    for t in p.get("vir_slot") or ([p["vt_tray"]] if p.get("vt_tray") else []):
        if t.get("tray_type"):
            row = _tray(t)
            row.pop("remaining_percent", None)
            if str(t.get("id")) in ("254", "255"):
                ext[EXTERNAL[int(t["id"])]] = row
    bed = _temps(dev["bed"]["info"].get("temp")) if (dev.get("bed") or {}).get("info") else (
        p.get("bed_temper"), p.get("bed_target_temper"))
    chamber = _temps(dev["ctc"]["info"].get("temp")) if (dev.get("ctc") or {}).get("info") else (
        p.get("chamber_temper"), p.get("ctt"))
    air = dev.get("airduct") or {}
    fans = {}
    for part in air.get("parts") or []:
        if not isinstance(part, dict):
            continue
        identifier, raw = _word(part.get("id"), 32), _word(part.get("state"), 32)
        name = _FANS.get((identifier >> 4) & 255) if identifier is not None else None
        if name:
            percent = (raw & 255) if raw is not None else None
            fans[name] = percent if percent is not None and percent <= 100 and name not in fans else None
    if not fans and not air.get("parts"):
        fans = {"part_cooling": _fan(p.get("cooling_fan_speed")), "auxiliary": _fan(p.get("big_fan1_speed")),
                "exhaust": _fan(p.get("big_fan2_speed"))}
    light_rows = p.get("lights_report")
    lights = {row["node"]: row.get("mode") for row in (light_rows if isinstance(light_rows, list) else [])
              if isinstance(row, dict) and row.get("node") in ("chamber_light", "chamber_light2")}
    err = p.get("print_error")
    cam = (p.get("ipcam") or {}).get("rtsp_url")
    return {
        "state": p.get("gcode_state"),
        "missing_fields": missing_fields(p),
        # the last stage number lingers after a print ends, so only report it while one is going
        "stage": STAGES.get(stage, f"stage {stage}") if stage is not None and
        p.get("gcode_state") in ("RUNNING", "PREPARE", "PAUSE", "SLICING") else None,
        "job": p.get("subtask_name") or p.get("gcode_file"),
        "progress_percent": p.get("mc_percent"),
        "remaining_minutes": p.get("mc_remaining_time"),
        "layer": f"{p.get('layer_num')}/{p.get('total_layer_num')}" if p.get("total_layer_num") else None,
        "nozzles": nozzles,
        "bed_temp_c": bed[0], "bed_target_c": bed[1],
        "chamber_temp_c": chamber[0], "chamber_target_c": chamber[1],
        "airflow": {0: "cooling", 1: "heating"}.get(_word(air.get("modeCur"), 8)),
        "fans_percent": fans,
        "front_door_open": _flag(p.get("stat"), 23),
        "print_speed_level": {1: "silent", 2: "standard", 3: "sport", 4: "ludicrous"}.get(_word(p.get("spd_lvl"), 8)),
        "ams": ams_units,
        "external_spools": ext or None,
        "errors": {"print_error": explain(f"{err >> 16:04X}-{err & 0xFFFF:04X}") if type(err) is int and err
                   else None, "hms": [explain(hms_code(h)) for h in p["hms"]] if isinstance(p.get("hms"), list) else None},
        "wifi_signal": p.get("wifi_signal"),
        "chamber_light": lights.get("chamber_light"),
        **({"chamber_light2": lights["chamber_light2"]} if "chamber_light2" in lights else {}),
        "usb_drive": _has_usb(p.get("sdcard")),
        # "Commands have to be signed", which only Bambu's own apps can do. Clear in Developer Mode.
        "only_bambu_apps_may_control": _flag(p.get("fun"), 29),
        "camera_on_network": None if cam is None else cam not in ("", "disable"),
        "firmware": firmware_versions(report) or None,
    }


def firmware_versions(report: dict) -> dict:
    """{"printer": "01.03.00.00", "AMS 2 Pro (1)": "..."} from a get_version reply (empty if none came)."""
    out = {}
    for m in (report.get("info") or {}).get("module", []) or []:
        name, ver = m.get("name"), m.get("sw_ver")
        if not ver:
            continue
        if name == "ota":
            out["printer"] = ver
        elif str(name).startswith(("ams", "n3f", "n3s")):
            out[m.get("product_name") or name] = ver
    return out


# Fields the status summary is built from. If a firmware update renames these, printer_status would silently
# show nulls; the health check flags it instead.
REQUIRED_REPORT_FIELDS = ("gcode_state", "mc_percent", "layer_num", "print_error", "hms", "ams.ams",
                          "device.extruder.info", "device.nozzle.info", "device.bed.info.temp", "device.ctc.info.temp")


def missing_fields(p: dict) -> list[str]:
    out = []
    for path in REQUIRED_REPORT_FIELDS:
        cur = p
        for part in path.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
        valid = cur is not None
        if path == "print_error":
            valid = type(cur) is int and 0 <= cur <= 0xFFFFFFFF
        elif path.endswith(".temp"):
            valid = _word(cur, 32) is not None
        elif path == "gcode_state":
            valid = isinstance(cur, str) and bool(cur.strip())
        elif path in ("hms", "ams.ams"):
            valid = isinstance(cur, list) and all(isinstance(row, dict) for row in cur)
            if valid and path == "hms":
                valid = all(hms_code(row) != "unknown" for row in cur)
            if valid and path == "ams.ams":
                seen = set()
                for unit in cur:
                    trays = unit.get("tray")
                    if not re.fullmatch("[0-9]{1,3}", str(unit.get("id"))) or not isinstance(trays, list):
                        valid = False
                        break
                    uid = int(unit["id"])
                    slots = {str(t.get("id")) for t in trays if isinstance(t, dict)}
                    if (uid in seen or not (uid < 26 or 128 <= uid < 154) or len(slots) != len(trays)
                            or not slots <= ({"0"} if uid >= 128 else {"0", "1", "2", "3"})):
                        valid = False
                        break
                    seen.add(uid)
        elif path in ("device.extruder.info", "device.nozzle.info"):
            valid = (isinstance(cur, list) and len(cur) == 2
                     and all(isinstance(row, dict) and type(row.get("id")) is int for row in cur)
                     and {row["id"] for row in cur} == {0, 1})
            if valid and path == "device.extruder.info":
                valid = (all(type(row.get("hnow")) is int for row in cur)
                         and {row["hnow"] for row in cur} == {0, 1}
                         and all(_word(row.get("temp"), 32) is not None
                                 and (_word(row.get("snow"), 16) in (0xFFFF, 0xFEFF)
                                      or _loaded(row.get("snow")) is not None) for row in cur))
        if not valid:
            out.append(path)
    return out


def _fan(v):
    if type(v) not in (int, str) or not re.fullmatch(r"(?:[0-9]|1[0-5])", str(v)):
        return None
    return round(int(v) / 15 * 100)


# ------------------------------------------------------------------ camera (X2D: video over RTSPS on port 322)
CAMERA_PORT = 322
CAMERA_OFF = ("The printer isn't sharing its camera on the network. On its touchscreen, open Settings and turn on "
              "'LAN Only Liveview'. That is a separate switch from LAN Only mode, which should stay off: Handy and "
              "cloud printing are unaffected.")


class _RtspRequests:
    """Rewrite only request lines. TCP can split or combine RTSP headers, bodies and binary RTCP frames."""
    HEADER_LIMIT = 32 * 1024

    def __init__(self, local: bytes, remote: bytes):
        self.local, self.remote = local, remote
        self.pending = bytearray()
        self.remaining = 0

    def feed(self, chunk: bytes) -> bytes:
        self.pending.extend(chunk)
        out = bytearray()
        while self.pending:
            if self.remaining:
                n = min(self.remaining, len(self.pending))
                out.extend(self.pending[:n])
                del self.pending[:n]
                self.remaining -= n
                continue
            if self.pending.startswith(b"$"):  # interleaved RTSP-over-TCP packet
                if len(self.pending) < 4:
                    break
                self.remaining = 4 + int.from_bytes(self.pending[2:4], "big")
                continue
            end = self.pending.find(b"\r\n\r\n")
            if (len(self.pending) if end < 0 else end) > self.HEADER_LIMIT:
                raise ValueError("RTSP header exceeds the allowed size")
            if end < 0:
                break
            header = bytes(self.pending[:end])
            del self.pending[:end + 4]
            first, sep, fields = header.partition(b"\r\n")
            if first.endswith(b" RTSP/1.0"):
                first = first.replace(self.local, self.remote, 1)
            length = re.search(rb"^Content-Length:[ \t]*(\d+)[ \t]*\r?$", fields, re.I | re.M)
            if length:
                self.remaining = int(length.group(1))
            out.extend(first + sep + fields + b"\r\n\r\n")
        return bytes(out)


class _TlsRelay:
    """Relay local PyAV's TCP stream to an already authenticated RTSPS socket."""

    def __init__(self, ip: str, port: int, timeout: float, remote: ssl.SSLSocket):
        self.ip, self.port, self.timeout, self.remote = ip, port, timeout, remote
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.srv.settimeout(timeout)
        self.local_port = self.srv.getsockname()[1]
        self._socks: list[socket.socket] = [self.srv, remote]
        self._here: socket.socket | None = None
        self._lock = threading.Lock()
        self._drained = threading.Event()
        # One wall-clock limit across RTSP negotiation and all reads. A steady
        # trickle of non-video packets must not restart the timeout.
        self._timer = threading.Timer(timeout, self._expire)
        self._timer.daemon = True
        self._timer.start()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            here, _ = self.srv.accept()
            self.srv.close()
            with self._lock:
                if not self._socks:
                    here.close()
                    return
                self._socks.append(here)
                self._here = here
            # Only a backstop. At the same length as the timer, an idle socket could
            # end the session first, before PyAV sends TEARDOWN.
            for sock in (here, self.remote):
                sock.settimeout(self.timeout + 2)
            threading.Thread(target=self._pump, args=(self.remote, here, None), daemon=True).start()
            local = f"rtsp://127.0.0.1:{self.local_port}".encode()
            remote = f"rtsps://{self.ip}:{self.port}".encode()
            self._pump(here, self.remote, _RtspRequests(local, remote))
        except OSError:
            self._drained.set()
            self.close()

    def _pump(self, src, dst, requests: _RtspRequests | None) -> None:
        try:
            while data := src.recv(65536):
                if requests:
                    data = requests.feed(data)
                if data:
                    dst.sendall(data)
        except (OSError, ValueError):
            pass
        finally:
            if requests is not None:
                self._drained.set()
            self.close()

    def close(self) -> None:
        # PyAV can write TEARDOWN immediately before closing its end. Give
        # the request pump a chance to forward it and release the camera slot.
        self._drained.wait(.2)
        self._stop()

    def _expire(self) -> None:
        # End the video first. PyAV then sends TEARDOWN for a stalled stream too,
        # so an abandoned read does not leave its session open on the printer.
        with self._lock:
            here = self._here
        if here is not None:
            with suppress(OSError):
                here.shutdown(socket.SHUT_WR)
            self._drained.wait(.5)
        self._stop()

    def _stop(self):
        self._timer.cancel()
        with self._lock:
            sockets, self._socks = self._socks, []
        for sock in sockets:
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                sock.close()


_camera_lock = threading.Lock()
_CAMERA_HELP = ("Close live view in Bambu Studio and Bambu Handy, then try again. The camera can come back by itself after a "
                "print. If it doesn't, restart the printer.")


class NoCameraFrame(RuntimeError):
    """A paired camera connection returned no decodable video within the time limit."""


def camera_snapshot(ip: str, access_code: str, timeout: float = 20.0, port: int = CAMERA_PORT,
                    *, fingerprint: str) -> bytes:
    """Read one JPEG into memory. No video or credentials are written to disk."""
    from urllib.parse import quote

    import av
    deadline = time.monotonic() + timeout
    if not _camera_lock.acquire(timeout=max(0.0, timeout)):
        raise RuntimeError("A camera read is still in progress.")
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NoCameraFrame("The camera check timed out before connecting.")
        # The TCP connection and the TLS handshake each have a socket timeout.
        with _connect_tls(ip, port, _tls(fingerprint), min(remaining / 2, 5.0)) as remote:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise NoCameraFrame("The camera took too long to connect.")
            relay = _TlsRelay(ip, port, remaining, remote)
            try:
                return _read_camera_frame(av, relay.local_port, quote(access_code, safe=""), deadline)
            finally:
                relay.close()
    finally:
        _camera_lock.release()


def _read_camera_frame(av, local_port, escaped_code, deadline):
    video = False
    previous_level = av.logging.get_level()
    av.logging.set_level(av.logging.PANIC)  # PyAV errors can contain the full URL.
    try:
        url = f"rtsp://bblp:{escaped_code}@127.0.0.1:{local_port}/streaming/live/1"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise NoCameraFrame("The camera took too long to open.")
        # Keep the initial video packets used to identify the codec. Discarding
        # them can mean waiting an entire keyframe interval for a single JPEG.
        with av.open(url, options={"rtsp_transport": "tcp", "analyzeduration": "500000"},
                     timeout=(remaining, remaining)) as stream:
            for packet in stream.demux(video=0):
                video = video or packet.size > 0  # PyAV ends every stream with an empty packet.
                if time.monotonic() >= deadline:
                    break
                for frame in packet.decode():
                    if getattr(frame, "is_corrupt", False):
                        continue
                    out = io.BytesIO()
                    frame.to_image().save(out, "JPEG", quality=88)
                    if time.monotonic() < deadline:
                        return out.getvalue()
    except NoCameraFrame:
        raise
    except Exception as exc:  # Never include a credential-bearing URL in an error or log.
        _mlog.warning("Camera decode failed (%s)", type(exc).__name__)
        if re.search(r"\b(?:401|403|unauthorized|forbidden)\b", str(exc), re.I):
            raise AuthenticationError("The X2D camera refused the access code. Check it locally.") from None
        # When the time runs out, the relay ends the stream and PyAV reports whatever it was missing.
        if not isinstance(exc, (TimeoutError, EOFError, av.error.EOFError, av.error.ExitError)) and time.monotonic() < deadline:
            raise RuntimeError("Could not decode the camera stream. Check LAN Only Liveview." if video else
                               f"The X2D camera did not start its video stream. {_CAMERA_HELP}") from None
    finally:
        av.logging.set_level(previous_level)
    raise NoCameraFrame(("The X2D sent video, but no complete picture arrived in time. " if video else
                         "The X2D camera accepted the connection but sent no video. ") + _CAMERA_HELP)


class CameraOff(RuntimeError):
    """The known printer isn't offering its video stream on the network."""
