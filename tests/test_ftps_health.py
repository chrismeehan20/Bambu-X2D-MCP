"""Health checks use the authenticated upload transport without issuing any file operations."""
import ftplib
import json

import pytest

from bambu_mcp import connection, control, health, printer


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    config = tmp_path / "config.json"
    cfg = {"allow_gui": False, "printer": {"ip": "192.168.222.50", "serial": "20PFAKE001", "paired_serial": "20PFAKE001",
                       "mqtt_sha256": "a" * 64, "access_code": "fake-code"}}
    config.write_text(json.dumps(cfg))
    report = {"model": "X2D", "identity_verified": True, "only_bambu_apps_may_control": False}
    calls = []

    class Login:
        def __init__(self, device, timeout):
            assert device.mqtt_sha256 == "a" * 64 and device.ip == "192.168.222.50"
            calls.append(("login", timeout))

        def close(self):
            calls.append("close")

    monkeypatch.setattr(control, "_FileServer", Login)
    return config, cfg, report, calls


def test_optional_login(endpoint):
    config, cfg, report, calls = endpoint
    assert health._ftps(config, cfg, report)["status"] == "ok"
    assert calls == [("login", 8), "close"]


@pytest.mark.parametrize("change", [{"only_bambu_apps_may_control": True}, {"only_bambu_apps_may_control": None},
                                     {"only_bambu_apps_may_control": 0}, {"missing_fields": ["hms"]},
                                     {"model": "P1S"}, {"identity_verified": False}])
def test_inapplicable(endpoint, change):
    config, cfg, report, calls = endpoint
    assert health._ftps(config, cfg, {**report, **change})["status"] == "skipped"
    assert calls == []


def test_repair_before_login(endpoint):
    config, cfg, report, calls = endpoint
    config.write_text(json.dumps({"printer": {**cfg["printer"], "mqtt_sha256": "b" * 64}}))
    assert health._ftps(config, cfg, report)["status"] == "fail"
    assert not calls


@pytest.mark.parametrize("exception", [TimeoutError, EOFError, printer.IdentityError, ftplib.error_perm, ftplib.error_temp])
def test_untrusted_error_text_is_not_echoed(endpoint, monkeypatch, exception):
    config, cfg, report, _ = endpoint

    def fail(*args, **kwargs):
        raise exception("secret server response")

    monkeypatch.setattr(control, "_FileServer", fail)
    result = health._ftps(config, cfg, report)
    assert result["status"] == "fail" and "secret" not in str(result)


def test_file_server_is_opt_in_and_exposed_through_mcp(endpoint, tmp_path, monkeypatch):
    from bambu_mcp import server
    config, _, report, calls = endpoint
    report["nozzles"] = {name: {"diameter_mm": 0.4, "flow": "Standard"} for name in ("main", "auxiliary")}
    monkeypatch.setattr(connection, "status", lambda _: report)
    monkeypatch.setattr(server, "CONFIG", config)
    monkeypatch.setattr(server, "CACHE", tmp_path)
    monkeypatch.setattr(health.slicer, "BAMBU", tmp_path / "absent")
    monkeypatch.setattr(health.slicer, "studio_version", lambda: "test")
    assert server.health_check()["capabilities"]["ftps"] == "skipped" and not calls
    assert server.health_check(include_ftps=True)["capabilities"]["ftps"] == "ok"
    assert calls == [("login", 8), "close"]
