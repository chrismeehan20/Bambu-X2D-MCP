<img align="right" src="skills/bambu-x2d/assets/x2d.png" width="100" alt="X2D app icon">

# Bambu X2D MCP

Prepare and compare Bambu Studio projects, check the actual plate against a paired Bambu Lab X2D, and control prints through Claude Code or Codex on macOS. The connector works with regular mode and LAN Only with Developer Mode.

**Review prints in chat, including when you're away from the Mac.** Printer control is opt-in. After setup, the default print approval happens in the conversation. Regular mode needs an awake, unlocked Mac with Studio signed in. Developer Mode can send a reviewed job without an open window. Both need a running Mac on the printer’s network.

Independently maintained, derived from [VV1Git/bambu-mcp at d6ca91a](https://github.com/VV1Git/bambu-mcp/tree/d6ca91a). Unaffiliated with Bambu Lab. [MIT license](LICENSE) · [Third-party notices](THIRD_PARTY_NOTICES.md) · [Changes](CHANGES.md)

## Try it in chat

| Ask Claude Code or Codex | What happens |
|---|---|
| “Find my drawer bracket and look for similar models on Printables.” | [Search the local model folder](docs/models.md) and get MakerWorld and Printables links for a web-enabled client. |
| “Which side should face the bed? Compare support cleanup, time and grams.” | [Analyze the mesh and try six orientations](docs/preparation.md) using disposable copies. |
| “Compare normal and tree supports with a 0.16 mm layer height.” | Slice alternatives in Studio, compare material use and flag concerns without editing your working plate. |
| “Use the black spool in A2. Level the bed and turn off timelapse.” | [Check the exact spool and review the job options](docs/job-settings.md) before sending. |
| “Watch this print and alert me if it stalls.” | [Monitor the printer in the background](docs/monitoring.md). Read events later in chat or use an optional HTTPS webhook. |

[Install](#install) · [Optional AI skill](#optional-ai-skill) · [Printer control](#control-the-printer-from-the-chat) · [Remote operation](#using-ai-remotely) · [Testing](tests/README.md)

**Test coverage.** A two-colour print completed on an X2D in regular mode. Live Mac checks also covered camera recovery, Studio focus return and a BBL preset installation. Automated tests use simulated printer and desktop controls. Verify your own setup with someone present before relying on remote operation.

## Install

You need macOS 14 or later and [Bambu Studio](https://bambulab.com/en/download/studio) (tested with 2.9.2.65).

1. Clone the repository into a permanent location, or download and unpack a release. Your apps will start the connector from here.
2. In Terminal, use the following commands for a new clone. If you downloaded the ZIP, enter its extracted folder and run only the last command.

   ```sh
   git clone https://github.com/chrismeehan20/Bambu-X2D-MCP.git
   cd Bambu-X2D-MCP
   bash setup.sh
   ```

Setup installs the Python dependencies in this folder and offers to pair your X2D. Compare the serial number and address with the printer's own screen. You can then register the connector with Claude Desktop, Claude Code and Codex individually. Restart each client you registered and run `health_check` from its chat. The check during setup reports the terminal's access, which can differ from a client's.

If the printer isn't found, setup asks for its serial number and address. It uses the access code Bambu Studio already saved, or asks for it in Terminal, where it stays hidden. **Never paste the access code into a chat.**

The printer has to be on the same network as your Mac. Guest Wi-Fi is usually a separate network.

Setup also asks whether Claude and Codex may control the printer. No is the default, and you can change it later. See [Control the printer from the chat](#control-the-printer-from-the-chat).

macOS may ask for Local Network access. Studio control can also require Accessibility, Screen & System Audio Recording and Automation. Check the program named by the macOS prompt or by `health_check` in the affected client. If the connector cannot identify the program, verify it in the prompt before changing permissions.

For camera pictures, turn on **LAN Only Liveview** on the printer's screen, if you can before setup. That isn't LAN Only mode, which stays off. Pairing tests the camera if you allow it. The test picture is discarded. A normal health check skips the camera. If the camera shows a different certificate from the one you just confirmed, setup shows it and asks separately. If you turn Liveview on later, the camera works right away, unless it has a certificate of its own. In that case pair once more.

### Optional named launcher for Claude Desktop

Claude Desktop can run a local connector under its own macOS permission entry. To make the entry recognizable, choose **Bambu X2D Connector** during `bash setup.sh`. If Claude Desktop already has an entry, confirm the replacement separately. Building the launcher alone leaves that registration unchanged. Claude Code and Codex keep using the Python command.

The launcher starts the Python interpreter and server in this checkout. Setup signs the app locally and stores it under `~/Library/Application Support/Bambu X2D MCP/Launchers/`. It verifies the signed app before registration and reuses a matching launcher on later runs.

**Keep the installation at the same path.** Routine [in-place upgrades](#upgrade) can change the Python server, tools and skills while keeping the approved launcher. Moving the installation or changing the launcher's native code, icon or app metadata can require a new signed build. macOS may ask you to grant permissions again. Each client can have its own permission owner.

Building a new launcher needs Apple's command line tools. If the build fails, setup explains which step failed and keeps any existing Desktop registration. For a first installation you can choose Python instead. After switching launchers, quit Claude Desktop completely, reopen it and run `health_check` there.

#### Check the launcher's permissions

1. If you installed the connector in Documents, macOS may ask to let **Bambu X2D Connector** read that folder. Local Network covers communication with the printer. Studio may also need **Automation → System Events**.
2. Run `health_check` from the affected client. Its `studio_permissions` result identifies the program when possible and reports Accessibility and Screen Recording separately, even with the printer offline. A value of `null` means the check couldn't determine access. A Studio timeout alone does not mean a permission is missing.
3. For a missing permission, open **System Settings → Privacy & Security** and select **Accessibility** or **Screen & System Audio Recording**. If the launcher is missing from the list, use **+** to add the exact app shown by setup. For screen access use the upper list, above **System Audio Recording Only**. Quit and reopen Claude Desktop, then run `health_check` again.

If Accessibility shows an enabled switch but the launcher still reports missing access after a rebuild, the entry can refer to an older signature. Check the app path in Claude Desktop's registration. Remove just the stale connector entry with **−**, then add the current app from that path and turn it on.

For a local check without contacting the printer or Studio, run `.venv/bin/python run_server.py --check-permissions` from the checkout. This checks the terminal's permission owner. To request a missing entry for the launcher itself, type `open -n` followed by a space in Terminal, drag the verified **Bambu X2D Connector.app** from Finder into the command and append one of the following options.

- ` --args --request-screen-recording` asks for screen access.
- ` --args --request-accessibility` asks for Accessibility.

Only you can approve the macOS request. Ordinary permission checks never request either privilege.

## Optional AI skill

The [companion skill](skills/bambu-x2d/SKILL.md) teaches the client how to compare options, check AMS feeds and handle remote review. The MCP server also works on its own. To use the skill, copy the entire `skills/bambu-x2d` folder to the relevant location and reopen the client.

| Client | Personal skill directory |
|---|---|
| [Codex](https://developers.openai.com/codex/skills/) | `~/.agents/skills/bambu-x2d/` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/bambu-x2d/` |

## Upgrade

Starting with v0.3.3, you can upgrade an existing installation without rerunning pairing or changing client registrations.

1. Stop any background watch with `watch_print(action="stop")` and wait for it to stop. Quit the clients that use the connector and make a private backup of the installation.
2. Update the source files **in the existing installation folder**. For a Git clone on `main`, use `git pull --ff-only`. For a release ZIP, unpack it elsewhere and copy the release contents into the existing folder. Keep your `config.json`, `projects/`, `.venv/` and other local files. For example, run this from the existing folder using the actual path to the extracted release. The trailing slash copies the contents.

   ```sh
   rsync -rlt --exclude=/config.json --exclude=/projects/ --exclude=/.venv/ --exclude=/.cache/ \
     "/path/to/Bambu-X2D-MCP-0.3.7/" ./
   ```

3. Run `bash setup.sh --upgrade` in that same folder. It installs the locked Python dependencies. If Claude Desktop uses the named launcher, it verifies the signature before and after the update and checks that the launcher executable and registration stayed the same. It also works with the existing Python command or with Claude Code and Codex alone. This command skips launcher builds and permission requests. macOS still decides whether an existing grant applies.
4. Refresh the [optional skill](#optional-ai-skill) in each client that uses it. Restart your clients and run `health_check` in each one. Slice old projects again before printing.

If verification fails, first check that you updated the original folder and that Claude Desktop still points to the approved launcher. For a new installation, a missing virtual environment or an intentional change of launcher, run `bash setup.sh` for interactive setup. Review any proposed registration change before accepting it.

If you move the checkout and setup cannot safely replace a customized CLI registration, update only `command` and `args` in that client's existing `bambu-x2d` entry using the paths shown by setup. Keep its environment, tool restrictions and timeouts. Rerun setup to verify the new paths.

**Moving to chat-only approval from an older version**

New installations use chat approval. Upgrades preserve explicit local dialog settings in your existing configuration. To switch both print starts and custom G-code imports to chat, run this once in the upgraded connector folder. It works without a local dialog, including from a remote shell.

```sh
.venv/bin/python run_server.py --chat-only
```

The command changes only approval preferences and invalidates outstanding print reviews when the preference changes. It preserves your pairing, control permissions, projects and app registrations. If you use `BAMBU_MCP_HOME`, run the command with the same value your clients use.

### Add it to an app by hand

Run these from this folder, so the paths are right:

```sh
claude mcp add --transport stdio --scope user bambu-x2d -- "$PWD/.venv/bin/python" "$PWD/run_server.py"
codex mcp add bambu-x2d -- "$PWD/.venv/bin/python" "$PWD/run_server.py"
```

Codex stops waiting for a tool after 60 seconds. Setup offers to change that. By hand: add `tool_timeout_sec = 900` under `[mcp_servers.bambu-x2d]` in `~/.codex/config.toml`.

For Claude Desktop using Python, add this to `~/Library/Application Support/Claude/claude_desktop_config.json` with your own paths. For the named launcher, use the full verified executable path printed by setup as `command` and an empty list for `args`.

```json
{
  "mcpServers": {
    "bambu-x2d": {
      "command": "/FULL/PATH/TO/bambu-x2d/.venv/bin/python",
      "args": ["/FULL/PATH/TO/bambu-x2d/run_server.py"]
    }
  }
}
```

## Settings in config.json

| Setting | What it does |
|---|---|
| `allow_discovery` | On by default. Finds the printer on your network, also after its address changes. |
| `allow_camera` | On by default. Lets the assistant request a fresh snapshot and inspect the bed during print review. A dark view can trigger a retake with the chamber light on. Returned pictures go to your AI provider and may remain in the chat. |
| `allow_gui` | On by default. Opens a copy of a project in Bambu Studio for you to review. It can confirm a requested stop or answer a verified BBL preset prompt after a separate chat choice. Reusing an open window needs Accessibility permission. |
| `allow_watch` | Enabled by default. A watcher starts only on request. Set to false to disable background monitoring. |
| `watch_webhook` | Optional HTTPS endpoint for [event notifications](docs/monitoring.md). Keep this private. Events stay local by default. |
| `allow_control` | Off by default. Lets connected clients start and control prints. With GUI access they can also answer BBL preset updates after a separate chat choice. Turn it on with `--control on` in Terminal. |
| `confirm_print_on_mac` | Off by default. Approve the job in chat. Set this to `true` for an extra Mac dialog at print time. |
| `printer.studio_name` | Optional. Use `--studio-name` in Terminal to register the exact, unique name Studio shows for this paired printer. |
| `confirm_custom_gcode` | Off by default. Review the exact commands and approve them in chat. Set this to `true` to require separate Mac approval for these imports. |
| `use_bambu_studio_access_code` | On by default. Uses the access code Studio saved for this printer. |
| `model_dir`, `export_dir` | Where to look for models (default `~/Documents/3d printing`) and where exports may go (default `exports/`). |
| `undo_history_depth` | Undo steps kept per project (default 15). |

Run `.venv/bin/python run_server.py --check` to test the installation. Add `--camera` to capture and discard a picture or `--ftps` to test the pinned Developer Mode file server login. From chat use `health_check(include_ftps=true)`. This optional check lists and uploads no files. Use `--pair` to pair again or `--pair --new-printer` to set up another printer. The old one's details are replaced only once the new one is paired. `--approve FILE` shows the custom G-code in a file and lets you allow it in Terminal, if the dialog can't appear.

**How pairing protects you.** The printer's certificate is saved when you confirm it's yours. Later connections compare it before sending the access code, so another device at the same address never receives it. The camera's certificate is saved only after a picture came through. Finding a printer on the network can update its address, never its identity. Status uses MQTT on port 8883 and sends two requests, `pushall` and `get_version`. Direct commands use the same port, and sending a file uses port 990. The camera uses port 322.

## Prepare and check a job

A useful first request is “Create a project from my STL with the X2D 0.4 mm preset and Bambu PLA Basic. Show me the layout and slice plate 1. Tell me which checks you could verify.”

1. Use `new_project` with STL, OBJ, STEP or model 3MF files, or `import_project` for a Studio project. Work happens on copies. Pauses, colour changes and filament changes at a layer are kept. Harmless custom G-code, such as a fan speed, a short wait or a sound, is kept too. An old slice in the file is left out. Any other custom G-code is shown to you word for word first, with its height and what it does, because it goes to the printer as it is. Approve the complete list in chat within ten minutes, or choose to import without these commands. The review covers that file, destination and command list. A changed file needs another review. Use `change_presets` to convert a foreign project to an installed X2D preset. Review any reset overrides. Linked copies have to be separated in Studio before editing one of them.

   `settings_from` starts a project with another file's printer, quality, plate, materials, colours, nozzles and changed settings. Whatever you name yourself replaces only that one thing. `add_models` puts parts of a project file in the filament they were made for. If this project doesn't have it, you're asked where they go.
2. Select materials by compatible preset name or a live slot such as `A2`, `HT-A`, `external_main` or `external_auxiliary`. Give actual colours for purge calculations. Check `printer_status` for physical feeds. `set_filament_nozzles` accepts one nozzle per slot or `["auto"]`. Automatic assignments remain undecided until sliced. The auxiliary nozzle has a smaller reach.
3. Check `project_summary` and `render_preview` after edits. `set_settings` changes any quality, support or filament setting, including the ones Studio only shows under Advanced. The printer's own definition and scripts stay as Bambu ships them; use `change_presets` for the nozzle size. `set_layer_pauses` pauses the print once it is a certain height, for example to drop in magnets. Support painting acts on whole triangles. Switching the entire project to manual supports requires `set_support_mode=true` and a nonempty selection.
4. Call `slice` for the desired plate or 0 for all. Check the reported revision, plate, materials, toolpaths, warnings, time and estimated consumption. Every pause and custom command is looked up in the finished toolpath. If Studio left one out, the slice says so and the job can't be ready. After an edit or undo, slice again. Each client checks the active revision before exporting, displaying a sliced thumbnail, running preflight or opening Studio.
5. Run `check_print` for the actual plate. **Ready** means the available digital checks matched the paired printer at that moment. **Blocked** means the tool found a conflict. **Unknown** means something the printer should report is missing. What it can't know is a note instead: how much is left on a spool that isn't Bambu's, or that you typed in a slightly different colour. Messages on the printer count too: serious ones block, and harmless ones, such as a Wi-Fi reconnect, are notes. Read the notes. Only ready sets `ready=true`. A missing or obsolete slice requires a fresh slice. Stock estimates can be imprecise.
6. Use `open_in_bambu_studio` or `export_project`, or `start_print` if you turned control on. Opening a document grants no print approval. Verify the revision, plate, objects, nozzles and physical spools. Visually check that the correct plate is clear. Studio may ask you to slice an editable project again. A regular-mode print review uses a single-plate preview with the verified toolpath.

### One Studio preview per workspace

Each review opens in a dedicated Studio window. Clients sharing the workspace share that one preview across projects. The connector tracks its launch file, process start time, window number and current document, and waits up to 90 seconds for Studio to finish loading. It leaves personal projects and windows from older releases alone. Close those older windows yourself after saving any work you want to keep.

The connector hands Studio a private copy in `~/Library/Application Support/Bambu X2D MCP/Previews/`. This avoids passing a Documents path to Studio at launch. It verifies the copy against the workspace file and checks again before sending. Replacing the preview removes the unchanged staging copy. A copy you saved changes to stays. Your project, review files and history remain in the workspace.

A new preview replaces the last one. The connector asks Studio to quit a verified, unchanged sliced preview first. It never force-quits Studio. Editable copies, edited previews and windows that are frozen or showing a dialog stay open next to the new one. The result mentions this so you can close the outdated window. If Studio asks a question about the new file, such as **Customized Preset** for your own filament profiles, the connector names the dialog and waits for a new request after you answer it. If Studio exits during startup, wait 90 seconds before requesting a new preview. When Studio allows only one instance, close any personal window first or enable multiple instances in Studio.

## Control the printer from the chat

This is off until you turn it on in Terminal, in this folder:

```sh
.venv/bin/python run_server.py --control on     # and later:  --control off
```

Ask for “print it”, “pause”, “stop the print” or “turn the light off”. Control applies to all clients using this installation. Pairing a replacement printer or changing its certificate turns control off. Run `.venv/bin/python run_server.py --check` after changing modes. Health checks never send print commands.

### Using AI remotely

Use a Claude Code or Codex session connected to the Mac running this connector. The Mac stays on the printer’s network and must stay awake. The connector uses stdio and adds no internet-facing service. Pairing, granting control and any macOS permissions are one-time setup steps. Once configured, routine approvals happen in the same AI conversation.

- **Developer Mode** can start a reviewed slice without a Studio window or Mac dialog, even with `allow_gui` off.
- **Regular mode** still automates Studio. Leave the Mac unlocked with Studio signed in, the correct printer selected and `allow_gui` enabled. If Studio opens an unexpected prompt, the connector stops and reports it.
- Use the same running MCP session for review and approval. After a restart or client switch, request another review. Always check printer status before retrying an uncertain send.

### When Print plate is unavailable

In regular mode, keep the pointer free while Studio opens a print review. The connector looks for the English **Print plate** label inside the enabled green part of the toolbar button, in light or dark mode. The arrow beside a disabled button can still be green. The connector waits for two consistent readings, moves the pointer and verifies the button again before clicking once. Only a separate, approved request can press **Send**.

If Studio blocks a review, the assistant should show the problem and any toolbar or prompt image, check `printer_status` and compare the full job name. A manual start can already be running. After a missing dialog or an unconfirmed Print plate click, clients sharing the workspace pause further attempts on that slice for one minute. Check Studio for a delayed dialog. Wait for a new request and fresh approval before starting a print. If Send itself might have been pressed, check the outcome and never resend automatically.

These instructions travel with the MCP server to Claude Desktop, Claude Code and ChatGPT or Codex sessions using this local connector. The companion skills include the same recovery steps. Developer Mode continues to use the direct printer connection.

### Focus and Studio updates

Status, camera checks and command-line slicing run in the background. A regular-mode print review or Send can briefly bring Studio to the front. Studio on macOS ignored background mouse clicks during hardware testing. After automated controls the connector tries to return focus to your previous app if the verified Studio process still has focus. It leaves your new selection alone if it detects an intervening switch. A document you explicitly asked to open stays in Studio.

When a **Configuration update** blocks a review, ask your assistant to inspect it with `studio_preset_update`. Inspection leaves the window in the background. The assistant shows the BBL version and release notes, then asks **Install** or **Cancel** every time. You can also leave the prompt alone. Either action requires control, GUI access, and a separate one-use review in the same session within ten minutes. The connector checks the same dialog, document, version, text and buttons again before pressing OK or Cancel. It never presses a second button automatically.

Only the verified English BBL preset layout is supported, in light or dark mode. Application installers, firmware updates, other publishers, unfamiliar prompts and restarts remain manual. The connector reports `installed` only after it observes the reviewed version replace the previous one in Studio’s installed BBL manifest. If installation is unconfirmed, check the version in Studio before taking any further action. Run `health_check`, slice again after a preset change and review the print afresh. An update choice never starts a print.

### Camera and window checks

Clients sharing one installation take turns reading the camera. A snapshot has a bounded wait and one reconnect if the video stalls. The connector checks permission and pairing again before reconnecting. It never substitutes an earlier frame for a missing live view. If a view is unavailable, the message says whether the camera sent no video or sent video without a complete picture. Close live view in Bambu Studio and Bambu Handy, then try `health_check(include_camera=true)`. If that doesn't help, try again after the print, because the camera can come back by itself. Restart the printer only if it still sends nothing then. Status can look normal while the camera sends nothing. Use a separate physical check when needed.

The Studio window diagnostic prefers visible documents without blocking dialogs. On supported Macs, it asks System Events to verify the Studio process, then reads the window list and the enabled **Open Project** command directly through Accessibility. It batches menu reads and briefly rechecks an empty macOS application list. A missing permission, disabled command or unresponsive window normally produces a warning. Finding a menu through Accessibility alone cannot verify Automation permission.

During a live print, the paired X2D and a single background Studio window may agree on the exact job even when Studio is too busy to answer the menu check. If the same window matches before and after this check, `health_check` reports `studio_window` as `skipped` with `active_job_visible: true` and `menu_verified: false`. This partial check preserves the previous complete baseline. It cannot authorize a click or a print. A foreground window, another job, a changed window or a visible dialog rules out this fallback.

Diagnostics and preset inspection leave focus alone. If Studio stops responding in the background before a requested job action, the connector can bring the uniquely identified job window forward once and repeat the window checks. It never retries a click.

### How starting a print works

1. The first `start_print` call checks the slice and shows the estimated time, build plate, spools, notes and a camera frame if available. In regular mode it also shows Studio’s Send window. Pictures go into your chat. When the bed is dark, the review can turn on the chamber lamp and retake the picture. The lamp stays on. The connector checks visibility and asks your AI client to inspect the live image for obstructions. If the plate looks clear, you only need to approve the job. Use a separate physical check when the view is missing or inconclusive. A camera can miss small debris.
2. Check the selected plate, spool routing and requested print options. Answer yes in chat only for the exact job you reviewed. A second call consumes the code, which expires after ten minutes. The server checks the current slice, printer, mode, spools and notes again. A reel without a readable tag can only be compared using its reported properties.
3. The connector sends the reviewed job if the checks still pass. No Mac click is required by default. If you opt in to the local dialog, cancellation, timeout or an unavailable dialog stops the request.

Chat approval relies on your AI client to wait for your answer. The assistant receives the confirmation code, so the code alone cannot verify who approved the job. The camera may miss obstructions. Only proceed if you can verify the plate is clear.

| Operation | Regular mode | LAN Only with Developer Mode |
|---|---|---|
| Start, pause, resume, stop | Studio’s own buttons on your Mac | Direct printer commands |
| Light | Available | Available |
| Spools, leveling, flow calibration and timelapse | Verified Studio controls where exposed | Direct job settings |
| Speed, temperatures, fans, airflow and filament changes | Experimental, only with uniquely labelled Device controls and live feedback | Direct commands within the connector’s limits |
| Status, camera, monitoring and print planning | Available | Available |
| For starting | One clearly identified, pre-sliced plate in Studio | Confirmed USB drive and a file server presenting the paired printer certificate |

**Regular mode.** Sign in to Studio, select your X2D and keep the Mac awake and unlocked. Use English labels. Allow Accessibility and Screen & System Audio Recording for the verified program. If it is missing from the list, click + and add the path shown by `health_check`. Restart the client and check again. A permission change during print review requires a fresh review and chat approval.

If Studio shows a name instead of the full serial, give the printer a unique name, check the serial and register the exact name from Studio. For example, if you named it Workshop X2D, run this in the connector folder.

```sh
.venv/bin/python run_server.py --studio-name "Workshop X2D"
```

Use `--studio-name ""` to clear it. A model name alone is ambiguous. The Send window must clearly show the printer, job, weight and spool assignments. Multiple filaments need visible numbered assignments or distinct, verifiable colour swatches with legible AMS labels. External spools need a readable nozzle label. Studio’s custom buttons use macOS mouse events. The connector moves the pointer briefly and restores it if it stays put. Leave the window, mouse and keyboard alone during checks and sending. For pause, resume or stop, keep the current job visible on Device. With several Studio windows open, the connector can use a unique window matching the job. It still checks the printer and the job on Device. If a label, prompt or assignment cannot be verified, check Studio and use it manually. Screen recognition can misread text.

**Device adjustments in regular mode are conditional.** Keep the Device tab visible. A heater must have a uniquely named, writable target, a fan needs a named percentage control, and speed, airflow and filament actions must identify the requested choice. An anonymous “Set Temperature” field, generic “Load” button or unlabelled icon is insufficient. Some Studio builds expose only these generic controls. The connector reports a failed or unconfirmed adjustment in that case. Check `printer_status` before doing anything further. It never falls back to a guessed screen position or a second command.

**Developer Mode.** [LAN Only disables normal Bambu Cloud and Handy access](https://cdn1.bambulab.com/trust-center/file/Security-White-Paper%28en%29.pdf#page=16). Use it only on a network you trust. Direct starts upload a verified copy to the printer and check the remote size. The server rechecks live status and permissions after the upload. If a condition changed, a file can remain on the drive even though no start was sent. The connector leaves uploaded files on the USB drive. Fan requests use ten-percent steps. The connector caps the bed at 120 °C, chamber at 65 °C and nozzles at 300 °C, subject to lower loaded-material limits. Check actual temperatures and switch heaters off when finished.

**Uncertain results.** Missing mode information blocks automatic starts, heating and filament changes. If the mode is unknown, a requested stop can still be attempted. Only an explicit refusal to take a direct job control permits a handoff to Studio. The connector does not automatically repeat an unanswered command. A start is confirmed only when the printer reports that job active. If Studio receives a click attempt without a matching printer report, the connector returns `not_confirmed`. After a lost reply or uncertain click, check the printer and Studio before doing anything else. Clients sharing this workspace hold further starts for up to four minutes. Separate installations and other apps do not share that hold.

Stay near the printer to check the first layer. Chat controls depend on the Mac and network. Use the printer’s screen if a stop is urgent or unconfirmed. There is no tool for arbitrary G-code, moving the axes or updating firmware.

## Files that hold only a finished slice

Studio's "export sliced file" (often `.gcode.3mf`) leaves out the model, so it can't be edited. You can still:

- `inspect_sliced_file`: time, filament, settings, highest temperatures, and whether it fits your printer as it is now.
- `preview_sliced_file`: a picture, drawn from the toolpath if the file has none.
- `open_sliced_file`: open a copy in Studio to review and print.
- `new_project` with `settings_from`: rebuild an editable project from the original STL or STEP with the file's presets, materials, colours and changed settings. Settings of single objects, and which object uses which filament, aren't in such a file.

The connector can't vouch for a toolpath made elsewhere, so such a file is never "ready". At best it "fits", and you look at Studio's preview before printing. A toolpath that stops halfway is refused. A slice made here is recognised wherever you copy it, and refused once its project has changed. To keep a project editable, use File > Save Project in Studio.

## Storage, limits and troubleshooting

- The install folder holds `config.json`, `projects/`, `exports/` and `.cache/` unless `BAMBU_MCP_HOME` points to another private directory. Use the same root for pairing and clients. Run setup with the default root. Logs can include private paths and diagnostic details.
- Relative model paths use `BAMBU_MODEL_DIR`, `model_dir` or `~/Documents/3d printing`. Absolute model paths are allowed. Export destinations must be `.3mf` files within `export_dir` (default `exports/`), outside the workspace and cache. Replacing a file requires explicit `overwrite=true`.
- `undo_history_depth` defaults to 15 full snapshots per project. Old slices and Studio review copies remain on disk so an existing window cannot silently switch revisions. Close Studio and clients before clearing old `review/` or `sliced/` copies. Removing the current slice requires a new slice. Preserve `project.3mf` and any history you need.
- Editable archives are limited to 4,096 members and 512 MiB each for the archive and expanded contents. Configuration documents are limited to 16 MiB. Use files you trust and look over every converted project.
- Run `health_check` after Studio or firmware updates. The CLI check can make a disposable model export to verify an undocumented colour option. `--check` returns 0 for success, 2 for a partial check and 1 for a failed check. A Studio launch or restore-windows prompt can stall a headless process. Open Studio manually, resolve the prompt and retry. Studio also crashes when an assistant runs the connector inside its own sandboxed command line, which has no access to the screen. The connector checks for that first and says so. The default timeout is 180 seconds for preparation and 900 seconds for slicing.
- Tests cover Studio’s macOS CLI and the MCP SDK. A live X2D in regular mode (firmware 01.03.00.00, Studio 2.9.2.65) verified the lamp, camera, two AMS assignments, print options and a two-colour start through Studio on one 0.4 mm nozzle. Pause and Stop were located on Device without operating them. The Install path for a BBL preset update was exercised on macOS. Cancel, other controls, Developer Mode uploads and local approval were tested with simulations. Test actual hardware and Studio interactions with someone present. A rendered preview samples dense toolpaths. Toolpath validation checks Studio’s known format and cannot certify arbitrary external G-code.

See [testing instructions](tests/README.md).
