"""Offline transport and trust tests. All devices are fakes, with no LAN traffic or Studio calls."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import socket
import ssl
import stat
from types import SimpleNamespace

import pytest

from bambu_mcp import connection as conn, printer as prn


SERIAL = "20PTESTPRINTER1"
PIN = "a" * 64
IP = "192.168.222.20"
NEW_IP = "192.168.222.21"


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setattr(prn, "known_printers_from_studio", lambda: [])
    monkeypatch.setattr(prn, "access_code_from_studio", lambda *_: pytest.fail("unexpected Studio lookup"))
    monkeypatch.setattr(prn, "discover", lambda *_: pytest.fail("unexpected network discovery"))
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: pytest.fail("unexpected TCP connection"))
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"printer": {"serial": SERIAL, "paired_serial": SERIAL, "ip": IP,
                                             "access_code": "dummy-value", "mqtt_sha256": PIN,
                                             "camera_sha256": "b" * 64}}))
    return path


def modify(config, **settings):
    data = json.loads(config.read_text())
    data["printer"].update(settings.pop("printer", {}))
    config.write_text(json.dumps({**data, **settings}))


@pytest.mark.parametrize("known", [[], ["01POTHERPRINTER"], [SERIAL, "20PTESTPRINTER2"]])
def test_bad_implicit_selection(config, monkeypatch, known):
    modify(config, printer={"serial": ""})
    monkeypatch.setattr(prn, "known_printers_from_studio", lambda: known)
    with pytest.raises(conn.ConfigurationError, match="serial"):
        conn.printer_conn(config)


def test_only_matching_x2d(config, monkeypatch):
    modify(config, printer={"serial": ""})
    monkeypatch.setattr(prn, "known_printers_from_studio", lambda: ["01POTHERPRINTER", SERIAL])
    assert conn.printer_conn(config).serial == SERIAL
    assert "dummy-value" not in repr(conn.printer_conn(config))
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


@pytest.mark.parametrize("change", [{"serial": "01PTESTPRINTER1"}, {"paired_serial": "20PTESTPRINTER2"},
                                    {"mqtt_sha256": ""}, {"ip": "printer.example.org"}, {"ip": "8.8.8.8"}])
def test_unpaired_or_wrong_device_sends_nothing(config, change):
    modify(config, printer=change)
    with pytest.raises(conn.ConfigurationError):
        conn.status(config)


@pytest.mark.parametrize("off", [False, "false", 0, None])
def test_each_feature_is_on_unless_turned_off(config, monkeypatch, off):
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": IP, "serial": SERIAL}])
    monkeypatch.setattr(prn, "camera_snapshot", lambda *_a, **_k: b"jpeg")
    assert conn.discover_printers(config) and conn.camera(config) == b"jpeg"
    modify(config, allow_discovery=off)
    with pytest.raises(conn.ConfigurationError, match="allow_discovery"):
        conn.discover_printers(config)
    assert conn.camera(config) == b"jpeg"
    modify(config, allow_camera=off)
    with pytest.raises(conn.ConfigurationError, match="allow_camera"):
        conn.camera(config)


def test_camera_learns_only_the_certificate_already_confirmed(config, monkeypatch):
    modify(config, printer={"camera_sha256": ""})
    monkeypatch.setattr(prn, "camera_snapshot", lambda ip, code, *, fingerprint, timeout=None: fingerprint.encode())
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *_a, **_k: "e" * 64)
    with pytest.raises(conn.ConfigurationError, match="--pair"):
        conn.camera(config)
    assert json.loads(config.read_text())["printer"]["camera_sha256"] == ""
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *_a, **_k: PIN)
    assert conn.camera(config) == PIN.encode()
    assert json.loads(config.read_text())["printer"]["camera_sha256"] == PIN


def test_tls_is_capped_for_firmware_that_ignores_newer_greetings():
    assert prn._tls(PIN).maximum_version == ssl.TLSVersion.TLSv1_2
    assert prn._enrollment_context().maximum_version == ssl.TLSVersion.TLSv1_2


@pytest.fixture
def terminal(monkeypatch):
    """A person at a terminal. Set answers in order; any other question fails the test."""
    answers, asked = [], []
    monkeypatch.setattr(conn, "at_terminal", lambda: True)

    def reply(question):
        asked.append(question)
        return answers.pop(0) if answers else pytest.fail(f"Unexpected question: {question}")

    monkeypatch.setattr("builtins.input", reply)
    monkeypatch.setattr("getpass.getpass", reply)
    return SimpleNamespace(answers=answers, asked=asked)


def test_pairing_finds_everything_itself(config, monkeypatch, report, terminal):
    config.write_text("{}")
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": NEW_IP, "serial": SERIAL, "name": "Workshop"},
                                                     {"ip": IP, "serial": "01POTHERPRINTER"}])
    monkeypatch.setattr(prn, "access_code_from_studio", lambda _: "studio-code")
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *_a, **_k: PIN)
    monkeypatch.setattr(prn, "camera_snapshot", lambda *_a, **_k: b"jpeg")
    monkeypatch.setattr(prn, "fetch_report", lambda ip, sn, code, *, fingerprint: report())
    terminal.answers[:] = ["y"]
    conn.pair(config)
    saved = json.loads(config.read_text())["printer"]
    assert (saved["ip"], saved["serial"], saved["mqtt_sha256"], saved["camera_sha256"]) == (NEW_IP, SERIAL, PIN, PIN)
    assert "access_code" not in saved  # Studio already keeps it


def test_pairing_asks_for_what_it_cannot_find(config, monkeypatch, report, terminal, capsys):
    config.write_text(json.dumps({"allow_discovery": False, "allow_camera": False}))
    monkeypatch.setattr(prn, "access_code_from_studio", lambda _: None)
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *_a, **_k: PIN)

    def fetch(ip, sn, code, *, fingerprint):
        if code != "right-code":
            raise prn.AuthenticationError("The printer refused the access code.")
        return report()

    monkeypatch.setattr(prn, "fetch_report", fetch)
    terminal.answers[:] = [SERIAL.lower(), IP, "yes", "wrong-code", "right-code"]
    conn.pair(config)
    saved = json.loads(config.read_text())["printer"]
    assert (saved["ip"], saved["serial"], saved["access_code"]) == (IP, SERIAL, "right-code")
    assert "right-code" not in capsys.readouterr().out


def test_pairing_prefers_the_printer_whose_certificate_names_it(config, monkeypatch, report, terminal, capsys):
    modify(config, allow_camera=False, printer={"mqtt_sha256": "", "paired_serial": ""})  # its old address is reused
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": NEW_IP, "serial": SERIAL}])

    def certificate(ip, port, serial=None):
        if ip == IP and serial:
            raise prn.IdentityError("another device")
        return "d" * 64 if ip == IP else PIN

    monkeypatch.setattr(prn, "certificate_fingerprint", certificate)
    monkeypatch.setattr(prn, "fetch_report", lambda *_a, **_k: report())
    terminal.answers[:] = ["y"]
    conn.pair(config)
    assert json.loads(config.read_text())["printer"]["ip"] == NEW_IP
    monkeypatch.setattr(prn, "discover", lambda *_: [])
    modify(config, printer={"ip": IP})
    terminal.answers[:] = ["n"]
    capsys.readouterr()
    with pytest.raises(conn.ConfigurationError, match="cancelled"):
        conn.pair(config)
    assert "doesn't mention this serial number" in capsys.readouterr().out


def test_pair_bound_to_terminal_and_user_approval(config, monkeypatch, report):
    monkeypatch.setattr(prn, "camera_snapshot", lambda *_a, **_k: b"jpeg")
    modify(config, printer={"paired_serial": "", "mqtt_sha256": ""})
    monkeypatch.setattr(conn, "at_terminal", lambda: False)
    with pytest.raises(conn.ConfigurationError, match="terminal"):
        conn.pair(config)
    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    monkeypatch.setattr(prn, "certificate_fingerprint",
                        lambda ip, port, **_: PIN if port == 8883 else "c" * 64)
    monkeypatch.setattr("builtins.input", lambda _: "")
    with pytest.raises(conn.ConfigurationError, match="cancelled"):
        conn.pair(config, True)
    assert not json.loads(config.read_text())["printer"]["mqtt_sha256"]
    monkeypatch.setattr("builtins.input", lambda _: "y")

    def fetch(ip, serial, code, *, fingerprint):
        assert (ip, serial, fingerprint) == (IP, SERIAL, PIN)
        assert not json.loads(config.read_text())["printer"]["mqtt_sha256"]
        return report()

    monkeypatch.setattr(prn, "fetch_report", fetch)
    conn.pair(config, True)
    d = conn.printer_conn(config)
    assert (d.serial, d.mqtt_sha256, d.camera_sha256) == (SERIAL, PIN, "c" * 64)
    assert stat.S_IMODE(config.stat().st_mode) == 0o600


def test_dhcp_after_success_only(config, monkeypatch, report):
    modify(config, allow_discovery=True)
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": NEW_IP, "serial": SERIAL}])
    attempts = []

    def fetch(ip, serial, code, *, fingerprint):
        assert (serial, fingerprint) == (SERIAL, PIN)
        attempts.append(ip)
        if ip == IP:
            raise ConnectionRefusedError()
        assert conn.printer_conn(config).ip == IP
        if len(attempts) == 2:
            raise prn.IdentityError("wrong device")
        return report()

    monkeypatch.setattr(prn, "fetch_report", fetch)
    with pytest.raises(prn.IdentityError):
        conn.status(config)
    assert conn.printer_conn(config).ip == IP
    result = conn.status(config)
    assert result["identity_verified"] and result["model"] == "X2D"
    assert attempts == [IP, NEW_IP, IP, NEW_IP]
    assert conn.printer_conn(config).ip == NEW_IP


def test_camera_confirmed_closed_vs_dhcp(config, monkeypatch):
    modify(config, allow_discovery=False)
    calls = []

    def snapshot(ip, code, *, fingerprint, timeout=None):
        assert fingerprint == "b" * 64
        calls.append(ip)
        if ip == IP:
            raise ConnectionRefusedError()
        return b"jpeg"

    monkeypatch.setattr(prn, "camera_snapshot", snapshot)
    monkeypatch.setattr(prn, "verify_endpoint", lambda *_: None)
    with pytest.raises(prn.CameraOff):
        conn.camera(config)
    modify(config, allow_discovery=True)
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": NEW_IP, "serial": SERIAL}])
    assert conn.camera(config) == b"jpeg"
    assert conn.printer_conn(config).ip == NEW_IP
    assert calls == [IP, IP, NEW_IP]


def test_mqtt_publishes_only_read_requests(config, report, monkeypatch):
    publications, subscriptions, cleanup = [], [], []
    replies = [report()]
    topic = f"device/{SERIAL}/report"

    class Client:
        def __init__(self, *a, **kw):
            assert not kw["reconnect_on_failure"]

        def tls_set_context(self, ctx):
            assert ctx.sslsocket_class is not ssl.SSLSocket

        def username_pw_set(self, user, code):
            assert user == "bblp"

        def connect(self, ip, port, **kw):
            assert (ip, port) == (IP, 8883)
            self.on_connect(self, None, {}, 0)

        def subscribe(self, path):
            subscriptions.append(path)

        def publish(self, path, payload):
            publications.append((path, json.loads(payload)))

        def loop_start(self):
            for r in replies:
                self.on_message(self, None, SimpleNamespace(topic=topic, retain=False, payload=json.dumps(r)))

        def disconnect(self):
            cleanup.append("disconnect")

        def loop_stop(self):
            cleanup.append("stop")

    monkeypatch.setattr(prn.mqtt, "Client", Client)
    assert conn.status(config)["identity_verified"]
    assert subscriptions == [topic]
    request = f"device/{SERIAL}/request"
    assert publications == [(request, {"pushing": {"sequence_id": "0", "command": "pushall"}}),
                            (request, {"info": {"sequence_id": "1", "command": "get_version"}})]
    assert cleanup == ["disconnect", "stop"]
    partial = report()
    nozzle = partial["print"]["device"].pop("nozzle")
    replies[:] = [partial, {"print": {"device": {"nozzle": nozzle}}}]
    with pytest.raises(TimeoutError, match="nozzle"):
        prn.fetch_report(IP, SERIAL, "dummy-value", 0.01, fingerprint=PIN)


@pytest.mark.parametrize("key", ["hms", "print_error", "gcode_state", "ams"])
def test_incomplete_reports_fail_closed(report, key):
    r = report()
    del r["print"][key]
    assert not prn._complete(r["print"])
    assert prn.summarize(r)["missing_fields"]


def test_missing_or_ambiguous_hotends(report):
    r = report()
    r["print"]["device"]["extruder"]["info"].pop()
    assert not prn._complete(r["print"])
    assert set(prn.summarize(r)["nozzles"]) == {"auxiliary"}
    r = report()
    del r["print"]["device"]["nozzle"]
    assert not prn._complete(r["print"])
    assert prn.summarize(r)["nozzles"]["main"]["diameter_mm"] is None


def test_rtsp_fragments_multiple_messages_bodies_and_binary():
    local, remote = b"rtsp://127.0.0.1:1234", b"rtsps://printer:322"
    line = b"DESCRIBE " + local + b"/stream RTSP/1.0\r\n"
    headers = b"Referer: " + local + b"\r\nContent-Length: 4\r\n\r\n"
    body = b"\x00ab$"
    rtcp = b"$\x00\x00\x04\r\n\r\n"
    request = line + headers + body + rtcp
    expected = line.replace(local, remote) + headers + body + rtcp
    for step in (1, 7, len(request) * 2):
        stream = request * 2
        parser = prn._RtspRequests(local, remote)
        assert b"".join(parser.feed(stream[i:i+step]) for i in range(0, len(stream), step)) == expected * 2
    with pytest.raises(ValueError):
        parser.feed(b"x" * (prn._RtspRequests.HEADER_LIMIT + 1))


@pytest.mark.parametrize("camera", [False, True])
def test_tls_checks_before_application_data(tmp_path, monkeypatch, camera):
    """A local AF_UNIX socket pair, no listening ports. Reject a substituted certificate before MQTT CONNECT."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, SERIAL)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(minutes=1)).sign(key, hashes.SHA256()))
    pem = tmp_path / "test.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM) +
                    key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(pem)
    good = hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()

    def receive(peer):
        try:
            with server.wrap_socket(peer, server_side=True) as s:
                return s.recv(4096)
        except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError):
            return b""  # a refused TLS peer closes immediately without an application record

    for pin in (good, PIN):
        local, peer = socket.socketpair()
        with ThreadPoolExecutor(max_workers=1) as executor, local, peer:
            peer.settimeout(3)
            future = executor.submit(receive, peer)
            if camera:
                monkeypatch.setattr(socket, "create_connection", lambda *a, **kw: local)
                if pin == good:
                    with prn._connect_tls(IP, prn.CAMERA_PORT, prn._tls(pin)) as s:
                        s.sendall(b"synthetic RTSP bytes")
                        assert future.result() == b"synthetic RTSP bytes"
                else:
                    with pytest.raises(prn.IdentityError):
                        prn._connect_tls(IP, prn.CAMERA_PORT, prn._tls(pin))
                    assert future.result() == b""
                continue
            client = prn.mqtt.Client(prn.mqtt.CallbackAPIVersion.VERSION2)
            client.tls_set_context(prn._tls(pin))
            client.username_pw_set("bblp", "dummy-value")
            monkeypatch.setattr(client, "_create_socket_connection", lambda: local)
            if pin == good:
                client.connect(IP, 8883)
                assert b"dummy-value" in future.result()
                client.disconnect()
            else:
                with pytest.raises(prn.IdentityError):
                    client.connect(IP, 8883)
                assert future.result() == b""


def test_health_checks_default_families_and_respects_opt_ins(config, monkeypatch, tmp_path):
    from bambu_mcp import health

    class Presets:
        def __init__(self, cache):
            pass

        def trusted_machine(self, name):
            return {"default_print_profile": "process", "default_filament_profile": ["filament"]}

        def fits_printer(self, *args):
            return True

        def resolve(self, kind, name):
            return {"layer_height": 0.2}  # default filament is incomplete

    monkeypatch.setattr(health.profiles, "PresetLibrary", Presets)
    monkeypatch.setattr(health.slicer, "BAMBU", tmp_path)
    monkeypatch.setattr(health.slicer, "studio_version", lambda: "testing")
    monkeypatch.setattr(health.slicer, "missing_cli_flags", lambda: [])
    monkeypatch.setattr(health.slicer, "studio_gui_instances", lambda: pytest.fail("unexpected GUI"))
    monkeypatch.setattr(conn, "camera", lambda *_: pytest.fail("unexpected camera"))
    modify(config, printer={"mqtt_sha256": ""})
    check = health.run(config, tmp_path)
    assert check["capabilities"]["local_slicer"] == "fail"
    assert check["capabilities"]["printer_status"] == "warn"
    assert check["capabilities"]["camera"] == check["capabilities"]["studio_window"] == "skipped"
    assert not check.get("baseline_updated")
    assert "dummy-value" not in json.dumps(check)


def test_camera_keeps_image_in_memory_and_decode_errors_private(config, monkeypatch, caplog):
    from contextlib import nullcontext
    import av

    def connect(ip, port, context, timeout):
        assert context.sslsocket_class is not ssl.SSLSocket
        return nullcontext()

    closed = []
    relay = SimpleNamespace(local_port=1234, close=lambda: closed.append(True))
    monkeypatch.setattr(prn, "_connect_tls", connect)
    monkeypatch.setattr(prn, "_TlsRelay", lambda *_: relay)
    frame = SimpleNamespace(key_frame=True, to_image=lambda: SimpleNamespace(
        save=lambda output, *a, **kw: output.write(b"jpeg")))
    decoder = SimpleNamespace(demux=lambda **kw: [SimpleNamespace(size=100, decode=lambda: [frame])])
    monkeypatch.setattr(av, "open", lambda *a, **kw: nullcontext(decoder))
    modify(config, allow_camera=True)
    level = av.logging.get_level()
    assert conn.camera(config) == b"jpeg"
    assert len(closed) == 1 and av.logging.get_level() == level

    def failed(url, **kw):
        raise RuntimeError(f"401 Unauthorized {url}")

    monkeypatch.setattr(av, "open", failed)
    with pytest.raises(prn.AuthenticationError) as exc:
        conn.camera(config)
    assert "dummy-value" not in str(exc.value) and "dummy-value" not in caplog.text
    assert len(closed) == 2 and av.logging.get_level() == level


def test_missing_slot_id_never_becomes_a1(report):
    r = report()
    del r["print"]["ams"]["ams"][0]["tray"][1]["id"]
    assert not prn._complete(r["print"])
    trays = prn.summarize(r)["ams"][0]["trays"]
    assert [t["slot"] for t in trays] == ["A1", "A3", "A4"]


def test_rejected_login_does_not_persist_pairing(config, monkeypatch):
    modify(config, printer={"paired_serial": "", "mqtt_sha256": ""})
    original = config.read_text()
    monkeypatch.setattr(conn, "at_terminal", lambda: True)
    monkeypatch.setattr(prn, "certificate_fingerprint", lambda *_a, **_kw: PIN)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    monkeypatch.setattr("getpass.getpass", lambda _: "another-code")

    def refused(*a, **kw):
        raise prn.AuthenticationError("refused")

    monkeypatch.setattr(prn, "fetch_report", refused)
    with pytest.raises(prn.AuthenticationError):
        conn.pair(config)
    assert config.read_text() == original
