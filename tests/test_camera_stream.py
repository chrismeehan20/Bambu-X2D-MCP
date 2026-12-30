"""Local socket pairs and a simulated decoder, with no printer access."""
from __future__ import annotations

import re
import socket
import threading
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
    video.demux = lambda **_: [SimpleNamespace(size=100, decode=lambda item=item: [item])
                               for item in video.decode.return_value]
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


@pytest.mark.parametrize("values, reason", [([], "sent no video"), ([frame(corrupt=True)], "no complete picture")])
def test_no_video_or_only_corrupt_frames_are_retryable(decoder, values, reason):
    decoder[0].decode.return_value = values
    with pytest.raises(prn.NoCameraFrame, match=reason):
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


def _answer_without_video(camera, requests, silent):
    """Accept every RTSP request as the X2D does, but never send a video packet."""
    sdp = (b"v=0\r\no=- 1 1 IN IP4 192.0.2.1\r\ns=x\r\nt=0 0\r\nm=video 0 RTP/AVP 96\r\n"
           b"a=rtpmap:96 H264/90000\r\na=control:track1\r\n")
    extra = {"DESCRIBE": b"Content-Type: application/sdp\r\nContent-Length: %d\r\n" % len(sdp),
             "SETUP": b"Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\nSession: 1\r\n"}
    pending = b""
    while data := camera.recv(65536):
        pending += data
        while b"\r\n\r\n" in pending:
            head, pending = pending.split(b"\r\n\r\n", 1)
            name = head.split()[0].decode()
            requests.append(name)
            if not silent and name != "TEARDOWN":  # the client has already gone by then
                camera.sendall(b"RTSP/1.0 200 OK\r\n" + re.search(rb"CSeq: \d+\r\n", head).group()
                               + extra.get(name, b"") + b"\r\n" + (sdp if name == "DESCRIBE" else b""))


@pytest.mark.parametrize("silent, expected", [(False, ["PLAY", "TEARDOWN"]), (True, ["OPTIONS"])])
def test_camera_without_video_is_named_and_its_session_is_closed(monkeypatch, silent, expected):
    remote, camera = socket.socketpair()
    monkeypatch.setattr(prn, "_connect_tls", lambda *_: remote)
    requests = []
    with camera:
        server = threading.Thread(target=_answer_without_video, args=(camera, requests, silent), daemon=True)
        server.start()
        started = time.monotonic()
        with pytest.raises(prn.NoCameraFrame, match="sent no video"):
            prn.camera_snapshot("192.0.2.1", "placeholder", timeout=1.5, fingerprint="b" * 64)
        assert time.monotonic() - started < 3
        server.join(timeout=2)
        assert not server.is_alive() and requests[-len(expected):] == expected


def test_a_late_cutoff_still_closes_the_session(monkeypatch):
    """The timer can run a little late. No idle timeout may drop the session before it."""
    remote, camera = socket.socketpair()
    monkeypatch.setattr(prn, "_connect_tls", lambda *_: remote)
    expire = prn._TlsRelay._expire
    monkeypatch.setattr(prn._TlsRelay, "_expire", lambda relay: (time.sleep(.05), expire(relay)))
    requests = []
    with camera:
        server = threading.Thread(target=_answer_without_video, args=(camera, requests, False), daemon=True)
        server.start()
        with pytest.raises(prn.NoCameraFrame, match="sent no video"):
            prn.camera_snapshot("192.0.2.1", "placeholder", timeout=1.5, fingerprint="b" * 64)
        server.join(timeout=2)
        assert requests[-2:] == ["PLAY", "TEARDOWN"]
