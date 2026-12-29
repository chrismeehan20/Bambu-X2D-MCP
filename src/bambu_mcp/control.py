"""Commands that change what the printer does, sent straight to it on the local network.

Current firmware takes these only from Bambu's own apps, unless the printer is in LAN Only mode with Developer Mode on.
Nothing here signs a command or gets around that check: a printer that refuses is reported as refusing.
Field names and values are those of Bambu Studio 2.9.2 (DeviceManager.cpp, DevFan.cpp, DevChamberCtrl.cpp, DevLampCtrl.cpp,
SelectMachine.cpp).
"""
from __future__ import annotations

import ftplib
import json
import os
import re
import socket
import ssl
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import paho.mqtt.client as mqtt

from . import printer as prn

SPEEDS = {"silent": 1, "standard": 2, "sport": 3, "ludicrous": 4}
FANS = {"part_cooling": 1, "left_auxiliary": 2, "exhaust": 3, "right_auxiliary": 10}
AIRFLOW = {"cooling": 0, "heating": 1}
REPORT_INDEX = {name: number for number, name in prn.REPORT_NOZZLES.items()}  # as the printer counts its nozzles
EXTERNAL_ID = {nozzle: number for number, nozzle in prn.EXTERNAL.items()}
# Studio's printers/N6.json. A chamber target from 1 to 39 is the same as off.
LIMITS = {"nozzle": 300, "bed": 120, "chamber": 65}
UNKNOWN_FILAMENT_LIMIT = 260
USB = "file:///media/usb0/"


class ControlError(RuntimeError):
    """The printer didn't do it, in words that say why."""


class NeedsBambuApp(ControlError):
    """The printer only takes this command from Bambu's own apps in its current mode."""


class Unconfirmed(ControlError):
    """Sent, but the printer didn't answer. It may have acted on it."""


def _verdict(answer: dict) -> None:
    def error_number(field):
        value = answer.get(field, 0)
        if type(value) is int:
            return value
        if isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,12}", value.strip()):
            return int(value)
        raise Unconfirmed(f"The printer returned an unreadable {field}. Check its state before trying again.")

    code, number = error_number("err_code"), error_number("errno")
    result = str(answer.get("result", "")).strip().lower()
    reason = str(answer.get("reason") or "")
    if 84033543 <= code <= 84033548 or "verify fail" in reason.lower():
        raise NeedsBambuApp("The printer refused: in its current mode it takes this only from Bambu Studio or Handy. For direct "
                            "control, it has to be in LAN Only mode with Developer Mode on.")
    if answer.get("command") == "ams_change_filament" and number in (-2, -4):
        part = "chamber" if number == -2 else "AMS"
        raise ControlError(f"The printer refused the filament change because the {part} is too hot. Check its screen.")
    if number == -4 and answer.get("command") == "set_ctt":
        raise ControlError("The chamber temperature was below the heating range. The requested heating was not applied.")
    if number == -2:
        raise ControlError("The printer won't heat the chamber while a low-temperature filament such as PLA or PETG is loaded.")
    if result in ("failed", "fail", "error") or code:
        text = prn.explain(f"{code >> 16:04X}-{code & 0xFFFF:04X}").get("meaning") if code else ""
        raise ControlError(f"The printer refused: {text or (reason if reason.lower() != 'success' else '') or f'error {code}'}")
    if number or result not in ("", "success") or (not result and not {"err_code", "errno"}.intersection(answer)):
        raise Unconfirmed("The printer's answer did not confirm success. Check its state before trying again.")


def send(device, kind: str, body: dict[str, Any], timeout: float = 10.0) -> dict:
    """Send one command and wait for the printer's own answer to it. Returns that answer."""
    number = str(100_000_000 + int.from_bytes(os.urandom(3)))
    command = {kind: {"sequence_id": number, **body}}
    topic, answered, state = f"device/{device.serial}/report", threading.Event(), {}

    def on_connect(c, userdata, flags, rc, props=None):
        if rc != 0:
            state["error"] = prn.AuthenticationError("The printer refused the access code. It changes when you refresh it on the "
                                                     "printer's screen. Then pair again.")
            answered.set()
        else:
            result, _ = c.subscribe(topic, qos=1)
            if result != mqtt.MQTT_ERR_SUCCESS:
                state["error"] = ControlError("Couldn't subscribe to printer replies. Nothing was sent.")
                answered.set()

    def on_subscribe(c, userdata, mid, reasons, props=None):
        if answered.is_set() or "sent" in state:
            return
        if any(getattr(r, "is_failure", r == 128) for r in reasons or ()):
            state["error"] = ControlError("The printer declined the reply subscription. Nothing was sent.")
            answered.set()
            return
        state["sent"] = True
        try:
            info = c.publish(f"device/{device.serial}/request", json.dumps(command), qos=1)
            if info.rc == mqtt.MQTT_ERR_SUCCESS:
                return
        except (OSError, RuntimeError, ValueError):
            pass
        state["error"] = Unconfirmed("The command couldn't be confirmed. Check the printer before trying again.")
        answered.set()

    def on_message(c, userdata, msg):
        if "sent" not in state or answered.is_set() or msg.topic != topic or msg.retain:
            return
        try:
            got = json.loads(msg.payload).get(kind)
        except (ValueError, TypeError, AttributeError, RecursionError):
            return
        if (isinstance(got, dict) and got.get("command") == body["command"] and str(got.get("sequence_id")) == number
                and any(k in got for k in ("result", "err_code", "errno"))):
            state["answer"] = got
            answered.set()

    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=f"x2d-{os.urandom(8).hex()}", reconnect_on_failure=False)
    c.tls_set_context(prn._tls(device.mqtt_sha256))
    c.username_pw_set("bblp", device.code)
    c.on_connect, c.on_subscribe, c.on_message = on_connect, on_subscribe, on_message
    try:
        c.connect(device.ip, 8883, keepalive=30)
        c.loop_start()
        answered.wait(timeout)
    finally:
        try:
            c.disconnect()
        finally:
            c.loop_stop()
    if "error" in state:
        raise state["error"]
    if "answer" not in state:
        if "sent" not in state:
            raise TimeoutError("The printer didn't let this connect in time. Nothing was sent.")
        raise Unconfirmed(f"The printer didn't answer to {body['command']!r}.")
    _verdict(state["answer"])
    return state["answer"]


# ------------------------------------------------------------------ single commands
def job(device, action: str) -> dict:
    return send(device, "print", {"command": {"pause": "pause", "resume": "resume", "stop": "stop"}[action], "param": ""})


def speed(device, level: str) -> dict:
    return send(device, "print", {"command": "print_speed", "param": str(SPEEDS[level])})


def light(device, on: bool, *, second: bool = False) -> dict:
    """Switch the chamber light and only address a second strip if the printer reported one."""
    answers = []
    nodes = ("chamber_light", "chamber_light2") if second else ("chamber_light",)
    for node in nodes:
        try:
            answers.append(send(device, "system", {"command": "ledctrl", "led_node": node, "led_mode": "on" if on else "off",
                                                   "led_on_time": 500, "led_off_time": 500, "loop_times": 1, "interval_time": 1000}))
        except (ControlError, OSError, RuntimeError) as exc:
            if node == "chamber_light":
                raise
            raise Unconfirmed(f"The first light accepted the change. The second did not confirm it. {exc}") from exc
    return answers[0]


def fan(device, name: str, percent: int) -> dict:
    # The controller uses 10% steps. A nonzero request must never round to "off".
    rounded = max(10, (percent + 5) // 10 * 10) if percent else 0
    return send(device, "print", {"command": "set_fan", "fan_index": FANS[name], "speed": rounded})


def airflow(device, mode: str) -> dict:
    return send(device, "print", {"command": "set_airduct", "modeId": AIRFLOW[mode], "submode": -1})


def temperature(device, part: str, celsius: int) -> dict:
    if part == "bed":
        return send(device, "print", {"command": "set_bed_temp", "temp": celsius})
    if part == "chamber":
        return send(device, "print", {"command": "set_ctt", "ctt_val": celsius})
    return send(device, "print", {"command": "set_nozzle_temp", "extruder_index": REPORT_INDEX[part], "target_temp": celsius})


def slot_ids(slot: str) -> tuple[int, int]:
    """(ams_id, slot_id) as the printer counts them, from a name used by printer_status: A2, HT-A, external spool (main nozzle)."""
    if m := re.fullmatch(r"([A-D])([1-4])", slot):
        return ord(m[1]) - 65, int(m[2]) - 1
    if m := re.fullmatch(r"HT-([A-H])", slot):
        return 128 + ord(m[1]) - 65, 0
    if m := re.fullmatch(r"external spool \((main|auxiliary) nozzle\)", slot):
        return EXTERNAL_ID[m[1]], 0
    raise ControlError(f"Unknown spool position {slot!r}")


def filament(device, slot: str | None, nozzle: str, now_c: int, then_c: int) -> dict:
    """Load an AMS slot into a nozzle, or with None unload what is in it."""
    body = {"command": "ams_change_filament", "curr_temp": now_c, "tar_temp": then_c, "extruder_id": REPORT_INDEX[nozzle]}
    if slot is None:
        return send(device, "print", {**body, "ams_id": 255, "target": 255, "slot_id": 255}, timeout=20)
    unit, place = slot_ids(slot)
    tray = unit * 4 + place if unit < 16 else 0
    return send(device, "print", {**body, "ams_id": unit, "target": tray or unit, "slot_id": place}, timeout=20)


# ------------------------------------------------------------------ starting a print
class _FileServer(ftplib.FTP_TLS):
    """The printer's file server: encrypted from the first byte, and every transfer has to continue the same TLS session."""

    def __init__(self, device, timeout: float = 30.0):
        if not prn.valid_pin(device.mqtt_sha256):
            raise prn.IdentityError("Pair the printer before uploading files.")
        super().__init__(context=prn._tls(device.mqtt_sha256), timeout=timeout)
        try:
            with socket.create_connection((device.ip, 990), timeout=timeout) as raw:
                self.sock = self.context.wrap_socket(raw, server_hostname=device.ip)
            self.host, self.port, self.af = device.ip, 990, self.sock.family
            self.file = self.sock.makefile("r", encoding=self.encoding)
            self.welcome = self.getresp()
            self.login("bblp", device.code, secure=False)  # the connection is encrypted already
            self.prot_p()
        except BaseException:
            self.close()
            raise

    def size(self, filename):
        # SIZE on a fresh FTP connection can fail or report the text-mode size.
        self.voidcmd("TYPE I")
        return super().size(filename)

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        with conn:
            return self.context.wrap_socket(conn, server_hostname=self.host, session=self.sock.session), size

    def store(self, name: str, path: Path) -> None:
        """Like storbinary, but doesn't hang on servers that never answer the end of the encryption."""
        self.voidcmd("TYPE I")
        with path.open("rb") as f, self.ntransfercmd(f"STOR {name}")[0] as conn:
            while block := f.read(1 << 16):
                conn.sendall(block)
            conn.settimeout(3)
            try:
                conn.unwrap().close()
            except (OSError, ssl.SSLError):
                pass
        self.voidresp()


def _size(device, name: str) -> int | None:
    server = _FileServer(device)
    try:
        return server.size(name)
    except ftplib.error_perm:
        return None  # not there
    finally:
        server.close()


def upload(device, path: Path, name: str) -> None:
    """Put a file on the printer's USB drive and check that all of it arrived."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}\.gcode\.3mf", name):
        raise ValueError("Unsuitable file name for the printer")
    size = path.stat().st_size
    try:
        server = _FileServer(device)
        try:
            server.store(name, path)
        except (TimeoutError, EOFError, ssl.SSLError):
            pass  # some servers close without a word at the end; the size tells whether it worked
        finally:
            server.close()
        if _size(device, name) != size:
            raise ControlError("The file didn't arrive in full. Nothing was started.")
    except ftplib.error_perm as e:
        if str(e).startswith("530"):
            raise prn.AuthenticationError("The printer's file server refused the access code. It changes when you refresh it on the "
                                          "printer's screen. Then pair again.") from e
        if str(e).startswith(("550", "552", "553")):
            raise ControlError("The printer couldn't save the file. Direct printing needs a USB drive in the printer, with room for "
                               f"{size / 1e6:.0f} MB.") from e
        raise ControlError(f"The printer's file server refused the file ({str(e)[:80]}).") from e
    except ConnectionRefusedError as e:
        raise ControlError("The printer's file server is off, so the file couldn't be sent. Nothing was started.") from e


def mapping(slots: dict[int, str], count: int) -> dict[str, Any]:
    """Which spool feeds each of the project's filaments, in both forms that Studio sends (get_ams_mapping_result)."""
    if not slots or any(type(n) is not int or not 1 <= n <= count for n in slots):
        raise ControlError("The spool mapping does not match the sliced filaments. Slice again.")
    flat, pairs = [], []
    for number in range(1, count + 1):
        if number not in slots:
            flat.append(-1)
            pairs.append({"ams_id": 255, "slot_id": 255})
            continue
        unit, place = slot_ids(slots[number])
        flat.append(-1 if unit in (254, 255) else unit * 4 + place if unit < 16 else unit)
        pairs.append({"ams_id": unit, "slot_id": place})
    return {"use_ams": any(n != -1 for n in flat), "ams_mapping": flat, "ams_mapping2": pairs}


def plate_type(path: Path, plate: int) -> str:
    """The build plate the slice was made for, in the printer's words. The printer compares it with what it sees."""
    with zipfile.ZipFile(path) as z:
        try:
            member = z.getinfo(f"Metadata/plate_{plate}.json")
            if member.file_size > 16 * 1024**2:
                raise ControlError("The plate metadata is too large. Slice again.")
            kind = json.loads(z.read(member)).get("bed_type")
        except (KeyError, ValueError, AttributeError):
            kind = None
    if not isinstance(kind, str) or not re.fullmatch(r"[a-z_]{3,40}", kind):
        raise ControlError("The slice doesn't say which build plate it is for. Slice it again.")
    return kind


DEFAULT_OPTIONS = {"bed_leveling": "auto", "flow_calibration": "auto", "timelapse": "off"}


def print_options(bed_leveling=None, flow_calibration=None, timelapse=None) -> dict[str, str]:
    """Requested overrides only. Omitted controls use the active route's defaults."""
    requested = {}
    for key, value in (("bed_leveling", bed_leveling), ("flow_calibration", flow_calibration),
                       ("timelapse", timelapse)):
        if value is None:
            continue
        if type(value) is bool:
            requested[key] = "on" if value else "off"
        elif key != "timelapse" and value in ("auto", "on", "off"):
            requested[key] = value
        else:
            raise ValueError(f"Invalid value for {key}")
    return requested


def _option_fields(options: dict[str, str]) -> dict:
    # SelectMachine.cpp PrintOption::getValueInt and the legacy on/off fields.
    flags = {"off": 0, "on": 1, "auto": 2}
    if any(k not in DEFAULT_OPTIONS or v not in flags or (k == "timelapse" and v == "auto")
           for k, v in options.items()):
        raise ControlError("Invalid print options. Review this print again.")
    actual = {**DEFAULT_OPTIONS, **options}
    bed, flow = actual["bed_leveling"], actual["flow_calibration"]
    return {"bed_leveling": bed == "on", "auto_bed_leveling": flags[bed],
            "flow_cali": flow == "on", "extrude_cali_flag": flags[flow], "timelapse": actual["timelapse"] == "on"}


def start(device, path: Path, plate: int, name: str, slots: dict[int, str], count: int, *, before_send,
          options: dict[str, str] | None = None) -> dict:
    """Upload a sliced file and request one plate using the reviewed options."""
    body = {
        "command": "project_file", "param": f"Metadata/plate_{plate}.gcode", "project_id": "0", "profile_id": "0",
        "task_id": "0", "subtask_id": "0", "subtask_name": name.removesuffix(".gcode.3mf"), "file": name, "url": USB + name,
        "md5": "", "bed_type": plate_type(path, plate), **_option_fields(options or {}),
        "nozzle_offset_cali": 2, "vibration_cali": False, "layer_inspect": True,
        "cfg": "0", **mapping(slots, count)}
    upload(device, path, name)
    before_send()  # an upload may take minutes, and the printer or the user's permission may have changed
    return send(device, "print", body, timeout=30)


def wait_for(read, done, seconds: float, every: float = 2.0) -> tuple[bool, dict | None]:
    """Read the printer's status until done(status), or until time is up. (whether it happened, the last status)"""
    end, last = time.monotonic() + seconds, None
    while True:
        try:
            last = read()
            if done(last):
                return True, last
        except (OSError, RuntimeError):
            pass
        if time.monotonic() >= end:
            return False, last
        time.sleep(every)
