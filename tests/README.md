# Test the X2D connector

Run from the project root with Python 3.12 or later and uv.

```sh
uv sync --frozen --group dev
.venv/bin/python -m pytest -q
```

The tests set temporary paths before package imports. They use disposable models, synthetic archives and simulated reports. They do not send traffic to a printer, drive the Studio GUI or use local printer credentials. The tests for control use a stand-in printer and a stand-in Studio window. Some TLS tests use local socket pairs. Integration tests run the installed Bambu Studio command line. They skip when Studio or its presets are unavailable.

| Files | Coverage |
|---|---|
| `test_preparation.py`, `test_x2d_nozzle_roundtrip.py` | Geometry, real support comparisons and orientation trials, and exported dual-nozzle assignments |
| `test_job_settings.py`, `test_studio_device.py`, `test_ftps_health.py` | Per-job AMS routing, switches, permission and identity checks, named adjustment controls, login-only checks |
| `test_watch.py`, `test_find_models.py` | Duplicate workers, interrupted watches, notification privacy, local searches and site links |
| `test_studio.py`, `test_workflow.py`, `test_x2d_studio_regressions.py`, `test_preset_safety.py` | Real X2D slicing, settings, presets, material counts, conversion, arrangement, selective orientation, two plates and the PETG undo scenario |
| `test_revision.py`, `test_project_geometry.py`, `test_x2d_regressions.py` | Archive bounds, settings, XML, topology, plate and instance handling, invalidation, preflight, export policy, simulated GUI outcomes |
| `test_status.py`, `test_connection.py` | Status decoding, topic and payload checks, pairing, TLS, opt-ins, discovery, camera and fragmented RTSP messages |
| `test_everyday_projects.py` | Layer pauses, old slices, ordinary settings, spools that aren't Bambu's, project files as models, the Studio script and setup |
| `test_review_and_slices.py` | Custom G-code approval, files with only a slice, reusing their settings, every outcome of opening a file in Studio |
| `test_x2d4_review.py` | The 15 tests from ChatGPT's review of x2d.4 |
| `test_x2d5.py` | Copies of old slices, incomplete toolpaths, pause heights, the approval dialog, reused settings, added materials, camera consent, a new printer, adding the connector to apps, the sandbox check |
| `test_x2d6.py` | Printer messages in the pre-print check, explanations for a failed connection and an empty search |
| `test_x2d7.py` | Who may control the printer, the two steps before a print, changes in between, refusals and missing answers, limits, uploads, Studio's Send window and buttons |
| `test_chat_approval.py` | Chat-only starts in both modes, optional local prompts, config migration, exact import review, expiry and lost permissions |
| `test_control_safety.py` | Approval and expiry, mode changes, cross-client starts, lost replies, simulated MQTT and USB transfers, real CLI slice through a simulated print |
| `test_camera_access.py`, `test_camera_stream.py` | Cross-process camera access, stream deadlines, decoder errors, permission changes and local relay shutdown |
| `test_focus_return.py`, `test_preset_dialog.py`, `test_studio_update.py`, `test_preset_choice.py` | App focus restoration, BBL identity, single-use update choices and cancellation |
| `test_bed_review.py`, `test_multipart_summary.py` | Camera exposure and lamp retry, per-part filament assignments, nozzle reach |
| `test_studio_slice.py`, `test_review_resume.py` | Sliced-only Studio preview, checksum and plate verification, interrupted reviews |
| `test_studio_buttons.py`, `test_studio_cards.py`, `test_studio_focus.py`, `test_studio_open.py` | Synthetic colour and tray readings, option recognition, guarded mouse events and process selection |
| `test_ui_safety.py` | Studio identity, focus, labels, spool order, ambiguous actions, dialog and desktop behavior with stand-ins |
| `test_connection_safety.py` | Pairing, authorization, telemetry, setup and health checks |
| `test_mac_app.py`, `test_launcher_setup.py`, `test_mac_permissions.py`, `test_permission_cli.py` | Disposable launcher builds, icon and signature checks, upgrade failures, separate client registrations, read-only diagnostics and simulated permission requests. The real build tests use the C compiler when available and ad-hoc signing on macOS. |
| `test_upgrade.py` | In-place upgrades with temporary registrations and a stand-in dependency installer. Covers signed launcher reuse, signature and executable changes, failed updates, Python and CLI-only installations, and shell argument handling. |
| `test_studio_window.py`, `test_review_and_slices.py`, `test_control_safety.py` | Preview ownership, cross-project reuse, stale processes, startup crashes, ambiguous handoffs, guarded cleanup and changes to staged files before dispatch. |
| `test_studio_toolbar.py`, `test_print_recovery.py` | Disabled and changing split buttons, mixed display scales, focus and pointer changes, delayed dialogs, cross-client pauses, recovery messages and one-use approvals. |
| `test_studio_health_batch.py` | Read-only background menu inspection, transient application lookups, permission denials, ambiguous commands and shared time limits. |
| `test_slice_safety.py` | Archive limits, revision checks, events, temperature parsing, checksums and bounded previews |
| `test_stdio.py` | Two actual MCP server processes, negotiated capabilities, structured output, errors, PNG preview, concurrent edits and history |

`x2d_report.json` is a reduced test fixture derived from [ha-bambulab](https://github.com/greghesp/ha-bambulab/blob/main/tests/pybambu/X2D.json).
It uses a fictional job name, test spool identifiers and a documentation network address. Serial numbers and network records were removed.
See [third-party notices](../THIRD_PARTY_NOTICES.md) for the contributors’ MIT license.
