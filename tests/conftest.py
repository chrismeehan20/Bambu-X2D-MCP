import json
import os
import tempfile
from pathlib import Path

import pytest

HERE = Path(__file__).parent


def pytest_configure(config):
    # Module-level imports in test files resolve Studio and workspace paths during collection.
    temp = tempfile.TemporaryDirectory(prefix="bambu_mcp_tests_")
    config.add_cleanup(temp.cleanup)
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    for key in ("BAMBU_MCP_HOME", "BAMBU_STUDIO_DATA", "MPLCONFIGDIR", "CODEX_HOME"):
        path = Path(temp.name) / key
        path.mkdir()
        patch.setenv(key, str(path))


@pytest.fixture
def report():
    d = json.loads((HERE / "x2d_report.json").read_text())

    def make(name="push_dual_nozzle", **top):
        p = json.loads(json.dumps(d[name]))
        p.update(top)
        return {"print": p, "info": d["get_version"]}
    return make


@pytest.fixture(scope="session")
def srv():
    from bambu_mcp import profiles, server, slicer
    if not slicer.BAMBU.exists():
        pytest.skip("Bambu Studio isn't installed")
    if not profiles._has_presets(profiles.SYSTEM_DIR):
        pytest.skip("Bambu Studio's presets aren't readable")
    return server


@pytest.fixture(scope="session")
def models(tmp_path_factory):
    import trimesh
    d = tmp_path_factory.mktemp("models")
    trimesh.creation.box((40, 30, 10)).export(d / "base.stl")
    trimesh.creation.cylinder(12, 18).export(d / "knob.stl")
    trimesh.creation.box((252, 252, 3)).export(d / "panel.stl")
    return d
