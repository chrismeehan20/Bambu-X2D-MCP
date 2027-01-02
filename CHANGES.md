# Bambu X2D MCP changes

## 0.3.7

- Wait until Studio has finished loading a preview. Studio shows the file name in its title bar while its Loading window is still open. Earlier versions looked once at that moment and stopped with "The connector preview changed or could not be verified", mostly with larger files. The connector now keeps checking for up to 90 seconds and needs two identical readings.
- Open every preview in a new Studio window instead of driving File > Open Project in the existing one. That route depended on focus, the file chooser and prompts it could not see, and could run into a two-minute timeout.
- Quit the previous preview first if it is an unchanged slice. An editable copy, an edited window or one that is frozen or asking something stays open, and the result says so. It can no longer stop a new preview. The connector still never force-quits Studio.
- Name the dialog Studio is waiting on within seconds, for example "Customized Preset" for a file with your own filament profiles. After you answer it, a new print review resumes the same copy.
- Log the result, duration and reason of every attempt to open a preview.

## 0.3.6

- Read Studio's Configuration update prompt when macOS is in dark mode, so `studio_preset_update` can show the version and notes and press the approved button. Studio swaps the light and dark colors of this prompt there, and earlier versions refused it without clicking.

## 0.3.5

- Recognize the Print plate button when macOS is in dark mode. Studio draws it in a different green there, so 0.3.4 always stopped with `plate_unverified` before opening the Send dialog.

## 0.3.4

- Check Studio in the background without activating it. Verify the process through System Events and read the window list and Open Project menu directly with batched Accessibility queries. Recheck a briefly empty macOS application list before reporting a missing process.
- If a paired X2D is printing and the same single background window matches that job before and after a stalled menu check, report the menu as unverified. Preserve the last complete diagnostic baseline.
- Wait for a stable, enabled Print plate button on the verified Studio preview. Recheck the label, button, window and pointer after hover. Open the dialog once without relying on a keyboard shortcut.
- Check that Studio retains focus while selecting the file. Repeat only read-only window scans if macOS invalidates a window reference during a transition.
- Report a blocked review separately from a potentially dispatched print. Include a cropped toolbar image when available and tell clients to check for an active job before considering a fresh review.
- Pause repeat attempts on the same slice for a minute across local clients after an unconfirmed Print plate click. Keep the existing single-use approval and final Send checks.

## 0.3.3

- Reuse one verified Studio preview across projects and clients in a workspace. Leave personal windows, edited documents and older untracked previews alone.
- Keep the Open dialog and Go to Folder field tied to the selected process. Recheck the destination folder and document when Studio closes the chooser. An uncertain result stops the operation.
- Verify a private staging copy before review and dispatch. Replace an obsolete sliced preview with a disabled Open menu only after confirming that the old process exited.
- Wait for the requested title before inspecting a newly launched Studio window. Pause after a startup crash and avoid duplicate launches.
- Upgrade in place with `bash setup.sh --upgrade`. Verify the existing signed launcher and Claude Desktop registration before and after dependency installation. Preserve pairing, client settings and chat approval preferences.

## 0.3.2

- Identify the program responsible for macOS permissions when possible. On an inconclusive lookup, ask the user to verify the program in the macOS prompt.
- Offer a locally signed **Bambu X2D Connector** launcher for Claude Desktop. Keep verified builds in Application Support and retain existing registrations if a new build fails. Claude Code and Codex keep their Python commands and custom settings.
- Use the X2D icon in Finder and the Codex skill. Sign the icon with the launcher and verify it when reusing an existing build.
- Report Accessibility and Screen Recording separately in `health_check`, even when the printer is offline. Use `--check-permissions` for a local check. The verified launcher can request each entry separately with `--request-screen-recording` or `--request-accessibility`.
- Report the connector version loaded at startup in both the MCP handshake and health checks, so clients still running older code can be identified after an upgrade.
- Pause only the action that requires a missing permission. Keep AI print starts inside the connector’s review and approval flow in both modes. General screen assistance requires consent and is limited to navigation and diagnosis.

## 0.3.1

- Serialize camera access across local clients, retain the initial video packets and close camera sessions cleanly. Reconnect once when a stream stalls. Discard corrupt and late frames.
- Verify preset installations against the installed BBL manifest, including when Studio flags the same document as modified. A downloaded package alone cannot confirm installation.
- If a background Studio instance stops answering before a job action, activate the verified job window once and read it afresh. Health checks and preset inspection stay in the background.
- Restore the previous app after automated Studio interactions when Studio still has focus and no intervening app switch is detected. Background checks and explicit document opening keep their existing behavior.
- Review the visible BBL preset version and release notes from chat with `studio_preset_update`. Answer only the verified prompt after an explicit Install or Cancel choice. Leave application installers, firmware and follow-up questions alone.
- Request a visual plate check from the assistant during print review. If the camera image is dark, turn on the chamber light and take another frame. Ask for a separate bed check only if the view is inconclusive. Always wait for approval of the exact job in chat.
- Use the lamp nodes reported by the paired printer. A single-strip X2D no longer receives a request for a nonexistent second strip.
- Prefer visible Studio documents without blocking dialogs. Bound health probes and Accessibility reads, and distinguish an unresponsive app from a permission denial.
- Report the effective project filament and nozzle reach of individual solids, including text inlays in multipart models.
- Give Studio a single-plate Preview copy with the original toolpath and no editable geometry. Check both the original slice and the review copy before sending.
- Verify the exact macOS process, document, dialog, filament swatches and tray labels. Account for display colour profiles, option outlines and dropdown arrows. Recheck the full dialog after restoring focus. Use guarded session mouse events for custom Studio controls that ignore process-directed mouse input.
- Resume recent identical unoffered documents after Studio prompts. Check the approval deadline just before clicking. Report an unconfirmed Studio send separately from a blocked click. Recognize Studio's exact job name with its .gcode suffix and select a matching Device window when other projects are open.

## 0.3.0

First standalone release of [Bambu X2D MCP](https://github.com/chrismeehan20/Bambu-X2D-MCP), based on x2d.9. The Python distribution and console entry point are now `bambu-x2d-mcp`. The existing `bambu_mcp` imports, `run_server.py`, client registration and chat approval defaults remain compatible.

- Find local models and prepare search links for MakerWorld and Printables with `find_models`.
- Analyze mesh quality, contact, thin walls, removal risks and nozzle reach with `analyze_printability`. Compare real Studio estimates on temporary copies with `compare_slices` and `optimize_orientation`.
- Check per-job filament choices with `select_ams_slots`. Carry those choices, leveling, calibration and timelapse into the reviewed job. Regular mode verifies the visible Studio controls.
- Monitor prints after disconnecting with `watch_print`. Retrieve local history from chat and optionally deliver events to a configured HTTPS webhook.
- Request Device adjustments in regular mode when Studio provides an unambiguous accessible control. Verify the result against live status. Unsupported layouts stop the operation.
- Optionally check the Developer Mode file server login with `health_check(include_ftps=true)` or `--check --ftps`. This does not upload a file.
- Include the [companion skill](skills/bambu-x2d/SKILL.md), separate third-party notices, a de-identified fixture, original printer status descriptions and additional Studio and simulated printer tests.

## 0.2.0+x2d.9

### Changes since x2d.8

- Print starts and custom G-code imports now use chat approval by default. Each Mac dialog is independently optional.
- Existing settings are preserved. Use `.venv/bin/python run_server.py --chat-only` once to update an older configuration without changing printer access.
- Chat approval is reported as a normal configuration in health checks. Developer Mode supports direct print starts with `allow_gui` disabled. Regular mode still requires an accessible Studio window.
- Custom G-code approval requires the full list of commands and a recent review of the same file and destination. The connector checks saved approvals again before sending, exporting or handing the slice to Studio.

## x2d.8 changes since x2d.7

- Starts now require an explicit mode report, the same paired printer and control permission, the reviewed slice revision and matching reported spool details. A Mac dialog asks you to confirm printing by default. See [control setup](README.md#control-the-printer-from-the-chat).
- Regular mode checks the Studio process, window, printer, job, filament assignments and current controls. Use `--studio-name` when the full serial is hidden. Slice one plate for automatic Studio sending.
- Developer Mode checks the USB drive and printer certificate, verifies the upload in binary mode, then rechecks live conditions. Project names with spaces or non-ASCII characters now produce portable upload names.
- A lost reply or uncertain click no longer prompts a second attempt. A short hold shared by local clients protects against delayed starts. Partial adjustments, temperature refusals and missing telemetry get explicit results.
- Pairing, setup and health checks handle changed certificates, revoked permissions, camera consent and partial failures. Automatic registration checks for concurrent edits.
- Slice validation now checks duplicate records, layer commands, toolpath completeness and temperature limits. Stale managed exports remain identifiable after project removal. Large files and preview memory use have bounds.

## x2d.7 changes since x2d.6

| Area | Change |
|---|---|
| Control | New, and off until you turn it on with `--control on`: `start_print`, `control_print` (pause, resume, stop), `adjust_printer` (light, speed, temperatures, fans, airflow) and `change_filament`. |
| Both printer modes | In normal mode it presses Studio's own buttons. With LAN Only and Developer Mode it sends commands directly. It never signs commands or gets around the printer's check. |
| Starting a print | Two steps with your yes in between, bound to one slice, its spools and ten minutes. Everything is checked again before sending, and the printer is asked afterwards whether that job started. |
| Pre-print check | A print that was stopped no longer blocks the next one. There's a note to clear the plate. |
| Status | `printer_status` shows whether there's a USB drive, and whether the printer takes commands only from Bambu's apps. |
| Codex | Setup offers to let Codex wait 15 minutes for this connector. Its default is 60 seconds, and slicing can take longer. |
| Setup and health check | Both show the version. With control on, the health check says which way prints are started and what is still missing. |

## x2d.6: changes since x2d.5

From the first run on a real X2D.

| Area | Change |
|---|---|
| Pre-print check | Any message on the printer used to block a print, even one that Bambu gives no text for. Now fatal and serious ones block, messages about the AMS have to be checked first, and the rest are notes. So are messages about the printer's Wi-Fi or account. |
| Printer messages | `printer_status` says how serious each one is, and says so if Bambu gives no text for it. |
| Connection problems | A refused connection and no answer now get their own explanation. Guest Wi-Fi is mentioned. The advice to give Terminal access to the local network was wrong and is gone. |
| Network search | An empty result says why that may be, including when another program keeps the port to itself. `discover_printers` returns `printers` and a `note`. |
| Health check | Says that files open in a second Studio window if this app isn't allowed to control the open one. |

## x2d.5: changes since x2d.4

Most of these come from ChatGPT's review of x2d.4. Its 15 failing tests are in `tests/test_x2d4_review.py` and pass now.

| Area | Change |
|---|---|
| Old slices | A slice made here is recognised by its content, so a copy or export of an outdated one is refused by every tool. The tools for sliced files used to accept it. Files from elsewhere are never "ready", at best "fits". |
| Incomplete toolpaths | Every toolpath is read from start to end: all layers there, something printed, an end. One that stops halfway is refused. |
| Pauses and custom G-code | Compared with the finished toolpath by height and text, in `slice`, `check_print` and when opening in Studio. One that Studio left out blocks the job. New: `set_layer_pauses`, which pauses once the print is exactly that tall. |
| Approving custom G-code | A dialog on the Mac asks you, on top of the yes in the chat. `--approve FILE` does the same in Terminal. |
| Reusing settings | `settings_from` keeps the plate, each colour, each nozzle and automatic nozzle choice unless you change that very thing. |
| Adding a project file | Parts keep their material. If the project doesn't have it, nothing is added until you say where they go (`filament_slots`). They used to end up in filament 1 or in one that didn't exist. |
| Settings per nozzle | Filament settings with other values for the auxiliary nozzle change only for the nozzle in use. Lists for a single object need the right length. |
| Spools | Two filaments of the same material share a spool that holds enough before a shorter one is considered. |
| Camera | A certificate of its own is shown and needs its own yes. It's saved only after a picture came through. |
| Setup | The old entry in Claude Code or Codex stays until the new one works. Setup reports a failure if an app refused the connector. `--pair --new-printer` replaces the printer. |
| Opening in Studio | Only a Studio window started with this very file counts as opened. Otherwise the message says that it isn't confirmed. |
| Sandbox | If macOS keeps the connector away from the screen, it says so instead of letting Studio crash. |

## x2d.4: changes since x2d.3

| Area | Change |
|---|---|
| Opening in Studio | If the open window has unsaved changes, is asking something or can't be used, the file opens in a second window. It used to be selected in Finder. Studio starts that window itself, without special permissions. A macOS permission prompt no longer makes the tool fail. |
| Custom G-code | Harmless commands (fans, waits up to two minutes, sounds, messages, the logo lamp) are kept. Anything else is shown word for word and imported only with approval of that exact text at that height. The approval is checked again before slicing, exporting and opening. |
| Slice-only files | New: `inspect_sliced_file`, `preview_sliced_file`, `open_sliced_file`. `new_project` can take the presets, materials, colours and changed settings from any 3MF with `settings_from`. |
| Pictures | `sliced_thumbnail` draws the toolpath if Studio saved no picture. |

## x2d.3: changes since x2d.2

| Area | Change |
|---|---|
| Settings | Every quality, support and filament setting can be changed, instead of only those named in Bambu's preset files. Pressure advance, flush into infill, wall order, thick bridges, precise outer wall and about 100 others were refused. They also survive a change of quality preset. The printer's definition and scripts stay protected. |
| Importing | Projects with layer pauses, colour changes or filament changes are accepted, and each pause is checked against the finished slice. Old slices and toolpaths are left out instead of refusing the file. Custom G-code at a layer is still refused, or left out on request. |
| Project files as models | `new_project` accepts a whole project as a model with any number of filaments. It used to fail unless the numbers matched. |
| Pre-print check | An unknown remaining amount, a spool the printer only knows as "Generic", and a small colour difference are notes. A matching spool that is known to be too short is still reported. |
| Opening in Studio | Recognises the title when Studio marks a project as unsaved ("* name"). Closes the file dialog it opened if an attempt fails. |
| Features | Camera, network discovery and opening files in Studio are on unless turned off in `config.json`. |
| Setup | One command finds and pairs the printer, checks everything and adds the connector to your apps. No editing of `config.json`. The camera works without pairing again once Liveview is on. |
| Connection | Uses TLS 1.2, as Home Assistant does for all Bambu printers. Some Bambu firmware hangs on the newer version. Pairing no longer fails if a certificate doesn't mention the serial number; it warns instead. |
| Printer presets | A printer preset you saved yourself stands for the Bambu one it is based on. It used to fail. |

## x2d.2: changes since x2d.1

| Area | Change |
|---|---|
| Revision matching | Slicing works on a snapshot, checks the source again and publishes a unique file with SHA-256 digests and plate numbers. Edits and undo invalidate the manifest. Export, thumbnail, Studio handoff, project listing and preflight all check the same record. |
| Slicing and preflight | Verify the plate, actual extrusion, Studio checksum when present, expected printable objects and their IDs when available, nozzle maps and material data. Surface warnings, reject fatal errors and distinguish blocked from unknown. Missing evidence cannot produce a ready result. |
| X2D presets | Check installed machine geometry, templates, hotends, vectors and compatible process and material profiles. Rebuild purge and slot data on material changes. Keep valid overrides, automatic choices and per-plate maps. Prevent changes to scripts and machine definitions through ordinary settings. |
| Spools | Identify external feeds individually. Check nozzle reach, grade, colour and estimated grams. Allocate separate spools for incompatible requirements and total quantities for shared spools. |
| Network | Require interactive pairing. Bind certificate fingerprints to the selected serial and verify them before authentication. Ignore partial and retained reports. Use only optional SSDP discovery and store a changed address after a successful read. Bound RTSP parsing, handle fragmented messages and distinguish failed connections from a confirmed closed camera port. |
| Project integrity | Serialize edits across MCP processes, check for external changes and stage writes in private directories. Validate undo steps and preserve unrelated files. Reject sliced archives, invalid XML and unsupported custom scripts. Enforce archive limits. |
| Geometry | Track plate membership by instance. Refuse ambiguous linked edits. Preserve mesh topology when painting, leave empty selections unchanged, require explicit global support changes and correct lateral lay-flat directions. |
| Desktop and setup | Give each Studio handoff a fresh, revision-specific name. Check focus, dialogs and UI controls. Leave prompts unanswered. Restrict exports and overwrites. Describe tool effects through MCP annotations. Check the actual colour option and report local versus paired capabilities separately. |

The automated suite exercises the real Studio CLI and MCP stdio protocol. Network and camera tests use simulated devices and disposable local connections. Studio GUI results are simulated. Hardware, real camera streaming and desktop permissions require local verification.

## Earlier changes from VV1Git/bambu-mcp

Based on commit d6ca91a (16 December 2026).

**Fixed**

- Presets now include Bambu's template files. Without them, an X2D project silently got the generic single-nozzle
  start G-code. The same applies to the P1S presets in current Studio versions, so this is worth sending upstream.
- Slicing refuses a printer preset that carries generic start G-code, and refuses projects made for other printers.
- Both nozzles are declared in new projects (Studio's slicer otherwise stops with "No valid nozzle found").
- Filament colours are passed on, so purge amounts are calculated. Without them, two-material plates crashed Studio's
  slicer.
- The prime tower is kept where both nozzles can reach.
- Parts that don't fit on the plate are reported instead of being silently left out. A single part nearly as big as
  the plate is centred.
- true/false settings are written as 1/0. Changed filament settings are recorded under the right filament.
- Positions on plates 2 and up are relative to their own plate.
- Slicing errors show the actual reason.

**Added**

- X2D status: both nozzles, what feeds each, chamber, fans, door, which nozzle an AMS feeds, and Bambu's own wording
  for error codes.
- X2D camera over the encrypted video stream.
- `set_filament_nozzles`, `change_presets`, `check_print`, and loaded spools as filament names.
- Settings that differ per nozzle change the main nozzle only, unless asked.
- Falls back to the presets inside the Studio app if its data folder can't be read.
- `setup.sh`, `--check`, and tests.

**Removed**

- `start_print`, the Bambu account login script, cloud printing and uploads to the printer.
