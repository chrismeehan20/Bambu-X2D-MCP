"""No printer, network, Studio calls or system camera. Only the lock tests use a second Python process."""
from contextlib import contextmanager
import stat
import subprocess
import sys
from unittest.mock import Mock

import pytest

from bambu_mcp import connection as conn, printer as prn
from test_connection import config, modify, IP, NEW_IP, SERIAL

PIN = "b" * 64


class Clock:
    def __init__(self):
        self.now = 10.0
        self.pauses = []
        self.on_pause = None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        assert seconds > 0 and len(self.pauses) < 100
        self.now += seconds
        self.pauses.append(seconds)
        if self.on_pause:
            self.on_pause()


@pytest.fixture
def clock(monkeypatch):
    fake = Clock()
    monkeypatch.setattr(conn, "time", fake)
    return fake


@pytest.fixture
def snapshot(monkeypatch):
    read = Mock(return_value=b"new frame")
    monkeypatch.setattr(prn, "camera_snapshot", read)
    return read


def test_retry_only_unavailable_video_once(config, clock, snapshot):
    snapshot.side_effect = [prn.NoCameraFrame("quiet stream"), b"fresh"]
    assert conn.camera(config) == b"fresh"
    assert [c.kwargs for c in snapshot.call_args_list] == [
        {"fingerprint": PIN, "timeout": 7.0}, {"fingerprint": PIN, "timeout": 10.0}]
    assert clock.pauses == [.5]
    assert stat.S_IMODE(config.with_name(".camera.lock").stat().st_mode) == 0o600


def test_both_streams_silent_never_return_a_cached_picture(config, clock, snapshot):
    assert conn.camera(config) == b"new frame"
    snapshot.reset_mock()
    snapshot.side_effect = prn.NoCameraFrame("no video")
    with pytest.raises(prn.NoCameraFrame, match="no video"):
        conn.camera(config)
    assert snapshot.call_count == 2 and clock.pauses == [.5]


@pytest.mark.parametrize("failure", [
    prn.AuthenticationError("denied"), prn.IdentityError("unrecognized"), prn.CertificateConflict("pin changed"),
    prn.CameraOff("disabled"), RuntimeError("decode failure"), PermissionError("blocked"),
])
def test_no_reconnect_for_permanent_error(config, clock, snapshot, failure):
    snapshot.side_effect = failure
    with pytest.raises(type(failure)):
        conn.camera(config)
    assert snapshot.call_count == 1 and not clock.pauses


@pytest.mark.parametrize("settings", [
    {"allow_camera": False}, {"printer": {"camera_sha256": "d"*64}}, {"control_epoch": "changed"},
    {"printer": {"access_code": "changed"}}, {"printer": {"ip": NEW_IP}}, {"printer": {"mqtt_sha256": "f"*64}},
])
def test_no_retry_after_settings_change_in_cooldown(config, clock, snapshot, settings):
    snapshot.side_effect = prn.NoCameraFrame("no video")
    clock.on_pause = lambda: modify(config, **settings)
    with pytest.raises(conn.ConfigurationError, match="settings changed"):
        conn.camera(config)
    assert snapshot.call_count == 1


def test_no_third_camera_connection_after_transient_then_network_error(config, clock, snapshot):
    snapshot.side_effect = [prn.NoCameraFrame(), ConnectionRefusedError()]
    with pytest.raises(conn.Unreachable):
        conn.camera(config)
    assert snapshot.call_count == 2


def test_dhcp_change_and_retry_share_one_attempt_limit(config, clock, snapshot, monkeypatch):
    monkeypatch.setattr(prn, "discover", lambda *_: [{"ip": NEW_IP, "serial": SERIAL}])
    snapshot.side_effect = [ConnectionRefusedError(), prn.NoCameraFrame()]
    with pytest.raises(prn.NoCameraFrame):
        conn.camera(config)
    assert [c.args[0] for c in snapshot.call_args_list] == [IP, NEW_IP]
    assert conn.printer_conn(config).ip == IP


@pytest.mark.parametrize("elapsed", [16.0, 22.0])
def test_single_budget_includes_discovery_and_wait_time(config, clock, snapshot, elapsed):
    def slow(*args, **kwargs):
        if snapshot.call_count == 1:
            clock.now += elapsed
        else:
            clock.now += kwargs["timeout"]
        raise prn.NoCameraFrame()

    snapshot.side_effect = slow
    with pytest.raises(prn.NoCameraFrame):
        conn.camera(config)
    assert snapshot.call_count == (2 if elapsed == 16 else 1)
    assert clock.now - 10 <= 22
    if elapsed == 16:
        assert snapshot.call_args.kwargs["timeout"] == 5.5


@contextmanager
def other_client(config):
    """Acquire the connector's per-installation camera lock in a separate process."""
    script = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_CREAT | os.O_WRONLY, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("locked", flush=True)
sys.stdin.readline()
"""
    with subprocess.Popen([sys.executable, "-I", "-B", "-c", script, str(config.with_name(".camera.lock"))],
                          text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
        def release():
            if not child.stdin.closed:
                child.stdin.close()
                child.wait(timeout=5)
        try:
            assert child.stdout.readline().strip() == "locked"
            yield release
        finally:
            release()


def test_another_process_cannot_hold_the_client_indefinitely(config, clock, snapshot):
    with other_client(config):
        with pytest.raises(RuntimeError, match="Another connector client"):
            conn.camera(config)
        assert 0 < sum(clock.pauses) <= 3.01
        assert not snapshot.called
        # Config operations are independent. A busy stream cannot block turning off access.
        with conn._locked(config):
            modify(config, allow_camera=False)
    with pytest.raises(conn.ConfigurationError, match="turned off"):
        conn.camera(config)


@pytest.mark.parametrize("revoke", [True, False])
def test_queued_capture_rechecks_permission_after_other_client_exits(config, clock, snapshot, revoke):
    with other_client(config) as release:
        def unlock():
            if revoke:
                modify(config, allow_camera=False)
            release()

        clock.on_pause = unlock
        if revoke:
            with pytest.raises(conn.ConfigurationError, match="settings changed"):
                conn.camera(config)
            assert not snapshot.called
        else:
            assert conn.camera(config) == b"new frame"
            assert snapshot.call_count == 1
        assert len(clock.pauses) == 1


def test_no_outbound_request_for_symlinked_lock(config, snapshot):
    config.with_name(".camera.lock").symlink_to(config)
    with pytest.raises(OSError):
        conn.camera(config)
    assert not snapshot.called and conn.printer_conn(config).ip == IP
