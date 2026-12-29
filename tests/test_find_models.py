"""Read-only model lookup. Every directory and file here belongs to a disposable test."""
import json
import os
from urllib.parse import parse_qs, urlsplit

import pytest

from bambu_mcp import models
from test_x2d_regressions import api  # noqa: F401


def test_search_uses_only_configured_directory_and_returns_reusable_relative_names(api, tmp_path, monkeypatch):
    monkeypatch.delenv("BAMBU_MODEL_DIR", raising=False)
    root = tmp_path / "samples"
    group = root / "Handles"
    group.mkdir(parents=True)
    api.CONFIG.write_text(json.dumps({"model_dir": str(root)}))
    (tmp_path / "drawer.stl").touch()
    for name in ("Drawer.STL", "drawer.step", "Drawer Handle.STP", "Drawer.gcode.3mf", "Drawer.obj",
                 "Drawer.gcode", "Drawer.md", ".drawer.stl", "drawer\ntrick.stl"):
        (group / name).touch()
    (root / ".hidden").mkdir()
    (root / ".hidden/drawer.obj").touch()
    os.mkfifo(group / "drawer fifo.obj")
    result = api.find_models("DRAWER handle")
    assert result["local_status"] == "ok"
    assert result["local_files"][0] == "Handles/Drawer Handle.STP"
    assert set(result["local_files"]) == {
        "Handles/Drawer.STL", "Handles/drawer.step", "Handles/Drawer Handle.STP",
        "Handles/Drawer.gcode.3mf", "Handles/Drawer.obj",
    }
    assert all(api._resolve_path(name).is_relative_to(root) for name in result["local_files"])
    assert not result["more_matches"] and not result["scan_incomplete"]
    assert api.find_models("../drawer")["local_files"] == []


def test_limits_ranking_and_unicode(api, tmp_path, monkeypatch):
    root = tmp_path / "samples"
    root.mkdir()
    monkeypatch.setenv("BAMBU_MODEL_DIR", str(root))
    for name in ("Cafe\u0301 maker.step", "café.stl", "Tall cafe\u0301.stl"):
        (root / name).touch()
    result = api.find_models("CAFÉ", limit=2)
    assert result["more_matches"]
    assert len(result["local_files"]) == 2
    assert [models._fold(name) for name in result["local_files"]] == ["café.stl", "café maker.step"]


def test_no_symlinks_or_path_expansion(tmp_path):
    root = tmp_path / "samples"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "part.stl").touch()
    (root / "link").symlink_to(outside)
    (root / "part.step").symlink_to(outside / "part.stl")
    (root / "~").mkdir()
    (root / "~/part.stl").touch()
    assert models.find(root, "part", 10)["local_files"] == []
    redirected = models.find(root / "link", "part", 10)
    assert redirected["scan_incomplete"] and redirected["local_files"] == []


def test_directory_swap_cannot_escape_the_search(tmp_path, monkeypatch):
    root = tmp_path / "samples"
    (root / "child").mkdir(parents=True)
    (tmp_path / "secret.stl").touch()
    original = os.open

    def swap(name, flags, **kw):
        if name == "child":
            (root / name).rmdir()
            (root / name).symlink_to(tmp_path)
        return original(name, flags, **kw)

    monkeypatch.setattr(models.os, "open", swap)
    result = models.find(root, "secret", 10)
    assert result["scan_incomplete"] and result["local_files"] == []


def test_no_network_and_no_query_injection(tmp_path, monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: pytest.fail("Unexpected lookup"))
    phrase = "gear + β/轴 &x=#2"
    result = models.find(tmp_path / "missing", phrase, 10)
    assert result["scan_incomplete"] and "missing" in result["local_status"]
    for brand, key, host in [("MakerWorld", "keyword", "makerworld.com"), ("Printables", "q", "www.printables.com")]:
        parsed = urlsplit(result["web_search_urls"][brand])
        assert parsed.scheme == "https" and parsed.netloc == host and not parsed.fragment
        assert "%20" in parsed.query and "%2F" in parsed.query and parse_qs(parsed.query) == {key: [phrase]}


@pytest.mark.parametrize("query,limit", [("", 1), (" ", 1), ("a\nb", 1), ("b" * 161, 1),
                                          ("gear", 0), ("gear", 51), ("gear", True)])
def test_invalid_search(query, limit, tmp_path):
    with pytest.raises(ValueError):
        models.find(tmp_path, query, limit)


def test_entry_budget_and_depth(tmp_path, monkeypatch):
    for n in range(4):
        (tmp_path / f"part{n}.3mf").touch()
    monkeypatch.setattr(models, "_MAX_ENTRIES", 3)
    result = models.find(tmp_path, "part", 10)
    assert result["scan_incomplete"] and len(result["local_files"]) == 3
    monkeypatch.setattr(models, "_MAX_ENTRIES", 100)
    monkeypatch.setattr(models, "_MAX_DEPTH", 1)
    (tmp_path / "a/b").mkdir(parents=True)
    (tmp_path / "a/b/detail.obj").touch()
    result = models.find(tmp_path, "detail", 10)
    assert result["scan_incomplete"] and not result["local_files"]


def test_no_symlink_components_in_model_directory(tmp_path):
    (tmp_path / "real/models").mkdir(parents=True)
    (tmp_path / "real/models/part.step").touch()
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    result = models.find(tmp_path / "alias/models", "part", 10)
    assert result["scan_incomplete"] and not result["local_files"]
