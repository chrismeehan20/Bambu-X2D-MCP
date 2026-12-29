# Keep an eye on the X2D from chat

Ask Claude Code or Codex to “Start watching my X2D every minute and flag a possible stall after 30 minutes.” Later, ask “What happened while I was away?” or “Stop monitoring, leave the print running.”

The watcher reads the paired printer in regular mode and Developer Mode. It can run with printer control and the Studio GUI turned off. It never starts, retries, pauses or stops a job. **Stopping a watch only ends monitoring.** Use `control_print` to change a job on the printer.

## What happens when you close the chat?

A dedicated process on the Mac continues polling across jobs until you stop it. Clients using the same connector home share one watch. Keep the Mac awake, connected to the printer’s network and logged in. If the Mac reboots, the user logs out or the host terminates background processes, check the watch and start it again. There is no login item or internet-facing server.

**By default, events stay on your Mac.** A new chat can retrieve them. The connector cannot push messages into a closed conversation. Configure an optional HTTPS webhook below for alerts outside the conversation.

## Tool calls

| Example | Effect |
|---|---|
| `watch_print(action="start")` | Start one watcher and begin a fresh event history. An existing watcher keeps its history and settings. |
| `watch_print(action="start", interval_seconds=45, stall_minutes=20)` | Use a custom interval of 20–900 seconds and a possible stall threshold of 5–360 minutes. The defaults are 60 seconds and 30 minutes. |
| `watch_print()` | Read the watch status, last poll time, last observed printer state and last ten events. This is a cached result. Ask for `printer_status` to get a fresh reading. |
| `watch_print(action="events", limit=25)` | Read up to 100 recent events in chronological order. Times are UTC. |
| `watch_print(action="stop")` | Request shutdown. A pending read or notification can finish. Wait for `running=false` before starting with new settings. |

Check for `watching` and a recent `last_poll` after `starting`. Check `poll_age_seconds` for freshness. A stopped watcher or an update overdue by more than 90 seconds is marked `stale`. A running process can report an offline printer. An `interrupted` result means monitoring ended unexpectedly. Check pairing, configuration and the connection before starting again.

## Which events count?

- An active job, a pause or resume, a different job taking over, a reported finish or a failure. The X2D may also report failure after a user stop. If the printer becomes idle without reporting a result, its outcome stays unknown.
- A print error or an HMS message outside the common and informational levels. Use `printer_status` to read the details.
- Loss of verified status and reconnection. The watcher keeps trying status reads during a network outage.
- A possible stall when neither the layer nor percentage changes during printing, followed by an update when progress changes again. This is a heuristic. Long layers can trigger it. Pauses, disconnections and missing progress data reset the timer.

Polling can miss short transitions. A printer already showing an old finish or failure when you start watching does not generate a fresh completion alert. Never use a missing event or lost connection as a reason to send a job again.

## Optional remote alerts

Set `watch_webhook` in the private `config.json` on the Mac to an HTTPS endpoint you trust. Configure it locally, outside chat. Omit the setting or leave it empty for local history only. Stop and restart monitoring after edits. Set `allow_watch` to `false` to disable background monitoring. Pairing, access, notification and control permission changes can interrupt an existing watch.

The endpoint must accept JSON POST requests. It gets one batch per poll with new events. A pause might produce this body.

```json
{
  "text": "X2D • Print paused. Check printer_status for details.",
  "events": [
    {
      "time": "2026-12-29T18:00:00+00:00",
      "kind": "paused",
      "message": "Print paused. Check printer_status for details.",
      "state": "PAUSE",
      "progress_percent": 42,
      "layer": "84/200"
    }
  ]
}
```

The payload excludes job names, printer serials, IP addresses, access codes, camera images and raw error text. HTTPS certificates are verified. The worker does not follow redirects or replay failed requests. An event’s `delivery` field is `accepted` for an HTTP 2xx response and `failed` for other responses or transport errors. Acceptance only confirms the receiving server’s response.

The private history is bounded to 100 events in `.cache/watch/watch.json`. Stop the watcher before deleting the cache, moving the connector or upgrading. Separate connector homes do not coordinate. Use the same `BAMBU_MCP_HOME` for all clients.
