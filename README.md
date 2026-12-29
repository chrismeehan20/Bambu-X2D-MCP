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

**Test coverage.** The macOS Studio command line and MCP protocol have been exercised on disposable models. Tests simulate printer commands, uploads and desktop actions. Verify your Studio build, firmware and controls with someone present before relying on remote operation.

## Install

You need macOS 14 or later and [Bambu Studio](https://bambulab.com/en/download/studio) (tested with 2.9.2.65).

1. Clone the repository into a permanent location, or download and unpack a release. Your apps will start the connector from here.
2. In Terminal, use the following commands for a new clone. If you downloaded the ZIP, enter its extracted folder and run only the last command.

   ```sh
   git clone https://github.com/chrismeehan20/Bambu-X2D-MCP.git
   cd Bambu-X2D-MCP
   bash setup.sh
   ```

It installs what it needs inside this folder, finds your X2D on the network, checks everything, and offers to add the connector to the Claude app, Claude Code and Codex. It asks before each step. Your one job is to compare the serial number and address it shows with the printer's own screen. Then quit and reopen the app.

If the printer isn't found, setup asks for its serial number and address. It uses the access code Bambu Studio already saved, or asks for it in Terminal, where it stays hidden. **Never paste the access code into a chat.**

The printer has to be on the same network as your Mac. Guest Wi-Fi is usually a separate network.

Setup also asks whether Claude and Codex may control the printer. No is the default, and you can change it later. See [Control the printer from the chat](#control-the-printer-from-the-chat).

macOS may ask to allow Local Network access for the app that uses the connector and, the first time a file is opened in Studio, Accessibility or Automation access. Say yes, or turn it on later under System Settings > Privacy & Security.

For camera pictures, turn on **LAN Only Liveview** on the printer's screen, if you can before setup. That isn't LAN Only mode, which stays off. Pairing tests the camera if you allow it. The test picture is discarded. A normal health check skips the camera. If the camera shows a different certificate from the one you just confirmed, setup shows it and asks separately. If you turn Liveview on later, the camera works right away, unless it has a certificate of its own. In that case pair once more.

## Optional AI skill

The [companion skill](skills/bambu-x2d/SKILL.md) teaches the client how to compare options, check AMS feeds and handle remote review. The MCP server also works on its own. To use the skill, copy the entire `skills/bambu-x2d` folder to the relevant location and reopen the client.

| Client | Personal skill directory |
|---|---|
| [Codex](https://developers.openai.com/codex/skills/) | `~/.agents/skills/bambu-x2d/` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/bambu-x2d/` |

## Upgrade

Stop any background watch with `watch_print(action="stop")` and wait for it to stop. Quit the apps that use the connector. Keep a backup of the old folder. Copy `projects/` and `config.json` from the old folder into this one, then run `bash setup.sh` here. Your apps keep the old entry until the new one has been accepted. If the old config had the camera, network discovery or opening files in Studio turned off, it offers to turn them on. Slice old projects again before you print them.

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

For the Claude app, add this to `~/Library/Application Support/Claude/claude_desktop_config.json`, with your own path:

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
| `allow_camera` | On by default. Lets Claude take one camera picture when asked. The picture goes to your AI provider and stays in the chat. |
| `allow_gui` | On by default. Opens a copy of a project in Bambu Studio for you to review. It never answers Studio's questions, except to confirm a stop you asked for. Using the window that is already open needs Accessibility permission; without it, files open in a second window. |
| `allow_watch` | Enabled by default. A watcher starts only on request. Set to false to disable background monitoring. |
| `watch_webhook` | Optional HTTPS endpoint for [event notifications](docs/monitoring.md). Keep this private. Events stay local by default. |
| `allow_control` | Off by default. Lets Claude and Codex start and control prints. Turn it on with `--control on` in Terminal. |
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
6. Use `open_in_bambu_studio` or `export_project`, or `start_print` if you turned control on. If Studio is already open, the file loads in that window. If that window has unsaved changes, is asking something, or can't be used, the file gets a second Studio window and the first keeps your work. If the connector can't see that Studio has the file, it says so. Verify the revision in the filename, plate type, objects, nozzle assignments and physical spools in Studio. Visually check that the correct plate is empty. Resolve any prompts or warnings yourself. A file handoff carries no print approval. Studio may ask you to slice again.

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

### How starting a print works

1. The first `start_print` call checks the slice and shows the estimated time, build plate, spools, notes and a camera frame if available. In regular mode it also shows Studio’s Send window. Pictures go into your chat. Check the physical plate yourself.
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

**Regular mode.** Sign in to Studio, select your X2D and keep the Mac awake and unlocked. Use English labels. Allow Accessibility and Screen & System Audio Recording for the host app. If Studio shows a name instead of the full serial, give the printer a unique name, check the serial and register the exact name from Studio. For example, if you named it Workshop X2D, run this in the connector folder.

```sh
.venv/bin/python run_server.py --studio-name "Workshop X2D"
```

Use `--studio-name ""` to clear it. A model name alone is ambiguous. The Send window must clearly show the printer, job, weight and spool assignments. Multiple filaments need visible numbered assignments. External spools need a readable nozzle label. Leave the window, mouse and keyboard alone during the checks. For pause, resume or stop, keep one Studio window with the current job visible on Device. If a label, prompt or assignment cannot be verified, check Studio and use it manually. Screen recognition can misread text.

**Device adjustments in regular mode are conditional.** Keep the Device tab visible. A heater must have a uniquely named, writable target, a fan needs a named percentage control, and speed, airflow and filament actions must identify the requested choice. An anonymous “Set Temperature” field, generic “Load” button or unlabelled icon is insufficient. Some Studio builds expose only these generic controls. The connector reports a failed or unconfirmed adjustment in that case. Check `printer_status` before doing anything further. It never falls back to a guessed screen position or a second command.

**Developer Mode.** [LAN Only disables normal Bambu Cloud and Handy access](https://cdn1.bambulab.com/trust-center/file/Security-White-Paper%28en%29.pdf#page=16). Use it only on a network you trust. Direct starts upload a verified copy to the printer and check the remote size. The server rechecks live status and permissions after the upload. If a condition changed, a file can remain on the drive even though no start was sent. The connector leaves uploaded files on the USB drive. Fan requests use ten-percent steps. The connector caps the bed at 120 °C, chamber at 65 °C and nozzles at 300 °C, subject to lower loaded-material limits. Check actual temperatures and switch heaters off when finished.

**Uncertain results.** Missing mode information blocks automatic starts, heating and filament changes. If the mode is unknown, a requested stop can still be attempted. Only an explicit refusal to take a direct job control permits a handoff to Studio. The connector does not automatically repeat an unanswered command. A start is confirmed only when the printer reports that job active. After a lost reply or uncertain click, check the printer and Studio before doing anything else. Clients sharing this workspace hold further starts for up to four minutes. Separate installations and other apps do not share that hold.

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
- This release was tested with Studio’s macOS CLI and the MCP SDK. Printer actions, uploads, Studio window controls and local approval were simulated. Test actual hardware and Studio interactions with someone present. A rendered preview samples dense toolpaths. Toolpath validation checks Studio’s known format and cannot certify arbitrary external G-code.

See [testing instructions](tests/README.md).
