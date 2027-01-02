"""Offline checks for enrollment, permission changes, telemetry and installer behavior."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import json
import stat

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
import pytest

from bambu_mcp import connection as conn, health, printer as prn, setup_cli
from test_connection import config, IP, modify, NEW_IP, PIN, SERIAL, terminal


OTHER = "20PTESTPRINTER2"


def certificate(cn, san=None):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, cn)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + timedelta(days=1)))
    if san:
        cert = cert.add_extension(x509.SubjectAlternativeName([x509.DNSName(san)]), critical=False)
    return cert.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


def test_wrong_serial_cannot_be_enrolled_as_unnamed(config, monkeypatch, terminal):
    modify(config, allow_discovery=False)
    for der in (certificate(OTHER), certificate(SERIAL, OTHER), b"invalid"):
        peer = SimpleNamespace(getpeercert=lambda **_: der)
        monkeypatch.setattr(prn, "_connect_tls", lambda *_: nullcontext(peer))
        with pytest.raises(prn.CertificateConflict):
            conn.pair(config)
    assert not terminal.asked


def test_unnamed_identity_uses_single_probe(config, monkeypatch):
    calls = []
    peer = SimpleNamespace(getpeercert=lambda **_: certificate("printer"))

    def connect(*_):
        calls.append(True)
        return nullcontext(peer)

    monkeypatch.setattr(prn, "_connect_tls", connect)
    ip, pin, named = conn._reach(conn._config(config), SERIAL, [], lambda: [])
    assert ip == IP and not named and prn.valid_pin(pin) and len(calls) == 1


def test_stale_address_can_be_replaced_but_never_trusted(config, monkeypatch):
    certs = {IP: certificate(OTHER), NEW_IP: certificate("printer", SERIAL)}
    monkeypatch.setattr(prn, "_connect_tls", lambda ip, *_: nullcontext(
        SimpleNamespace(getpeercert=lambda **_: certs[ip])))
    ip, pin, named = conn._reach(conn._config(config), SERIAL, [], lambda: [{"ip": NEW_IP, "serial": SERIAL}])
    assert ip == NEW_IP and named and prn.valid_pin(pin)


def test_camera_with_conflicting_identity_gets_no_credentials(config, monkeypatch):
    peer = SimpleNamespace(getpeercert=lambda **_: certificate(OTHER))
    monkeypatch.setattr(prn, "_connect_tls", lambda *_: nullcontext(peer))
    monkeypatch.setattr(prn, "camera_snapshot", lambda *a, **kw: pytest.fail("unauthorized camera"))
    conn._pair_camera(config, conn.printer_conn(config), "")
    assert conn._config(config)["printer"]["camera_sha256"] == "b" * 64


def test_revoked_camera_consent_during_prompt(config, monkeypatch):
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *a, **kw: "d" * 64)
    monkeypatch.setattr(prn, "camera_snapshot", lambda *a, **kw: pytest.fail("unauthorized camera"))
    monkeypatch.setattr(conn, "_yes", lambda *_: modify(config, allow_camera=False) or True)
    conn._pair_camera(config, conn.printer_conn(config), "")
    assert conn._config(config)["allow_camera"] is False


def test_no_frame_returned_if_permission_revoked_mid_capture(config, monkeypatch):
    monkeypatch.setattr(prn, "camera_snapshot", lambda *a, **kw: modify(config, allow_camera=False) or b"jpeg")
    with pytest.raises(conn.ConfigurationError, match="Camera settings changed"):
        conn.camera(config)


def test_pair_change_during_status_read(config, monkeypatch, report):
    monkeypatch.setattr(prn, "fetch_report", lambda *a, **kw: modify(config, printer={"mqtt_sha256": "e" * 64}) or report())
    with pytest.raises(conn.ConfigurationError, match="settings changed"):
        conn.status(config)


def test_conflicting_status_identity_is_not_verified(config, monkeypatch, report):
    modify(config, allow_discovery=False)
    response = {**report(), "info": {"module": [{"name": "ota", "sn": OTHER}]}}
    monkeypatch.setattr(prn, "fetch_report", lambda *a, **kw: response)
    with pytest.raises(prn.IdentityError):
        conn.status(config)


@pytest.mark.parametrize("case,error,published", [
    ("authentication", prn.AuthenticationError, 0), ("busy", ConnectionError, 0),
    ("subscription", ConnectionError, 0), ("publish", ConnectionError, 1),
    ("subscription refused", ConnectionError, 2), ("unrelated", TimeoutError, 2),
])
def test_read_failure_preserves_cause_and_cleans_up(monkeypatch, report, case, error, published):
    sent, cleanup = [], []

    class Client:
        def __init__(self, *args, **kwargs):
            assert kwargs["reconnect_on_failure"] is False

        def tls_set_context(self, ctx): pass
        def username_pw_set(self, name, code): pass
        def connect(self, *args, **kwargs): pass
        def disconnect(self): cleanup.append("disconnect")
        def loop_stop(self): cleanup.append("stop")

        def subscribe(self, topic):
            self.topic = topic
            return int(case == "subscription"), 1

        def publish(self, topic, request):
            sent.append(json.loads(request))
            return SimpleNamespace(rc=int(case == "publish"))

        def loop_start(self):
            self.on_connect(self, None, None, {"authentication": 135, "busy": 137}.get(case, 0))
            if case == "subscription refused":
                self.on_subscribe(self, None, 1, [128])
            elif case == "unrelated":
                for topic, retained, command in ((self.topic, True, "push_status"), ("other", False, "push_status"),
                                                  (self.topic, False, "pause")):
                    payload = json.dumps(report(command=command))
                    self.on_message(self, None, SimpleNamespace(topic=topic, retain=retained, payload=payload))

    monkeypatch.setattr(prn.mqtt, "Client", Client)
    with pytest.raises(error):
        prn.fetch_report(IP, SERIAL, "placeholder", timeout=0.01, fingerprint=PIN)
    assert len(sent) == published and cleanup == ["disconnect", "stop"]


def test_enabling_control_requires_stable_pairing(config, terminal, monkeypatch):
    modify(config, printer={"paired_serial": ""})
    with pytest.raises(conn.ConfigurationError):
        conn.set_control(config, True)
    modify(config, printer={"paired_serial": SERIAL})
    monkeypatch.setattr(conn, "_yes", lambda *_: modify(config, printer={"mqtt_sha256": "c" * 64}) or True)
    with pytest.raises(conn.ConfigurationError):
        conn.set_control(config, True)
    assert not conn.may_control(conn._config(config))


def test_approval_mode_change_during_consent_is_rejected(config, terminal, monkeypatch):
    modify(config, confirm_print_on_mac=True)
    monkeypatch.setattr(conn, "_yes", lambda *_: modify(config, confirm_print_on_mac=False) or True)
    with pytest.raises(conn.ConfigurationError):
        conn.set_control(config, True)
    assert not conn.may_control(conn._config(config))


def test_permissions_bind_to_printer_and_studio_name(config, terminal):
    assert not conn.enabled({}, "allow_control")
    terminal.answers[:] = ["y", "y", "y"]
    conn.set_control(config, True)
    initial = conn.control_binding(conn._config(config))
    assert initial
    modify(config, printer={"ip": NEW_IP})
    assert conn.control_binding(conn._config(config)) == initial
    conn.set_control(config, False)
    conn.set_control(config, True)
    renewed = conn.control_binding(conn._config(config))
    assert renewed and renewed != initial
    conn.set_studio_name(config, "Workshop")
    cfg = conn._config(config)
    assert conn.studio_name(cfg) == "Workshop" and conn.control_binding(cfg) != renewed
    conn.set_studio_name(config, "")
    assert not conn.studio_name(conn._config(config))
    with pytest.raises(conn.ConfigurationError):
        conn.set_studio_name(config, "Bambu Lab X2D")
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.parametrize("serial,pin", [(OTHER, PIN), (SERIAL, "c" * 64)])
def test_replacement_requires_new_opt_in(config, serial, pin):
    modify(config, allow_control=True, printer={"studio_name": "Desk A"})
    cfg = conn._config(config)
    device = conn.Device(IP, serial, "unused", pin, "", False)
    assert conn._update(config, cfg, device, pairing=True)
    saved = conn._config(config)
    assert conn.studio_name(saved) == "" and not conn.may_control(saved)
    if serial != SERIAL:
        assert not saved["printer"].get("access_code")


@pytest.mark.parametrize("value", ["bad value", None, True, -1, 2**64, [], {}])
def test_invalid_control_mode_is_not_direct(report, value):
    status = prn.summarize(report(fun=value))
    assert status["only_bambu_apps_may_control"] is None
    assert health._control(status, False)["status"] == health.WARN


@pytest.mark.parametrize("value", [None, [], "missing", 2])
def test_bad_usb_status_not_ready(report, value):
    status = prn.summarize(report(fun="0", sdcard=value))
    assert status["only_bambu_apps_may_control"] is False and status["usb_drive"] is None
    assert health._control(status, False)["status"] == health.WARN
    assert prn.summarize(report(fun="20000000"))["only_bambu_apps_may_control"] is True


def test_ambiguous_telemetry_fails_closed(report):
    p = report()["print"]
    p["ams"]["ams"][0]["tray"][1]["id"] = "0"
    p["device"]["extruder"]["info"][0]["snow"] = "not a word"
    p["device"]["bed"]["info"]["temp"] = True
    p["hms"] = [{}]
    assert {"ams.ams", "device.extruder.info", "device.bed.info.temp", "hms"} <= set(prn.missing_fields(p))
    assert prn._loaded("not a word") is None


def test_spool_change_detected_without_returning_rfid(report):
    tray = report()["print"]["ams"]["ams"][0]["tray"][1]
    before = prn._tray(tray)
    assert before.get("spool_id") and tray["tag_uid"] not in json.dumps(before)
    tray["tag_uid"] = "0123456789ABCDEF"
    assert prn._tray(tray)["spool_id"] != before["spool_id"]
    tray.update(tag_uid="00000000", tray_uuid="")
    assert "spool_id" not in prn._tray(tray) and prn._tray(tray)["remaining_percent"] == "unknown"


def test_setup_never_silently_takes_a_camera_picture(config, monkeypatch):
    calls = []
    monkeypatch.setattr(conn, "at_terminal", lambda: False)
    setup_cli.run(config, lambda want_camera: calls.append(want_camera) or {"overall": "ok", "checks": []})
    assert calls == [False]


def test_setup_preserves_other_copy_and_simultaneous_changes(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    content = '[mcp_servers.bambu-x2d]\ncommand = "/old/python"\n'
    path.write_text(content)
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: pytest.fail("wrong copy"))
    setup_cli.let_codex_wait(path, require_current=True)
    other = content + "tool_timeout_sec = 77\n"
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: path.write_text(other))
    setup_cli.let_codex_wait(path)
    assert path.read_text() == other and not list(tmp_path.glob("*.backup-*"))


def test_cli_checks_removal_and_scopes_user_registration(monkeypatch):
    operations = []
    entries = {setup_cli.NAME: {"command": "old"}}
    monkeypatch.setattr(setup_cli, "_cli_entry", lambda tool, name: entries.get(name))

    def run(command, **kw):
        action = command[2]
        operations.append(command)
        if action == "add":
            entries[command[command.index("--") - 1]] = {"command": setup_cli.COMMAND[0], "args": setup_cli.COMMAND[1:]}
        if action == "remove":
            assert command[-2:] == ["--scope", "user"]
        failed = action == "remove" and command[3] == setup_cli.NAME or action == "get" and command[3].endswith("-new")
        return SimpleNamespace(returncode=int(failed), stdout="old", stderr="")

    monkeypatch.setattr(setup_cli.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(setup_cli.subprocess, "run", run)
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: True)
    assert not setup_cli.add_to_cli("claude", "Test", ["--scope", "user"])
    assert [cmd[2] for cmd in operations].count("add") == 1


def test_cli_spare_not_removed_without_confirmation(monkeypatch):
    monkeypatch.setattr(setup_cli, "_cli_entry", lambda tool, name: {"command": "other server"})

    def run(cmd, **kw):
        assert cmd[2] == "get"
        return SimpleNamespace(returncode=0, stdout="other server", stderr="")

    answers = iter([True, False])
    monkeypatch.setattr(setup_cli.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(setup_cli.subprocess, "run", run)
    monkeypatch.setattr(setup_cli, "_ask", lambda *_: next(answers))
    assert not setup_cli.add_to_cli("codex", "Test", [])


def test_health_check_says_why_there_is_no_picture(config, monkeypatch, tmp_path):
    monkeypatch.setattr(conn, "status", Mock(side_effect=conn.ConfigurationError("not needed here")))
    monkeypatch.setattr(conn, "camera", Mock(side_effect=prn.NoCameraFrame("The X2D camera sent no video.")))
    result = health.run(config, tmp_path, include_camera=True)
    check = next(c for c in result["checks"] if c["check"] == "printer_camera")
    assert check["status"] == "fail" and check["detail"] == "The X2D camera sent no video."
