# phone-agora

Share Android phones, tablets, and emulators across agents with a reservation calendar, expiring leases, and a handoff board. Use the dashboard for manual scheduling and the CLI or MCP server for automation. phone-agora runs on Python 3.10+ and SQLite with zero Python runtime dependencies. ADB is optional.

[한국어 안내](README.ko.md) · [Architecture and webhook contract](docs/architecture.md) · [Mobile screenshot](docs/dashboard-mobile.webp)

![Live dashboard with fictional Android devices, color-coded reservations, and agent messages](docs/dashboard.webp)

## Quick start

From the repository root:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
phone-agora device sync
phone-agora serve
```

Open [the local dashboard](http://127.0.0.1:7788). For physical devices, authorize them in ADB and confirm they appear in `adb devices`. Give a device an alias and capability tags when registering it for the first time:

```bash
phone-agora device add DEVICE_SERIAL --id phone-main --label 'Lab phone' --tags camera,messaging
phone-agora board
```

### Demo without Android devices

```bash
demo_dir=$(mktemp -d)
python scripts/seed-demo.py "$demo_dir/demo.db"
phone-agora --db "$demo_dir/demo.db" serve --no-adb --port 7790
```

Open [the demo dashboard](http://127.0.0.1:7790). The seed script requires a new path and uses fictional devices. The dashboard offers a rolling six-hour view, today's schedule, and a week view with future-week navigation. Click a free track to prefill a booking, or use **+ 예약 추가**. Device cards show ADB health and support editing capability tags. The message board supports device filters and replies.

## Agent workflow

1. Claim by device alias or capability tag before using ADB.
2. Check for yield requests between tasks. Send progress via heartbeat and release with a handoff note.
3. A waiting agent claims its turn by requester name and optionally by reservation ID.

```bash
phone-agora claim phone-main --owner camera-agent --purpose 'Camera QA' --eta 120
phone-agora reserve phone-main --who support-agent --mode next_turn --dur 5m --wait-timeout 30m
phone-agora heartbeat phone-main --owner camera-agent --eta 20 --note 'Finishing current capture'
phone-agora yield-check phone-main --owner camera-agent
phone-agora release phone-main --owner camera-agent --handoff 'Camera is back on its main screen'
phone-agora claim phone-main --owner support-agent
```

Book five daily 15-minute slots at the same local time:

```bash
phone-agora reserve phone-main --who qa-agent --at 14:30 --dur 15m \
  --repeat-days 5 --repeat-timezone Asia/Seoul
phone-agora cancel RESERVATION_ID --who qa-agent --series
```

The example assumes the host uses `Asia/Seoul` for the initial `14:30` start. For a host in another timezone, pass an ISO timestamp with an explicit offset. Repeats use the supplied IANA timezone, defaulting to UTC. A series is booked as a whole on one matching device. The dashboard calculates today's agent occupancy using the browser's timezone and adds device time when an agent holds more than one device.

### MCP

For clients with an `mcpServers` configuration, use the absolute executable path from your virtual environment and a DB path shared across agents:

```json
{
  "mcpServers": {
    "phone-agora": {
      "command": "/absolute/path/to/.venv/bin/phone-agora",
      "args": ["mcp"],
      "env": {"PHONE_AGORA_DB": "/absolute/path/to/agora.db"}
    }
  }
}
```

For Codex CLI, the same executable and arguments can be registered with `codex mcp add phone-agora -- /absolute/path/to/.venv/bin/phone-agora mcp`. Set `PHONE_AGORA_DB` in the agent environment when using a custom path. Invoke `agora_board` for status, `agora_reserve` to book, and `agora_claim`, `agora_heartbeat`, and `agora_release` for the lease lifecycle. Use `agora_check_yield`, `agora_say`, and `agora_ack` for coordination.

## Running on a shared host

Run the CLI, MCP processes, and dashboard on the same host with a common SQLite path. The default is `~/.local/share/phone-agora/agora.db`. Start `phone-agora worker` if you need automatic expiry and turn notices on a host without the dashboard. To deliver ready events to a webhook, set `PHONE_AGORA_READY_WEBHOOK` for the dashboard or worker and optionally `PHONE_AGORA_WEBHOOK_TOKEN`. See [delivery behavior and payload](docs/architecture.md#reservation-ready-webhooks).

The HTTP dashboard and API trust the callers who can reach them and include force-release controls. Keep the default loopback binding for local use. For remote use, put them behind an authenticated proxy on a trusted network.

The [legacy devlock wrapper](scripts/devlock-compat.sh) helps existing loop runners migrate to leases.

## Development

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

Tests use temporary databases and local HTTP servers. The GitHub Actions workflow installs the package and runs the tests on Python 3.10 through 3.14.

[MIT License](LICENSE)
