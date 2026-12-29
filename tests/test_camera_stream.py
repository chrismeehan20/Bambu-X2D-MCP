"""Local socket pairs and a simulated decoder, with no printer access."""
from __future__ import annotations

import socket
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import av
import pytest

from bambu_mcp import printer as prn


def frame(data=b"picture", *, corrupt=False):
    return SimpleNamespace(key_frame=False, is_corrupt=corrupt,
                           to_image=lambda: SimpleNamespace(save=lambda output, *args, **kwargs: output.write(data)))


@pytest.fixture
def decoder(monkeypatch):
    video = Mock()
    opened = Mock(return_value=nullcontext(video))
    monkeypatch.setattr(av, "open", opened)
    return video, opened


def test_keeps_initial_packets_and_accepts_first_complete_image(decoder):
    stream, opened = decoder
    stream.decode.return_value = [frame(b"bad", corrupt=True), frame(), frame(b"later")]
    assert prn._read_camera_frame(av, 12345, "placeholder", time.monotonic() + 5) == b"picture"
    opts = opened.call_args.kwargs
    assert opts["options"]["rtsp_transport"] == "tcp" and "nobuffer" not in opts["options"].values()
    assert all(0 < t <= 5 for t in opts["timeout"])


@pytest.mark.parametrize("values", [[], [frame(corrupt=True)]])
def test_no_video_or_only_corrupt_frames_are_retryable(decoder, values):
    decoder[0].decode.return_value = values
    with pytest.raises(prn.NoCameraFrame):
        prn._read_camera_frame(av, 12345, "placeholder", time.monotonic() + 5)


def test_open_and_decode_share_one_deadline(monkeypatch, decoder):
    clock = SimpleNamespace(monotonic=Mock(side_effect=[3., 6.]))
    monkeypatch.setattr(prn, "time", clock)
    decoder[0].decode.return_value = [frame()]
    with pytest.raises(prn.NoCameraFrame):
        prn._read_camera_frame(av, 12345, "placeholder", 5.)
    assert decoder[1].call_args.kwargs["timeout"] == (2., 2.)


@pytest.mark.parametrize("error, expected", [
    (RuntimeError("401 Unauthorized secret-data"), prn.AuthenticationError),
    (RuntimeError("403 Forbidden secret-data"), prn.AuthenticationError),
    (ValueError("invalid stream secret-data"), RuntimeError),
    (EOFError("closed secret-data"), prn.NoCameraFrame),
    (TimeoutError("slow secret-data"), prn.NoCameraFrame),
])
def test_failures_redact_and_restore_logging(decoder, caplog, error, expected):
    level = av.logging.get_level()
    decoder[1].side_effect = error
    with pytest.raises(expected) as caught:
        prn._read_camera_frame(av, 12345, "secret-data", time.monotonic() + 3)
    assert type(caught.value) is expected and av.logging.get_level() == level
    assert "secret-data" not in str(caught.value) + caplog.text


def test_close_drains_final_control_message_and_releases_both_sockets():
    remote, camera = socket.socketpair()
    with remote, camera:
        relay = prn._TlsRelay("192.0.2.1", 322, 2., remote)
        camera.settimeout(2.)
        with socket.create_connection(("127.0.0.1", relay.local_port), timeout=2.) as client:
            url = f"rtsp://127.0.0.1:{relay.local_port}/streaming/live/1".encode()
            client.sendall(b"TEAR")
            client.sendall(b"DOWN " + url + b" RTSP/1.0\r\nCSeq: 5\r\n\r\n")
        relay.close()
        with camera.makefile("rb") as f:
            assert f.read() == b"TEARDOWN rtsps://192.0.2.1:322/streaming/live/1 RTSP/1.0\r\nCSeq: 5\r\n\r\n"
        assert relay._drained.is_set()
        relay.close()


def test_absolute_timer_interrupts_a_stationary_stream():
    remote, camera = socket.socketpair()
    with remote, camera:
        relay = prn._TlsRelay("192.0.2.1", 322, .35, remote)
        try:
            with socket.create_connection(("127.0.0.1", relay.local_port), timeout=2.) as client:
                camera.sendall(b"test")
                assert client.recv(4) == b"test"
                assert client.recv(1) == b""
        finally:
            relay.close()
