"""Watch tests use simulated telemetry, a stand-in HTTPS client and local detached workers."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import time

import pytest

from bambu_mcp import connection, printer, watch
from test_x2d_regressions import api  # noqa: F401


def _config(path, **extra):
    # No IP address, discovery or credential source, even in the detached worker.
    serial = "20PTEST01"
    cfg = {"printer": {"serial": serial, "paired_serial": serial, "mqtt_sha256": "a" * 64},
           "allow_control": False, "allow_gui": False, "allow_discovery": False,
           "use_bambu_studio_access_code": False, **extra}
    connection._write(path, cfg)


def _status(state="RUNNING", **fields):
    return dict({"identity_verified": True, "model": "X2D", "state": state, "job": "private.stl",
                 "progress_percent": 30, "layer": "44/110",
                 "errors": {"print_error": None, "hms": []}}, **fields)


def test_offline_pauses_and_completion_are_deduplicated():
    tracker = watch._Tracker(30)
    states = ["IDLE", "PREPARE", "RUNNING", "PAUSE", "PAUSE", None, None,
              "RUNNING", "FINISH", "FINISH", "IDLE", "RUNNING", "FAILED"]
    observed = [tracker.sample(_status(s) if s else None, i)[0] for i, s in enumerate(states)]
    assert observed == [[], ["started"], [], ["paused"], [], ["offline"], [],
                        ["reconnected", "resumed"], ["finished"], [], [], ["started"], ["failed"]]


@pytest.mark.parametrize("state", ["FINISH", "FAILED", "IDLE"])
def test_no_claim_for_a_stale_job_on_start(state):
    assert watch._Tracker(10).sample(_status(state), 0)[0] == []


def test_idle_after_print_or_job_change_is_not_reported_as_done():
    tracker = watch._Tracker(10)
    tracker.sample(_status(), 0)
    assert tracker.sample(_status(job="other"), 1)[0] == ["changed"]
    assert tracker.sample(_status("IDLE"), 2)[0] == ["idle"]


def test_faults_and_payload_fields_are_bounded_and_safe():
    problem = {"level": "fatal", "code": "123", "meaning": "do not relay this"}
    status = _status(layer="1/200\nmalicious", progress_percent=999,
                     errors={"hms": [problem], "print_error": None})
    tracker = watch._Tracker(10)
    events, data = tracker.sample(status, 0)
    assert events == ["started", "fault"]
    assert data == {"state": "RUNNING", "progress_percent": None, "layer": None}
    assert tracker.sample(status, 60)[0] == []
    status["errors"]["print_error"] = problem | {"code": "444"}
    assert tracker.sample(status, 120)[0] == ["fault"]
    assert tracker.sample(_status("strange\ntext"), 180) == (
        ["unknown"], {"state": "UNKNOWN", "progress_percent": 30, "layer": "44/110"})


def test_stall_needs_observable_progress_and_resets_on_pause_and_offline():
    tracker = watch._Tracker(10)
    assert tracker.sample(_status(), 0)[0] == ["started"]
    assert not tracker.sample(_status(), 599)[0]
    assert tracker.sample(_status(), 600)[0] == ["stalled"]
    assert not tracker.sample(_status(), 601)[0]
    assert tracker.sample(_status(layer="45/110"), 602)[0] == ["progressing"]
    assert tracker.sample(_status("PAUSE"), 603)[0] == ["paused"]
    assert not tracker.sample(_status("PAUSE"), 5000)[0]
    assert tracker.sample(_status(), 6000)[0] == ["resumed"]
    assert tracker.sample(None, 6500)[0] == ["offline"]
    assert tracker.sample(_status(), 8000)[0] == ["reconnected"]
    for now in (9000, 12000):
        assert not tracker.sample(_status(progress_percent=None, layer=None), now)[0]


@pytest.mark.parametrize("url", [
    "http://untrusted.example/token", "https://a:b@host.example", "https://[abc", "https://host:0",
    "https://example.org/#token", "https://host\nsecret", "https://host//other", {"host": "secret"},
])
def test_webhook_config_rejects_bad_urls_without_echoing(url, tmp_path):
    config = tmp_path / "config.json"
    _config(config, watch_webhook=url)
    with pytest.raises(connection.ConfigurationError) as err:
        watch._settings(config)
    assert "secret" not in str(err.value) and "token" not in str(err.value)


@pytest.mark.parametrize("code,accepted", [(204, True), (302, False), (401, False), (None, False)])
def test_webhook_uses_https_does_not_follow_redirects_or_repeat(monkeypatch, code, accepted):
    calls = []

    class MockHTTPS:
        def __init__(self, host, port, timeout):
            assert host == "hooks.example" and port == 9000 and 0 < timeout <= 5

        def request(self, method, path, data, headers):
            calls.append((method, path))
            assert json.loads(data)["events"] == [{"message": "paused"}]
            assert headers["Content-Type"] == "application/json"
            if code is None:
                raise TimeoutError("private token")

        def getresponse(self):
            return self

        def __enter__(self):
            self.status = code
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            calls.append("closed")

    monkeypatch.setattr(watch.http.client, "HTTPSConnection", MockHTTPS)
    assert watch._notify("https://hooks.example:9000/abc?xyz", [{"message": "paused"}]) is accepted
    assert calls == [("POST", "/abc?xyz"), "closed"]


@pytest.fixture
def sample_watch(api, monkeypatch):
    _config(api.CONFIG, watch_webhook="https://hooks.example/secret")
    monkeypatch.setattr(watch, "_launch", lambda *_: None)
    api.watch_print("start")
    return api.CONFIG, api.CACHE / "watch" / "watch.json"


def test_worker_no_credentials_or_metadata_in_results_and_delivery_failure_is_observable(
        api, sample_watch, monkeypatch):
    config, path = sample_watch
    sent = []

    def notify(url, events):
        sent.extend(events)
        path.with_name("stop").touch()
        return False

    monkeypatch.setattr(connection, "status", lambda _: _status("PAUSE"))
    monkeypatch.setattr(watch, "_notify", notify)
    watch._worker(config, path)
    out = api.watch_print("events")
    assert not out["running"] and out["status"] == "stopped"
    assert out["events"] == sent and out["events"][0]["delivery"] == "failed"
    for value in ("secret", "hooks.example", "private.stl", "20PTEST01"):
        assert value not in json.dumps(out) + path.read_text()


@pytest.mark.parametrize("failure", ["stop", "pairing", "disabled", "auth", "identity", "url"])
def test_worker_discard_telemetry_on_revocation_or_stop(failure, sample_watch, monkeypatch):
    config, path = sample_watch

    def status(_):
        if failure == "stop":
            path.with_name("stop").touch()
        elif failure == "auth":
            raise printer.AuthenticationError("secret")
        elif failure == "identity":
            return _status(identity_verified=False)
        else:
            cfg = connection._config(config)
            if failure == "pairing":
                cfg["printer"]["mqtt_sha256"] = "b" * 64
            elif failure == "disabled":
                cfg["allow_watch"] = False
            else:
                cfg["watch_webhook"] = "https://new.example/secret"
            connection._write(config, cfg)
        return _status("PAUSE")

    monkeypatch.setattr(connection, "status", status)
    monkeypatch.setattr(watch, "_notify", lambda *_: pytest.fail("Unexpected webhook"))
    watch._worker(config, path)
    data = json.loads(path.read_text())
    assert data["events"] == [] and "secret" not in path.read_text()
    assert ("error" in data) == (failure != "stop")


def test_history_bound_and_deduplication(api, sample_watch, monkeypatch):
    config, path = sample_watch
    samples = [_status("PAUSE" if i % 2 else "RUNNING") for i in range(120)]
    calls = []

    def status(_):
        if samples:
            return samples.pop()
        raise printer.IdentityError()

    monkeypatch.setattr(connection, "status", status)
    monkeypatch.setattr(watch, "_notify", lambda *args: calls.append(args) or True)
    monkeypatch.setattr(watch.time, "sleep", lambda _: None)
    watch._worker(config, path)
    assert len(calls) == 120
    assert len(api.watch_print("events", limit=100)["events"]) == 100
    assert len(api.watch_print("events", limit=2)["events"]) == 2


def test_invalid_parameters_offline_status_and_no_implicit_start(api):
    assert api.watch_print() == {"status": "stopped", "running": False, "events": []}
    for kwargs in ({"action": "print"}, {"interval_seconds": 1}, {"stall_minutes": 0}, {"limit": 101}):
        with pytest.raises(api.ToolError):
            api.watch_print(**kwargs)
    with pytest.raises(api.ToolError, match="Pair"):
        api.watch_print("start")
    _config(api.CONFIG, allow_watch=False)
    with pytest.raises(api.ToolError, match="disabled"):
        api.watch_print("start")


def test_watch_directory_cannot_be_redirected(api, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    api.CACHE.mkdir(exist_ok=True)
    (api.CACHE / "watch").symlink_to(outside)
    with pytest.raises(api.ToolError):
        api.watch_print()
    assert not list(outside.iterdir())


def _wait(api, phase):
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        reply = api.watch_print()
        if reply["status"] == phase:
            return reply
        time.sleep(0.05)
    pytest.fail(f"No {phase} response. Last response was {reply!r}")


def test_detached_real_launch_pairing_failure(api):
    # No address, no discovery and no credentials. The child exits before any network I/O.
    _config(api.CONFIG)
    assert api.watch_print("start")["status"] == "starting"
    assert _wait(api, "interrupted")["running"] is False


def test_concurrent_clients_share_one_detached_watcher_and_stop_it(api, tmp_path, monkeypatch):
    _config(api.CONFIG)
    original = watch.subprocess.Popen
    processes = []
    # Substitute only the printer read in the child process. Preserve the actual inherited lock,
    # startup path, stdio detachment, worker loop and stop protocol.
    stub = tmp_path / "worker.py"
    stub.write_text(
        "import sys, runpy\n"
        f"sys.path.insert(0, {str(Path(watch.__file__).resolve().parents[1])!r})\n"
        "from bambu_mcp import connection\n"
        f"connection.status = lambda _: {_status()!r}\n"
        f"runpy.run_path({watch.__file__!r}, run_name='__main__')\n"
    )

    def launch(args, **kwargs):
        assert kwargs["start_new_session"] and kwargs["stdin"] == kwargs["stdout"] == kwargs["stderr"] == -3
        args[2] = str(stub)
        proc = original(args, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(watch.subprocess, "Popen", launch)
    try:
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: api.watch_print("start", interval_seconds=20), range(8)))
        assert all(reply["running"] for reply in results)
        assert len(processes) == 1
        assert _wait(api, "watching")["events"][0]["kind"] == "started"
        assert api.watch_print("start", interval_seconds=30)["interval_seconds"] == 20
        assert len(processes) == 1
        assert api.watch_print("stop")["status"] == "stopping"
        assert not _wait(api, "stopped")["running"]
        assert processes[0].wait(timeout=2) == 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)


def test_unknown_telemetry_keeps_prior_job_context():
    tracker = watch._Tracker(5)
    assert tracker.sample(_status(), 0)[0] == ["started"]
    assert tracker.sample(_status("UNKNOWN"), 5)[0] == ["unknown"]
    assert not tracker.sample(_status("UNKNOWN"), 10)[0]
    assert tracker.sample(_status("FINISH"), 15)[0] == ["finished"]
    tracker.sample(_status(), 20)
    assert tracker.sample(_status("FINISH", job="other"), 25)[0] == ["unconfirmed"]


def test_history_belongs_to_paired_printer(api, sample_watch, monkeypatch):
    config, path = sample_watch
    monkeypatch.setattr(connection, "status", lambda _: _status("PAUSE"))
    monkeypatch.setattr(watch, "_notify", lambda *_: path.with_name("stop").touch() or True)
    watch._worker(config, path)
    first = api.watch_print()
    assert first["events"] and first["stale"]
    cfg = connection._config(config)
    cfg["printer"]["mqtt_sha256"] = "b" * 64
    connection._write(config, cfg)
    changed = api.watch_print("events")
    assert not changed["events"] and "latest" not in changed


def test_worker_cannot_replace_newer_watch(sample_watch, monkeypatch):
    config, path = sample_watch
    newer = {"watch_id": "other"}

    def status(_):
        connection._write(path, newer)
        return _status("PAUSE")

    monkeypatch.setattr(connection, "status", status)
    monkeypatch.setattr(watch, "_notify", lambda *_: pytest.fail("Superseded watch sent data"))
    watch._worker(config, path)
    assert connection._config(path) == newer
