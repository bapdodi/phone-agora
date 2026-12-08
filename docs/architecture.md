# Architecture

```mermaid
flowchart LR
    CLI[CLI] --> Store[AgoraStore]
    MCP[MCP stdio] --> Store
    Browser --> HTTP[HTTP dashboard and JSON API]
    HTTP --> Store
    HTTP --> MCP
    HTTP --> ADB[ADB commands and health probes]
    Worker[Reservation worker] --> Store
    Store --> DB[(SQLite WAL on the host)]
    Worker --> Webhook[Optional ready webhook]
```

The CLI, MCP server, dashboard, and worker share one local SQLite file. Write transactions use `BEGIN IMMEDIATE` so claims, reservation admission, expiry, and delivery attempts serialize across processes. The dashboard refreshes every five seconds and polls health for registered devices about every twenty seconds. Manual ADB sync can add newly connected devices. The CLI and MCP clients use the same store API.

## ADB and HTTP access

CLI and MCP ADB execution verifies a lease after expiring stale entries and uses its registered serial. The check applies when the command starts. Keep commands within the lease window. Direct access to ADB or the SQLite database carries operator privileges.

Device hygiene lives in `devices.hygiene_json`. Opening an older database adds the column with an empty default. New-claim and release hooks run with a five-second ADB budget inside the lease transaction so a concurrent claim cannot overlap release cleanup. The lease operation still succeeds when ADB fails, and its response carries the outcome of the attempted hook. Renewals and automatic expirations skip hygiene. Explicit reset also holds the write transaction and requires an idle device.

`POST /mcp` reuses the stdio dispatcher and returns 204 for notification-only requests. Optional Bearer authentication covers the dashboard API and HTTP MCP with one shared operator credential. The inbox computes ready reservations with the same idle-device selection and ordering as the notification worker.

## Scheduling

- Scheduled slots use half-open intervals `[start, end)`. When scheduling by tags, the store chooses one matching device with room for the entire request. Conflicts include open reservations and current leases whose TTL overlaps the requested start.
- Daily series contain 1–90 occurrences. Repeats use IANA timezone rules with the same local start time and elapsed duration each day. A local start skipped by a DST change rejects the series. If a repeating local time falls in a DST fold, the generated occurrence uses the earlier offset.
- Scheduled claims open at the start time. The previous minute is reserved for turnover when there is no current scheduled slot. An in-progress scheduled slot takes precedence over the turnover guard for an adjacent slot. Lease acquisition and extensions respect pending start times and the claimed slot's end.
- For `next_turn` and `asap`, priority and creation order determine who can claim first on a matching device. An optional wait timeout expires an unattended queue entry. Release or TTL expiry frees the device. Agents check yield between tasks and use ADB only while holding a valid lease.
- The dashboard shows reserved windows and lease history separately. Overlapping legacy entries or lease projections use separate lanes. Occupancy adds clipped lease seconds within the selected day per owner, including active leases up to the current time.

## Reservation ready webhooks

`phone-agora serve` includes a maintenance worker. `phone-agora worker` runs the same maintenance standalone. When a pending reservation first becomes claimable on an idle matching device, the worker writes a directed board alert and records a durable delivery event. SQLite keeps the first event and retry state across restarts.

Set `PHONE_AGORA_READY_WEBHOOK` to an HTTP(S) receiver URL. Set `PHONE_AGORA_WEBHOOK_TOKEN` to add an optional bearer token. If you use Paseo, the receiver can map `requester` to a Paseo agent and wake that agent with the reservation details. The receiver should ask the agent to claim the reservation before using ADB.

Example JSON POST:

```json
{
  "event": "reservation.ready",
  "reservation_id": 42,
  "requester": "qa-agent",
  "device_id": "phone-main",
  "mode": "scheduled",
  "start_at": 1800000000,
  "end_at": 1800000900
}
```

Times are Unix seconds. Queue entries have a null `start_at` and may have a null `end_at`. The request sends an `Idempotency-Key` such as `phone-agora-reservation-42`. Return a 2xx status after accepting the event and deduplicate by that key per database. The sender retries failures with bounded exponential backoff while the reservation is pending; delivery can repeat if the receiver accepts a request and the sender loses the response. An event records a turn opportunity, so the agent should claim and handle an unavailable response if the queue or device state has changed.

The operator configures the delivery URL for the process. The legacy CLI option `--callback-cmd` stores metadata for callers and has no execution behavior.
