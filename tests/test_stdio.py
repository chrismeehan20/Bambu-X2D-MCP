"""End-to-end checks through two real stdio clients, with no network or live printer."""
import asyncio
import base64
from contextlib import AsyncExitStack
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from test_x2d_regressions import api, make_project


def test_stdio_discovery_errors_images_and_concurrent_clients(api, tmp_path):
    make_project(api)
    params = StdioServerParameters(
        command=sys.executable, args=[str(Path(__file__).resolve().parents[1] / "run_server.py")], cwd=str(tmp_path),
        env={"BAMBU_MCP_HOME": str(tmp_path), "BAMBU_STUDIO_DATA": str(tmp_path / "empty"),
             "MPLCONFIGDIR": str(tmp_path / "matplotlib"),
             "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(tmp_path),
             "PATH": os.environ.get("PATH", "")},
    )

    async def exercise():
        async with AsyncExitStack() as stack:
            clients = []
            for _ in range(2):
                reader, writer = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(reader, writer))
                init = await session.initialize()
                assert init.server_info.name == "bambu-x2d"
                assert init.server_info.version == api.connection.version() != "unknown"
                clients.append(session)

            tools = {t.name: t for t in (await session.list_tools()).tools}
            assert tools["project_summary"].annotations.read_only_hint is True
            for name in ("analyze_printability", "optimize_orientation", "compare_slices", "find_models", "select_ams_slots"):
                assert tools[name].annotations.read_only_hint is True
            assert tools["watch_print"].annotations.open_world_hint is True
            assert tools["watch_print"].annotations.read_only_hint is False
            assert tools["studio_preset_update"].annotations.open_world_hint is True
            assert {"confirm", "action", "process_id"} <= set(tools["studio_preset_update"].input_schema["properties"])
            assert tools["undo"].annotations.destructive_hint is True
            result = await session.call_tool("watch_print", {"action": "status"})
            assert not result.is_error and result.structured_content["running"] is False
            result = await session.call_tool("analyze_printability", {"project": "Sample"})
            assert not result.is_error, result.content
            assert result.structured_content["plate"] == 1
            assert {"ams_slots", "flow_calibration", "bed_leveling", "timelapse"} <= set(
                tools["start_print"].input_schema["properties"])
            assert "include_ftps" in tools["health_check"].input_schema["properties"]
            assert tools["printer_camera"].annotations.open_world_hint is True
            for name, values in (("studio_preset_update", {}), ("start_print", {"project": "Sample"}), ("control_print", {"action": "stop"}),
                                 ("adjust_printer", {"light": "on"}), ("change_filament", {"nozzle": "main", "slot": "A1"})):
                assert tools[name].annotations.read_only_hint is False and tools[name].annotations.destructive_hint is True
                off = await session.call_tool(name, values)
                assert off.is_error and "turned off" in off.content[0].text
            res = await session.call_tool("project_summary", {"project": "Sample"})
            assert not res.is_error and res.structured_content["plates"] == 2
            error = await session.call_tool("undo", {"project": "Sample", "steps": 0})
            assert error.is_error and "positive" in error.content[0].text
            shot = await session.call_tool("render_preview", {"project": "Sample"})
            assert not shot.is_error and shot.content[0].mime_type == "image/png"
            assert base64.b64decode(shot.content[0].data).startswith(b"\x89PNG")
            for _ in range(3):
                replies = await asyncio.gather(*(
                    client.call_tool("move_object", {"project": "Sample", "object": "1", "dx": 1})
                    for client in clients))
                assert all(not response.is_error for response in replies)
            result = await session.call_tool("project_summary", {"project": "Sample"})
            assert result.structured_content["objects"][0]["center_xy_mm"] == [16.0, 120.0]
            assert len(list((api.WORKSPACE / "Sample/history").glob("*.3mf"))) == 6

    asyncio.run(asyncio.wait_for(exercise(), timeout=90))
