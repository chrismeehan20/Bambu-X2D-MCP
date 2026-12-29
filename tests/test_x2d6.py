"""What the first run on a real X2D showed."""
import errno
import socket

import pytest

from bambu_mcp import connection as conn
from bambu_mcp import printer as prn
from test_connection import config, modify
from test_x2d_regressions import api, checked, idle_status


def notice(code: str) -> dict:
    a, b, c, d = (int(x, 16) for x in code.split("-"))
    return {"attr": a << 16 | b, "code": c << 16 | d}


@pytest.mark.parametrize("code, text, status, where", [
    ("0500-0200-0003-000A", None, "ready", "notes"),  # seen on a real X2D that prints without trouble
    ("0500-0200-0002-0009", "Gateway unreachable detected", "ready", "notes"),
    ("0300-0100-0003-0001", "Linear rods need cleaning and lubrication now.", "ready", "notes"),
    ("0700-0100-0003-0001", "AMS A is undergoing dry cooling", "unknown", "unverified"),
    ("0300-0100-0002-0001", "Heatbed heating abnormal", "blocked", "problems"),
    ("0300-0100-0001-0001", None, "blocked", "problems"),
    ("0500-0200-0001-0001", None, "blocked", "problems"),
    ("0300-0100-0000-0001", None, "blocked", "problems"),
])
def test_only_messages_that_matter_stop_a_print(api, checked, monkeypatch, report, code, text, status, where):
    monkeypatch.setattr(prn, "_texts", lambda _: {code.replace("-", ""): text} if text else {})
    errors = prn.summarize(report(print_error=0, hms=[notice(code)]))["errors"]
    monkeypatch.setattr(api, "_status", lambda: {**idle_status(), "errors": errors})
    out = api.check_print("Sample")
    assert out["status"] == status and any(code in x for x in out[where]), out


def test_a_print_error_always_blocks(api, checked, monkeypatch):
    monkeypatch.setattr(api, "_status", lambda: {**idle_status(), "errors": {"print_error": {"code": "0300-8008"}, "hms": []}})
    assert api.check_print("Sample")["status"] == "blocked"


@pytest.mark.parametrize("error, words", [
    (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), "guest Wi-Fi"),
    (OSError(errno.EHOSTUNREACH, "No route to host"), "Local Network"),
    (TimeoutError("timed out"), "No answer"),
])
def test_a_failed_connection_says_what_to_try(config, monkeypatch, error, words):
    modify(config, allow_discovery=False)

    def fail(*_, **__):
        raise error

    monkeypatch.setattr(prn, "fetch_report", fail)
    with pytest.raises(conn.Unreachable, match=words):
        conn.status(config)


def test_other_errors_keep_their_own_words(config, monkeypatch):
    modify(config, allow_discovery=False)

    def fail(*_, **__):
        raise TimeoutError("No complete, fresh X2D report arrived within 12 seconds.")

    monkeypatch.setattr(prn, "fetch_report", fail)
    with pytest.raises(TimeoutError, match="fresh X2D report"):
        conn.status(config)


def test_terminal_is_not_blamed():
    assert "Local Network" not in conn._why_unreachable("192.0.2.1", TimeoutError("timed out"), in_terminal=True)


def test_an_empty_search_says_why(api, monkeypatch):
    monkeypatch.setattr(prn, "discover", lambda *_: [])
    monkeypatch.setattr(prn, "can_listen", lambda: False)
    assert "another program" in api.discover_printers()["note"]
    monkeypatch.setattr(prn, "can_listen", lambda: True)
    assert api.discover_printers()["printers"] == [] and "guest Wi-Fi" in api.discover_printers()["note"]


def test_a_port_that_is_taken_is_noticed(monkeypatch):
    # Studio can already be listening on 2021. Exercise real socket contention
    # on a temporary port while checking which port discovery would use.
    listen = prn._listener

    def temporary_listener(requested):
        assert requested == 2021
        return listen(port)

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:  # doesn't share, as some programs don't
        other.bind(("", 0))
        port = other.getsockname()[1]
        monkeypatch.setattr(prn, "_listener", temporary_listener)
        assert not prn.can_listen()
    assert prn.can_listen()
