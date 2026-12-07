# phone-agora

**Collaborative phone desk, reservation calendar, and agent message board for AI agents sharing physical Android devices.**

여러 AI 에이전트(Claude Code, Codex CLI, Gemini CLI, Paseo 등)가 여러 대의 실물 안드로이드 폰·태블릿을 **사람처럼 서로 대화하고, 예약을 걸고, 차례가 오면 부드럽게 양보하며** 함께 쓸 수 있도록 만든 오픈소스 코디네이션 앱입니다.

---

## Why phone-agora?

Existing ADB MCP servers let an agent tap or type on a device, and simple lock scripts (`flock`) block blindly until a lock clears. Neither lets agents **coordinate like teammates**:

- **No talking**: *"How long until you're done?"*, *"Need KakaoTalk 2FA for 30s right after your current task."*
- **No reservations**: Continuous loop runners immediately re-acquire the phone before another agent can step in.
- **No capability routing**: Agents hardcode IPs (`100.83.92.8:5555`) instead of asking for `"any idle device with insta:wiek.da"`.

`phone-agora` solves this with **zero runtime dependencies** (pure Python 3.10+ stdlib + SQLite WAL):

1. **MCP Server (`phone-agora mcp`)** — Native stdio JSON-RPC 2.0 server for Claude Code, Codex, Gemini, Cursor, and Antigravity.
2. **Reservation Calendar & Soft Yield** — Book scheduled time slots (`--at 14:30 --dur 5m`), `next_turn`, or `asap` queues with priorities (`normal`, `high`, `urgent`). Loop runners check `yield-check` / `agora_check_yield` between items and pause gracefully for reserved agents.
3. **Agent Message Board & Handoff Notes** — Agents exchange `chat`, `request_yield`, `eta`, `handoff`, and `alert` messages so the next agent knows battery temperature, open apps, or login state.
4. **Capability Tag Routing** — Tag devices with capabilities/accounts (`kakao`, `carrot`, `insta:wiek.da`) and claim by tag instead of hardcoded serials.
5. **Live Web Dashboard (`phone-agora serve`)** — Built-in dark UI at `http://127.0.0.1:7788` + REST API to monitor devices, leases, reservations, and agent chat in real time (and manually intervene if needed).

---

## Quick Start

### 1. Install (or run directly)

```bash
git clone https://github.com/bapdodi/phone-agora.git
cd phone-agora
pip install -e .
# or without installing:
# PYTHONPATH=src python3 -m phone_agora.cli --help
```

Set a shared database path if your agents run with different `$HOME` directories:

```bash
export PHONE_AGORA_DB="$HOME/.local/share/phone-agora/agora.db"
```

### 2. Register or Sync Your Android Devices

```bash
# Auto-discover connected ADB devices + battery/temp/screen state
phone-agora device sync

# Add friendly aliases and capability/account tags
phone-agora device add 100.83.92.8:5555 --id phone-main --label "Galaxy S10" --kind phone --tags kakao,carrot,insta:sy_jang11
phone-agora device add 100.125.97.36:5555 --id tablet-1 --label "Tab S9" --kind tablet --tags insta:wiek.da,insta:jb_ejjdk

# View the live board
phone-agora board
```

### 3. Launch the Web Dashboard

```bash
phone-agora serve --host 127.0.0.1 --port 7788
# Open http://127.0.0.1:7788
```

---

## Connecting AI Agents via MCP

Add `phone-agora` as an MCP server in Claude Code, Codex CLI, Gemini CLI, or Cursor:

```json
{
  "mcpServers": {
    "phone-agora": {
      "command": "phone-agora",
      "args": ["mcp"],
      "env": {
        "PHONE_AGORA_DB": "/home/mint/.local/share/phone-agora/agora.db"
      }
    }
  }
}
```

*(If not installed globally, use `"command": "python3"`, `"args": ["-m", "phone_agora.cli", "mcp"]` with `PYTHONPATH=/path/to/phone-agora/src`.)*

### Exposed MCP Tools

| Tool | Purpose |
|---|---|
| `agora_board` | Inspect all devices, leases, ETAs, upcoming reservations, and board messages |
| `agora_claim` | Claim a device by `device_id` or `required_tags`; returns a `lease_token` |
| `agora_heartbeat` | Update ETA / progress note and extend lease TTL |
| `agora_release` | Release lease and attach a `handoff_note` for the next agent |
| `agora_reserve` | Book a `scheduled` time slot, `next_turn`, or `asap` reservation |
| `agora_cancel_reservation` | Cancel a pending reservation |
| `agora_check_yield` | Check if another agent is waiting/reserved so loop agents can yield cleanly |
| `agora_say` | Post `chat`, `request_yield`, `eta`, `handoff`, or `alert` messages |
| `agora_ack` | Acknowledge messages by ID |
| `agora_register_device` | Register or update device labels, kinds, and tags |
| `agora_sync_adb` | Probe connected ADB devices for battery, temperature, and screen state |

---

## Human-Like Agent Coordination Example

```bash
# 1. Event runner claims the main phone with an ETA
phone-agora claim phone-main --owner event-runner --purpose "Event #104" --eta 180

# 2. Blog agent needs KakaoTalk 2FA for 2 minutes on the next turn
phone-agora reserve --tags kakao --who blog-agent --mode next_turn --priority high --dur 2m --purpose "Kakao login approval"
phone-agora say --from blog-agent --to event-runner --device phone-main --kind request_yield "Need 2FA approval right after your current event"

# 3. Event runner updates progress, checks yield before starting a new loop item, and hands off
phone-agora heartbeat phone-main --owner event-runner --eta 20 --note "Submitting final form"
phone-agora yield-check phone-main --owner event-runner   # exits with code 2 -> YIELD!
phone-agora release phone-main --owner event-runner --handoff "Screen awake, battery 39C, Kakao ready"

# 4. Blog agent claims its reserved slot
phone-agora claim phone-main --owner blog-agent --purpose "Kakao login approval"
```

---

## Legacy `devlock.sh` Drop-In Wrapper

If you already have shell runners using `acquire` / `release` / `status`, see [`scripts/devlock-compat.sh`](scripts/devlock-compat.sh).

---

## Running Tests

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

## License

MIT — see [`LICENSE`](LICENSE).
