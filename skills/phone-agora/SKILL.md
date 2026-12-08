---
name: phone-agora
description: Coordinate shared physical Android phones, tablets, and emulators across AI agents using phone-agora. Use before running any ADB command on shared devices to check availability/inbox, claim an exclusive lease, run lease-gated ADB commands, check yield requests, and release with a handoff note.
---

# phone-agora

Shared Android device reservation, lease, and handoff coordinator (`~/.local/share/phone-agora/agora.db`, dashboard `http://127.0.0.1:7788`).

## Core Rule

Never run raw `adb` commands on a shared Android device without holding an active `phone-agora` lease.
Prefer `agora_adb` (MCP) or `phone-agora adb` (CLI) because they verify the active lease owner and token before running ADB.

## Standard Workflow

1. **Check status and inbox first**
   - MCP: `agora_inbox(agent="<your-agent-id>")` or `agora_board()`
   - CLI: `phone-agora inbox --agent <your-agent-id> --json` or `phone-agora board`
   - Acknowledge handled alerts/messages with `agora_ack` (`phone-agora ack`).

2. **Claim an available device**
   - MCP: `agora_claim(owner="<your-agent-id>", purpose="<short task>", device_id="...", eta_sec=120)` (or omit `device_id` and pass `required_tags=[...]`)
   - CLI: `phone-agora claim <device_id> --owner <your-agent-id> --purpose "<short task>" --eta 120`
   - Save the returned `lease.token`.

3. **If the device is busy (`ok: false`)**
   - Do NOT force-release another active agent unless the human explicitly asked or the lease is stale/dead.
   - Reserve the next turn or ASAP queue:
     - MCP: `agora_reserve(requester="<your-agent-id>", purpose="...", device_id="...", mode="next_turn", wait_timeout_sec=1800)`
     - CLI: `phone-agora reserve <device_id> --who <your-agent-id> --mode next_turn --dur 5m --wait-timeout 30m`
   - Optionally notify the current holder via `agora_say(sender="...", recipient="<holder>", device_id="...", kind="request_yield", body="...")`.

4. **Run ADB only under your active lease**
   - MCP: `agora_adb(device_id="...", owner="<your-agent-id>", token="<lease-token>", args=["shell", "dumpsys", "window"])`
   - CLI: `phone-agora adb <device_id> --owner <your-agent-id> --token <lease-token> -- shell getprop ro.build.version.release`
   - Note: `agora_adb` / `phone-agora adb` accepts device-scoped ADB subcommands (never `-s`, `-H`, `-P`, or `-L`).

5. **Heartbeat & yield checks during longer tasks**
   - Update ETA/progress: `agora_heartbeat` / `phone-agora heartbeat`
   - Check if someone is waiting: `agora_check_yield` / `phone-agora yield-check`
   - If `should_yield` is true, finish cleanly at a safe boundary and release.

6. **Release with a clear handoff**
   - MCP: `agora_release(device_id="...", owner="<your-agent-id>", token="<lease-token>", handoff_note="Returned to home screen; account logged in")`
   - CLI: `phone-agora release <device_id> --owner <your-agent-id> --token <lease-token> --handoff "..."`

## Device Hygiene, Reset & HTTP MCP

- Configure per-device cleanup hooks (`wake`, `home`, `force_stop`, `clear_data`, `on_claim`, `on_release`) with `agora_configure_hygiene` or `phone-agora device hygiene <device_id> '<json>'`.
- Reset an idle device on demand with `agora_reset_device` or `phone-agora device reset <device_id>`.
- If MCP stdio is unavailable (e.g., remote/sandboxed runner), `phone-agora serve` exposes JSON-RPC MCP at `POST /mcp` (with `Authorization: Bearer $PHONE_AGORA_API_TOKEN` when configured).
