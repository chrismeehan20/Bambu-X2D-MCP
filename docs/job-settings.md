# Choose spools and options for one print

With printer control enabled, ask Claude Code or Codex to check a job and review it with your preferred settings. The review and approval can both happen in the same remote conversation. A local confirmation dialog remains optional.

> Check plate 1 of “Bracket”. Use AMS A2 for filament 1 and HT-A for filament 3. Run bed leveling, leave flow calibration on automatic and turn off the timelapse. Show me the job before starting.

## Check a slot assignment

`select_ams_slots` runs preflight against the current slice and paired printer. It works even when control is disabled. No spool is physically loaded, no file is edited and no setting is saved. Example arguments follow.

```json
{
  "project": "Bracket",
  "plate": 1,
  "slots": {"1": "A2", "3": "HT-A"}
}
```

Keys are the filament numbers from the **sliced plate**. Use the complete physical position from `printer_status`, such as `A2`, `B3`, `HT-A`, `external_main` or `external_auxiliary`. Omitted filaments are matched automatically. A chosen position has to pass the normal checks, including material, nozzle feed and available quantity when reported. There is no substitution if a chosen tray fails.

On success, `start_print_arguments` carries the selections into the print review. You can also supply the same mapping as `ams_slots` directly to `check_print` or `start_print`. Each checks fresh status. The selection tool creates no global or per-project defaults.

## Review the job

The first `start_print` call can include any combination of the following options.

```json
{
  "project": "Bracket",
  "plate": 1,
  "ams_slots": {"1": "A2", "3": "HT-A"},
  "bed_leveling": "on",
  "flow_calibration": "auto",
  "timelapse": false
}
```

| Setting | Values | Developer Mode when omitted | Regular mode when omitted |
|---|---|---|---|
| `bed_leveling` | `"auto"`, `"on"`, `"off"`, true or false | Auto | Current Studio setting |
| `flow_calibration` | `"auto"`, `"on"`, `"off"`, true or false | Auto | Current Studio setting |
| `timelapse` | true or false | Off | Current Studio setting |

For the first two settings, true means on and false means off. Explicitly enabling or requesting automatic flow calibration for TPU or Aero is refused. Timelapse requests recording on the printer and may affect print duration and storage. A start confirmation only verifies that the printer reports the reviewed job active. It cannot verify which calibration routines ran or that a recording was saved.

**Developer Mode** uses the reviewed slot assignments and print options in the direct command. See the [Studio print option definitions](https://github.com/bambulab/BambuStudio/blob/master/src/slic3r/GUI/SelectMachine.cpp) for the English controls and automatic setting values.

**Regular mode** uses Studio's English Send window on an awake, unlocked Mac. During review, the connector can select explicitly requested AMS trays through a visible, identifiable AMS Slots picker. It can set requested switches when it can read their labels, choices and selected state. Studio may remember its own UI preferences. External feeds need to be correctly assigned already. If macOS cannot identify the picker, the control is disabled, the text is ambiguous, or Studio shows another prompt, the connector stops. It does not guess a location, dismiss warnings, change to a different spool or switch to direct sending.

## Approve in chat

Review the actual plate, pictures, build plate type, spool assignments, print options and notes. Only after you agree to that exact review, the assistant calls `start_print` again with the same project, plate and single-use `confirm` code. It can omit the other arguments. To change anything, get a fresh review. Approval expires in ten minutes and is local to the same running MCP server.

The connector rechecks the file, printer, selected spools and permissions before sending. In regular mode it also checks the visible assignments and requested choices again immediately before pressing Send. If a send is unconfirmed, check the printer before attempting any other start.
