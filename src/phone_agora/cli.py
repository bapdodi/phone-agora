"""Command-line interface for phone-agora."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from threading import Event
from typing import Any

from .adb import DEFAULT_COMMAND_TIMEOUT, execute_adb, list_adb_devices, probe_device_health
from .mcp_server import run_mcp_stdio
from .notifications import ReservationWorker
from .store import AgoraStore
from .web import serve_http


def _parse_start_time(at_str: str | None, in_str: str | None) -> float | None:
    if in_str:
        s = in_str.strip().lower()
        mult = 60
        if s.endswith("s"):
            mult, s = 1, s[:-1]
        elif s.endswith("m"):
            mult, s = 60, s[:-1]
        elif s.endswith("h"):
            mult, s = 3600, s[:-1]
        return time.time() + float(s) * mult
    if at_str:
        s = at_str.strip()
        try:
            return datetime.fromisoformat(s).timestamp()
        except ValueError:
            pass
        for fmt in ("%H:%M", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(s, fmt)
                if fmt == "%H:%M":
                    now_dt = datetime.now()
                    dt = now_dt.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
                    if dt.timestamp() < time.time() - 60:
                        dt = dt.fromtimestamp(dt.timestamp() + 86400)
                return dt.timestamp()
            except ValueError:
                continue
        raise ValueError(f"Unsupported time format: {at_str} (use HH:MM, YYYY-MM-DD HH:MM, or ISO8601)")
    return None


def _parse_duration(dur_str: str) -> int:
    s = dur_str.strip().lower()
    if s.endswith("s"):
        return int(float(s[:-1]))
    if s.endswith("m"):
        return int(float(s[:-1]) * 60)
    if s.endswith("h"):
        return int(float(s[:-1]) * 3600)
    return int(float(s))


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%m-%d %H:%M:%S")


def _print_board(board: dict[str, Any]) -> None:
    print(f"=== phone-agora ({_fmt_ts(board['timestamp'])}) ===")
    if not board["devices"]:
        print("No devices registered. Run `phone-agora device sync` or `phone-agora device add`.")
    for d in board["devices"]:
        tags = ",".join(d["tags"]) if d["tags"] else "-"
        health = d.get("health") or {}
        h_parts = []
        if "adb_online" in health:
            h_parts.append("online" if health["adb_online"] else "offline")
        if "battery_pct" in health:
            h_parts.append(f"{health['battery_pct']}%")
        if "temp_c" in health:
            h_parts.append(f"{health['temp_c']}C")
        if "screen_state" in health:
            h_parts.append(health["screen_state"])
        h_str = f" [{' | '.join(h_parts)}]" if h_parts else ""
        lease = d.get("active_lease")
        if lease:
            eta = f" ETA={lease['eta_seconds']}s" if lease.get("eta_seconds") is not None else ""
            note = f" ({lease['progress_note']})" if lease.get("progress_note") else ""
            status_line = f"BUSY by {lease['owner']} | {lease['purpose']}{eta}{note} | ttl={lease['remaining_ttl_sec']}s"
        else:
            status_line = "IDLE"
        print(f"- {d['id']} ({d['serial']}, {d['label']}, tags=[{tags}]){h_str}: {status_line}")
        settings = health.get("settings") or {}
        if settings:
            s_parts = []
            if "android_version" in settings:
                s_parts.append(f"Android {settings['android_version']}")
            if "screen_off_timeout_ms" in settings:
                ms = settings["screen_off_timeout_ms"]
                s_parts.append(f"timeout={ms // 60000}m" if ms >= 60000 and ms % 60000 == 0 else f"timeout={ms // 1000}s")
            if "stay_on_while_plugged_in" in settings:
                s_parts.append(f"stay_on={settings['stay_on_while_plugged_in']}")
            if "protect_battery" in settings:
                s_parts.append(f"protect={'ON' if settings['protect_battery'] else 'OFF'}")
            if "adaptive_fast_charging" in settings:
                s_parts.append(f"fast_chg={'ON' if settings['adaptive_fast_charging'] else 'OFF'}")
            if "aod_mode" in settings:
                s_parts.append(f"AOD={'ON' if settings['aod_mode'] else 'OFF'}")
            if "adb_wifi_enabled" in settings:
                s_parts.append(f"adb_wifi={'ON' if settings['adb_wifi_enabled'] else 'OFF'}")
            if "doze_deep" in settings:
                s_parts.append(f"doze={settings['doze_deep']}")
            if s_parts:
                print(f"    -> settings: {' | '.join(s_parts)}")
        for r in d.get("upcoming_reservations") or []:
            when = _fmt_ts(r["start_at"]) if r["mode"] == "scheduled" else r["mode"]
            print(f"    -> res#{r['id']} [{r['priority']}/{when}] {r['requester']}: {r['purpose']}")
        if d.get("last_handoff"):
            ho = d["last_handoff"]
            print(f"    -> last handoff ({ho['owner']}): {ho['note']}")

    print("\n--- Recent Messages ---")
    if not board["messages"]:
        print("(none)")
    for m in board["messages"][:10]:
        print(f"[{m['id']}] {_fmt_ts(m['created_at'])} {m['device_id']} | {m['sender']} -> {m['recipient']} ({m['kind']}): {m['body']}")


def sync_adb_into_store(store: AgoraStore, probe: bool = True) -> list[dict[str, Any]]:
    discovered = list_adb_devices()
    synced = []
    for item in discovered:
        serial = item["serial"]
        if item["adb_state"] != "device":
            continue
        health = probe_device_health(serial) if probe else {"adb_online": True}
        existing = [d for d in store.list_devices() if d["serial"] == serial]
        label = existing[0]["label"] if existing else (item["model"] or serial)
        dev_id = existing[0]["id"] if existing else serial
        kind = existing[0]["kind"] if existing else ("emulator" if serial.startswith("emulator-") else "phone")
        synced.append(
            store.register_device(
                serial=serial,
                device_id=dev_id,
                label=label,
                kind=kind,
                health=health,
            )
        )
    return synced


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="phone-agora", description="Collaborative device desk & agent coordination hub")
    p.add_argument("--db", help="Path to SQLite database (defaults to $PHONE_AGORA_DB or ~/.local/share/phone-agora/agora.db)")
    p.add_argument("--json", action="store_true", help="Emit JSON output")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_board = sub.add_parser("board", aliases=["status"], help="Show device board, leases, reservations, and messages")
    sp_board.add_argument("--sync", action="store_true", help="Probe connected ADB devices before displaying")

    sp_claim = sub.add_parser("claim", help="Claim an available device immediately")
    sp_claim.add_argument("device", nargs="?", help="Device ID or serial (omit when using --tags)")
    sp_claim.add_argument("--owner", required=True, help="Agent or runner name")
    sp_claim.add_argument("--purpose", default="", help="What you are doing on the device")
    sp_claim.add_argument("--tags", default="", help="Comma-separated required tags (e.g. kakao,phone)")
    sp_claim.add_argument("--ttl", type=int, default=1500, help="Lease TTL in seconds (default 1500)")
    sp_claim.add_argument("--eta", type=int, help="Estimated seconds until completion")
    sp_claim.add_argument("--pid", type=int, default=0, help="Optional PID for liveness tracking")
    sp_claim.add_argument("--wait", type=int, default=0, help="Seconds to wait polling if currently busy")
    sp_claim.add_argument("--reservation-id", type=int, help="Fulfill an existing reservation ID")

    sp_hb = sub.add_parser("heartbeat", help="Update ETA/progress and optionally extend lease TTL")
    sp_hb.add_argument("device")
    sp_hb.add_argument("--owner", required=True)
    sp_hb.add_argument("--eta", type=int)
    sp_hb.add_argument("--note")
    sp_hb.add_argument("--extend-ttl", type=int)
    sp_hb.add_argument("--token")

    sp_rel = sub.add_parser("release", help="Release an active lease with optional handoff note")
    sp_rel.add_argument("device")
    sp_rel.add_argument("--owner", required=True)
    sp_rel.add_argument("--handoff", default="", help="Note for the next agent")
    sp_rel.add_argument("--token")
    sp_rel.add_argument("--force", action="store_true", help="Force release any active owner on that device")

    sp_res = sub.add_parser("reserve", help="Reserve a device for a scheduled time, next turn, or ASAP")
    sp_res.add_argument("device", nargs="?", help="Device ID/serial (optional if --tags is given)")
    sp_res.add_argument("--who", required=True, help="Requester agent name")
    sp_res.add_argument("--purpose", default="")
    sp_res.add_argument("--tags", default="")
    sp_res.add_argument("--mode", choices=["next_turn", "scheduled", "asap"], default="next_turn")
    sp_res.add_argument("--priority", choices=["normal", "high", "urgent"], default="normal")
    sp_res.add_argument("--at", help="Scheduled start time (HH:MM, YYYY-MM-DD HH:MM, or ISO)")
    sp_res.add_argument("--in", dest="in_offset", help="Relative start offset (e.g. 10m, 1h)")
    sp_res.add_argument("--dur", default="5m", help="Reservation duration (e.g. 3m, 300s, 1h)")
    sp_res.add_argument("--callback-cmd", default="", help="Optional metadata command/target")
    sp_res.add_argument("--repeat-days", type=int, default=1, help="Daily occurrences, including the first (1–90)")
    sp_res.add_argument("--repeat-timezone", default="UTC", help="IANA timezone for daily repeats")
    sp_res.add_argument("--wait-timeout", type=_parse_duration, help="Queue expiry, e.g. 30m")

    sp_cancel = sub.add_parser("cancel", help="Cancel a pending reservation")
    sp_cancel.add_argument("reservation_id", type=int)
    sp_cancel.add_argument("--who")
    sp_cancel.add_argument("--series", action="store_true", help="Cancel all pending occurrences in the series")

    sp_yield = sub.add_parser("yield-check", help="Check if another agent is waiting/reserved for this device")
    sp_yield.add_argument("device")
    sp_yield.add_argument("--owner", required=True)
    sp_yield.add_argument("--lookahead", type=int, default=300)

    sp_say = sub.add_parser("say", help="Post a message to the agent board")
    sp_say.add_argument("--from", dest="sender", required=True)
    sp_say.add_argument("--to", dest="recipient", default="all")
    sp_say.add_argument("--device", default="global")
    sp_say.add_argument("--kind", choices=["chat", "request_yield", "eta", "handoff", "alert"], default="chat")
    sp_say.add_argument("body")

    sp_inbox = sub.add_parser("inbox", help="Show an agent's inbox or list recent board messages")
    sp_inbox.add_argument("--agent")
    sp_inbox.add_argument("--device")
    sp_inbox.add_argument("--for", dest="recipient")
    sp_inbox.add_argument("--limit", type=int)
    sp_inbox.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    sp_adb = sub.add_parser(
        "adb", help="Run ADB on a leased device", allow_abbrev=False,
        usage="%(prog)s DEVICE --owner OWNER [--token TOKEN] [--timeout SEC] -- ADB_ARGS...",
    )
    sp_adb.add_argument("device")
    sp_adb.add_argument("--owner", required=True)
    sp_adb.add_argument("--token")
    sp_adb.add_argument("--timeout", type=float, default=DEFAULT_COMMAND_TIMEOUT)

    sp_ack = sub.add_parser("ack", help="Acknowledge messages by ID")
    sp_ack.add_argument("--agent", required=True)
    sp_ack.add_argument("ids", nargs="+", type=int)

    sp_dev = sub.add_parser("device", help="Manage registered devices")
    dev_sub = sp_dev.add_subparsers(dest="dev_cmd", required=True)
    sp_dev_add = dev_sub.add_parser("add", help="Register or update a device")
    sp_dev_add.add_argument("serial", help="ADB serial (e.g. 100.83.92.8:5555)")
    sp_dev_add.add_argument("--id", dest="device_id", help="Short alias ID (e.g. phone, tablet1)")
    sp_dev_add.add_argument("--label", help="Human-readable device label")
    sp_dev_add.add_argument("--kind", default="phone", choices=["phone", "tablet", "emulator"])
    sp_dev_add.add_argument("--tags", default="", help="Comma-separated capability/account tags")
    sp_dev_add.add_argument("--notes", default="")

    sp_dev_hygiene = dev_sub.add_parser("hygiene", help="Replace the device's hygiene configuration")
    sp_dev_hygiene.add_argument("device")
    sp_dev_hygiene.add_argument("hygiene", help="JSON object, or '{}' to clear the configuration")
    sp_dev_reset = dev_sub.add_parser("reset", help="Run configured hygiene on an idle device")
    sp_dev_reset.add_argument("device")

    sp_dev_sync = dev_sub.add_parser("sync", help="Auto-discover connected ADB devices and probe health")
    sp_dev_sync.add_argument("--no-probe", action="store_true")

    dev_sub.add_parser("ls", help="List registered devices")

    sp_serve = sub.add_parser("serve", help="Run Web Dashboard & REST API server")
    sp_serve.add_argument("--host", default="127.0.0.1")
    sp_serve.add_argument("--port", type=int, default=7788)
    sp_serve.add_argument("--no-adb", action="store_true", help="Disable all server-side ADB operations")
    sp_serve.add_argument("--api-token", default=os.environ.get("PHONE_AGORA_API_TOKEN"),
                          help="Protect /api and /mcp with a Bearer token (defaults to $PHONE_AGORA_API_TOKEN)")
    sub.add_parser("worker", help="Run reservation expiry and ready notifications without the dashboard")

    sp_mcp = sub.add_parser("mcp", help="Run MCP (Model Context Protocol) stdio server")
    sp_mcp.add_argument("--no-adb", action="store_true", help="Disable all MCP ADB operations")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, remaining = parser.parse_known_args(argv)
    if remaining and args.cmd != "adb":
        parser.error("unrecognized arguments: " + " ".join(remaining))
    store = AgoraStore(args.db)

    if args.cmd == "adb":
        if remaining[:1] == ["--"]:
            remaining = remaining[1:]
        if not remaining:
            parser.error("adb requires a command")
        verified = store.verify_lease(args.device, args.owner, args.token)
        if not verified["ok"]:
            print(f"ADB lease check failed for {args.device}: {verified['reason']}", file=sys.stderr)
            return 1
        try:
            proc = execute_adb(verified["device"]["serial"], remaining, timeout=args.timeout)
        except (ValueError, OverflowError) as exc:
            print(f"ADB: {exc}", file=sys.stderr)
            return 2
        for stream, output in ((sys.stdout, proc.stdout), (sys.stderr, proc.stderr)):
            if hasattr(stream, "buffer"):
                stream.buffer.write(output)
                stream.buffer.flush()
            else:
                stream.write(output.decode("utf-8", errors="replace"))
        return proc.returncode if proc.returncode >= 0 else 128 - proc.returncode

    if args.cmd in ("board", "status"):
        if args.sync:
            sync_adb_into_store(store, probe=True)
        board = store.get_board()
        if args.json:
            print(json.dumps(board, ensure_ascii=False, indent=2))
        else:
            _print_board(board)
        return 0

    if args.cmd == "claim":
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
        deadline = time.time() + max(0, args.wait)
        while True:
            res = store.claim_device(
                owner=args.owner,
                purpose=args.purpose,
                device_ref=args.device,
                required_tags=tags,
                ttl_sec=args.ttl,
                pid=args.pid,
                eta_sec=args.eta,
                reservation_id=args.reservation_id,
            )
            if res["ok"] or time.time() >= deadline or res.get("reason") in ("device_not_found", "no_matching_device"):
                if args.json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    if res["ok"]:
                        print(f"CLAIMED {res['device']['id']} ({res['device']['serial']}) token={res['lease']['token']}")
                        if "hygiene" in res:
                            print(f"Hygiene: {res['hygiene']['status']}", file=sys.stderr)
                    else:
                        print(f"UNAVAILABLE: {json.dumps(res, ensure_ascii=False)}", file=sys.stderr)
                return 0 if res["ok"] else 1
            time.sleep(3)

    if args.cmd == "heartbeat":
        res = store.heartbeat(
            device_ref=args.device,
            owner=args.owner,
            eta_sec=args.eta,
            progress_note=args.note,
            extend_ttl_sec=args.extend_ttl,
            token=args.token,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0 if res["ok"] else 1

    if args.cmd == "release":
        res = store.release_device(
            device_ref=args.device,
            owner=args.owner,
            handoff_note=args.handoff,
            token=args.token,
            force=args.force,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0 if res["ok"] else 1

    if args.cmd == "reserve":
        tags = [t.strip() for t in args.tags.split(",") if t.strip()]
        start_ts = _parse_start_time(args.at, args.in_offset)
        mode = "scheduled" if start_ts is not None else args.mode
        dur_sec = _parse_duration(args.dur)
        res = store.reserve_device(
            requester=args.who,
            purpose=args.purpose,
            device_ref=args.device,
            required_tags=tags,
            mode=mode,
            priority=args.priority,
            start_at=start_ts,
            duration_sec=dur_sec,
            callback_cmd=args.callback_cmd,
            repeat_days=args.repeat_days,
            repeat_timezone=args.repeat_timezone,
            wait_timeout_sec=args.wait_timeout,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0 if res["ok"] else 1

    if args.cmd == "cancel":
        res = store.cancel_reservation(args.reservation_id, requester=args.who, series=args.series)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0 if res["ok"] else 1

    if args.cmd == "yield-check":
        res = store.check_yield(args.device, owner=args.owner, lookahead_sec=args.lookahead)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print("YIELD" if res.get("should_yield") else "KEEP", json.dumps(res, ensure_ascii=False))
        return 2 if res.get("should_yield") else 0

    if args.cmd == "say":
        res = store.post_message(
            sender=args.sender,
            body=args.body,
            device_ref=args.device,
            recipient=args.recipient,
            kind=args.kind,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0 if res["ok"] else 1

    if args.cmd == "inbox":
        if args.agent is not None:
            if args.device or args.recipient:
                parser.error("inbox --agent cannot be combined with --device or --for")
            try:
                inbox = store.get_inbox(args.agent, args.limit if args.limit is not None else 25)
            except ValueError as exc:
                parser.error(str(exc))
            if args.json:
                print(json.dumps(inbox, ensure_ascii=False, indent=2))
                return 0
            print(f"Inbox for {args.agent} at {_fmt_ts(inbox['timestamp'])}")
            for lease in inbox["active_leases"]:
                yield_status = " · yield requested" if lease["should_yield"] else ""
                print(f"Lease {lease['device_id']} · expires {_fmt_ts(lease['expires_at'])}{yield_status}")
            for state in ("ready", "waiting"):
                for reservation in inbox[f"{state}_reservations"]:
                    devices = ", ".join(reservation.get("claimable_device_ids", []))
                    target = devices or reservation["device_id"] or ", ".join(reservation["required_tags"]) or "any device"
                    print(f"{state.capitalize()} reservation #{reservation['id']} · {target} · {reservation['purpose']}")
            msgs = inbox["unread_messages"]
        else:
            msgs = store.list_messages(
                device_ref=args.device, recipient=args.recipient, limit=args.limit if args.limit is not None else 20,
            )
        if args.json:
            print(json.dumps(msgs, ensure_ascii=False, indent=2))
        else:
            for m in msgs:
                print(f"[{m['id']}] {_fmt_ts(m['created_at'])} {m['device_id']} | {m['sender']} -> {m['recipient']} ({m['kind']}): {m['body']}")
        return 0

    if args.cmd == "ack":
        res = store.ack_messages(args.agent, args.ids)
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else res)
        return 0

    if args.cmd == "device":
        if args.dev_cmd in ("hygiene", "reset"):
            try:
                res = (store.configure_hygiene(args.device, json.loads(args.hygiene))
                       if args.dev_cmd == "hygiene" else store.reset_device(args.device))
            except ValueError as exc:
                parser.error(str(exc))
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1

        if args.dev_cmd == "add":
            tags = [t.strip() for t in args.tags.split(",") if t.strip()]
            dev = store.register_device(
                serial=args.serial,
                device_id=args.device_id,
                label=args.label,
                kind=args.kind,
                tags=tags,
                notes=args.notes,
            )
            print(json.dumps(dev, ensure_ascii=False, indent=2))
            return 0
        if args.dev_cmd == "sync":
            synced = sync_adb_into_store(store, probe=not args.no_probe)
            print(json.dumps(synced, ensure_ascii=False, indent=2))
            return 0
        if args.dev_cmd == "ls":
            print(json.dumps(store.list_devices(), ensure_ascii=False, indent=2))
            return 0

    if args.cmd in ("serve", "worker"):
        worker = ReservationWorker(
            store, os.environ.get("PHONE_AGORA_READY_WEBHOOK"), os.environ.get("PHONE_AGORA_WEBHOOK_TOKEN"),
        )
        if args.cmd == "serve":
            serve_http(
                store, host=args.host, port=args.port, worker=worker,
                enable_adb=not args.no_adb, api_token=args.api_token,
            )
        else:
            try:
                worker.run(Event())
            except KeyboardInterrupt:
                pass
        return 0

    if args.cmd == "mcp":
        run_mcp_stdio(store, enable_adb=not args.no_adb)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
