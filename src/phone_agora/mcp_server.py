"""Zero-dependency MCP dispatcher and stdio server for phone-agora."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from typing import Any, Callable

from . import __version__
from .adb import DEFAULT_COMMAND_TIMEOUT, execute_adb, list_adb_devices, probe_device_health
from .store import AgoraStore


def _parse_iso_or_offset(value: str | None) -> float | None:
    if not value:
        return None
    s = value.strip()
    if s.startswith("+") and s[-1:].lower() in ("s", "m", "h"):
        mult = {"s": 1, "m": 60, "h": 3600}[s[-1].lower()]
        import time

        return time.time() + float(s[1:-1]) * mult
    return datetime.fromisoformat(s).timestamp()


def _tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "name": "agora_board",
            "description": "Get live status of all registered phones/tablets, active agent leases, ETAs, upcoming reservations, and recent agent-to-agent messages.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "message_limit": {"type": "integer", "default": 25},
                },
            },
        },
        {
            "name": "agora_claim",
            "description": "Claim an available device for exclusive use. Specify device_id/serial or required_tags (e.g. ['kakao']). Returns a lease token or busy/reservation info.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "owner": {"type": "string", "description": "Your agent/runner identifier"},
                    "purpose": {"type": "string", "description": "What you will do on the device"},
                    "device_id": {"type": "string", "description": "Specific device ID or ADB serial (optional)"},
                    "required_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Capability/account tags required if device_id is omitted",
                    },
                    "ttl_sec": {"type": "integer", "default": 1500},
                    "eta_sec": {"type": "integer", "description": "Estimated seconds until release"},
                    "reservation_id": {"type": "integer", "description": "Optional reservation ID being fulfilled"},
                },
                "required": ["owner", "purpose"],
            },
        },
        {
            "name": "agora_heartbeat",
            "description": "Report current progress note, updated ETA in seconds, or extend your active lease TTL.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "owner": {"type": "string"},
                    "eta_sec": {"type": "integer"},
                    "progress_note": {"type": "string"},
                    "extend_ttl_sec": {"type": "integer"},
                    "token": {"type": "string"},
                },
                "required": ["device_id", "owner"],
            },
        },
        {
            "name": "agora_release",
            "description": "Release a device lease and leave an optional handoff note for the next agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "owner": {"type": "string"},
                    "handoff_note": {"type": "string", "default": ""},
                    "token": {"type": "string"},
                    "force": {"type": "boolean", "default": False},
                },
                "required": ["device_id", "owner"],
            },
        },
        {
            "name": "agora_reserve",
            "description": "Reserve a device for a future scheduled time, next turn (right after current holder finishes), or ASAP queue.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "requester": {"type": "string"},
                    "purpose": {"type": "string"},
                    "device_id": {"type": "string"},
                    "required_tags": {"type": "array", "items": {"type": "string"}},
                    "mode": {"type": "string", "enum": ["next_turn", "scheduled", "asap"], "default": "next_turn"},
                    "priority": {"type": "string", "enum": ["normal", "high", "urgent"], "default": "normal"},
                    "start_at": {"type": "string", "description": "ISO timestamp or relative offset like '+10m' (for scheduled)"},
                    "duration_sec": {"type": "integer", "default": 300},
                    "repeat_days": {"type": "integer", "minimum": 1, "maximum": 90, "default": 1},
                    "repeat_timezone": {"type": "string", "description": "IANA timezone for daily repeats", "default": "UTC"},
                    "wait_timeout_sec": {"type": "integer", "minimum": 1, "description": "Optional expiry for next-turn and ASAP entries"},
                },
                "required": ["requester", "purpose"],
            },
        },
        {
            "name": "agora_cancel_reservation",
            "description": "Cancel a pending reservation by ID.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "reservation_id": {"type": "integer"},
                    "requester": {"type": "string"},
                    "series": {"type": "boolean", "default": False},
                },
                "required": ["reservation_id"],
            },
        },
        {
            "name": "agora_check_yield",
            "description": "Check if another agent has reserved this device or requested you to yield after your current task.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "owner": {"type": "string"},
                    "lookahead_sec": {"type": "integer", "default": 300},
                },
                "required": ["device_id", "owner"],
            },
        },
        {
            "name": "agora_say",
            "description": "Send a message to other agents on the phone-agora board (chat, request_yield, eta, handoff, alert).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sender": {"type": "string"},
                    "body": {"type": "string"},
                    "device_id": {"type": "string", "default": "global"},
                    "recipient": {"type": "string", "default": "all"},
                    "kind": {
                        "type": "string",
                        "enum": ["chat", "request_yield", "eta", "handoff", "alert"],
                        "default": "chat",
                    },
                },
                "required": ["sender", "body"],
            },
        },
        {
            "name": "agora_ack",
            "description": "Mark board messages as acknowledged by your agent.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {"type": "string"},
                    "message_ids": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["agent", "message_ids"],
            },
        },
        {
            "name": "agora_register_device",
            "description": "Register or update a device with human-readable ID, label, kind, and capability/account tags.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "serial": {"type": "string"},
                    "device_id": {"type": "string"},
                    "label": {"type": "string"},
                    "kind": {"type": "string", "enum": ["phone", "tablet", "emulator"], "default": "phone"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "notes": {"type": "string"},
                },
                "required": ["serial"],
            },
        },
        {
            "name": "agora_adb",
            "description": "Run an ADB command on a device leased by the caller.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "owner": {"type": "string"},
                    "args": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                    "token": {"type": "string"},
                    "timeout_sec": {"type": "number", "exclusiveMinimum": 0, "default": DEFAULT_COMMAND_TIMEOUT},
                },
                "required": ["device_id", "owner", "args"],
            },
        },
        {
            "name": "agora_inbox",
            "description": "Get an agent's leases and yield flags, claimable and waiting reservations, and unread messages.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent": {"type": "string"},
                    "message_limit": {"type": "integer", "default": 25},
                },
                "required": ["agent"],
            },
        },
        {
            "name": "agora_configure_hygiene",
            "description": "Replace a device's hygiene configuration. clear_data erases the named apps' data.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "device_id": {"type": "string"},
                    "hygiene": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "wake": {"type": "boolean"},
                            "home": {"type": "boolean"},
                            "force_stop": {"type": "array", "items": {"type": "string"}},
                            "clear_data": {"type": "array", "items": {"type": "string"}},
                            "on_claim": {"type": "boolean"},
                            "on_release": {"type": "boolean"},
                        },
                    },
                },
                "required": ["device_id", "hygiene"],
            },
        },
        {
            "name": "agora_reset_device",
            "description": "Apply configured hygiene actions to an idle device.",
            "inputSchema": {
                "type": "object",
                "properties": {"device_id": {"type": "string"}},
                "required": ["device_id"],
            },
        },
        {
            "name": "agora_sync_adb",
            "description": "Discover connected ADB devices and update their battery, temperature, and screen wake status.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "probe_health": {"type": "boolean", "default": True},
                },
            },
        },
    ]


class McpDispatcher:
    """Handles MCP JSON-RPC requests against an AgoraStore."""

    def __init__(self, store: AgoraStore, enable_adb: bool = True) -> None:
        self.store = store
        self.enable_adb = enable_adb
        self.handlers: dict[str, Callable[[dict[str, Any]], Any]] = {
            "agora_board": lambda a: self.store.get_board(message_limit=int(a.get("message_limit", 25))),
            "agora_claim": lambda a: self.store.claim_device(
                owner=a["owner"],
                purpose=a.get("purpose", ""),
                device_ref=a.get("device_id"),
                required_tags=a.get("required_tags"),
                ttl_sec=int(a.get("ttl_sec", 1500)),
                eta_sec=a.get("eta_sec"),
                reservation_id=a.get("reservation_id"),
                enable_adb=self.enable_adb,
            ),
            "agora_heartbeat": lambda a: self.store.heartbeat(
                device_ref=a["device_id"],
                owner=a["owner"],
                eta_sec=a.get("eta_sec"),
                progress_note=a.get("progress_note"),
                extend_ttl_sec=a.get("extend_ttl_sec"),
                token=a.get("token"),
            ),
            "agora_release": lambda a: self.store.release_device(
                device_ref=a["device_id"],
                owner=a["owner"],
                handoff_note=a.get("handoff_note", ""),
                token=a.get("token"),
                force=bool(a.get("force", False)),
                enable_adb=self.enable_adb,
            ),
            "agora_reserve": lambda a: self.store.reserve_device(
                requester=a["requester"],
                purpose=a.get("purpose", ""),
                device_ref=a.get("device_id"),
                required_tags=a.get("required_tags"),
                mode=a.get("mode", "next_turn"),
                priority=a.get("priority", "normal"),
                start_at=_parse_iso_or_offset(a.get("start_at")),
                duration_sec=int(a.get("duration_sec", 300)),
                repeat_days=int(a.get("repeat_days", 1)),
                repeat_timezone=a.get("repeat_timezone", "UTC"),
                wait_timeout_sec=a.get("wait_timeout_sec"),
            ),
            "agora_cancel_reservation": lambda a: self.store.cancel_reservation(
                reservation_id=int(a["reservation_id"]),
                requester=a.get("requester"),
                series=bool(a.get("series", False)),
            ),
            "agora_check_yield": lambda a: self.store.check_yield(
                device_ref=a["device_id"],
                owner=a["owner"],
                lookahead_sec=int(a.get("lookahead_sec", 300)),
            ),
            "agora_say": lambda a: self.store.post_message(
                sender=a["sender"],
                body=a["body"],
                device_ref=a.get("device_id", "global"),
                recipient=a.get("recipient", "all"),
                kind=a.get("kind", "chat"),
            ),
            "agora_ack": lambda a: self.store.ack_messages(
                agent=a["agent"],
                message_ids=[int(x) for x in a.get("message_ids", [])],
            ),
            "agora_register_device": lambda a: self.store.register_device(
                serial=a["serial"],
                device_id=a.get("device_id"),
                label=a.get("label"),
                kind=a.get("kind", "phone"),
                tags=a.get("tags"),
                notes=a.get("notes"),
            ),
            "agora_sync_adb": self._handle_sync_adb,
            "agora_adb": self._handle_adb,
            "agora_inbox": lambda a: self.store.get_inbox(a["agent"], message_limit=int(a.get("message_limit", 25))),
            "agora_configure_hygiene": lambda a: self.store.configure_hygiene(a["device_id"], a["hygiene"]),
            "agora_reset_device": lambda a: self.store.reset_device(a["device_id"], enable_adb=self.enable_adb),
        }

    def _handle_adb(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.enable_adb:
            return {"ok": False, "reason": "adb_disabled"}
        verified = self.store.verify_lease(args["device_id"], args["owner"], args.get("token"))
        if not verified["ok"]:
            return verified
        proc = execute_adb(
            verified["device"]["serial"], args["args"], timeout=args.get("timeout_sec", DEFAULT_COMMAND_TIMEOUT),
        )
        return {
            "ok": proc.returncode == 0,
            "exit_code": proc.returncode,
            "stdout": proc.stdout.decode("utf-8", errors="replace"),
            "stderr": proc.stderr.decode("utf-8", errors="replace"),
        }

    def _handle_sync_adb(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self.enable_adb:
            return {"ok": False, "reason": "adb_disabled"}
        probe = bool(args.get("probe_health", True))
        existing = {d["serial"]: d for d in self.store.list_devices()}
        synced = []
        for item in list_adb_devices():
            if item["adb_state"] != "device":
                continue
            serial = item["serial"]
            prev = existing.get(serial)
            health = probe_device_health(serial) if probe else {"adb_online": True}
            dev = self.store.register_device(
                serial=serial,
                device_id=prev["id"] if prev else serial,
                label=prev["label"] if prev else (item["model"] or serial),
                kind=prev["kind"] if prev else ("emulator" if serial.startswith("emulator-") else "phone"),
                health=health,
            )
            synced.append(dev)
        return {"ok": True, "synced_count": len(synced), "devices": synced}

    @staticmethod
    def rpc_error(code: int, message: str, req_id: Any = None) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def handle_payload(self, payload: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        if isinstance(payload, list):
            if not payload:
                return self.rpc_error(-32600, "Invalid Request")
            replies = [reply for req in payload if (reply := self.handle_request(req)) is not None]
            return replies or None
        return self.handle_request(payload)

    def handle_request(self, req: Any) -> dict[str, Any] | None:
        if not isinstance(req, dict) or req.get("jsonrpc", "2.0") != "2.0" or not isinstance(req.get("method"), str):
            return self.rpc_error(-32600, "Invalid Request")
        method = req.get("method")
        req_id = req.get("id")

        if method == "notifications/initialized" or req_id is None:
            return None
        params = req.get("params", {})
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return self.rpc_error(-32602, "Invalid params", req_id)

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}, "resources": {}},
                    "serverInfo": {"name": "phone-agora", "version": __version__},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tools_schema()}}

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments", {})
            if arguments is None:
                arguments = {}
            if not isinstance(arguments, dict):
                return self.rpc_error(-32602, "Invalid tool arguments", req_id)
            handler = self.handlers.get(name) if isinstance(name, str) else None
            if not handler:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Unknown tool: {name}"},
                }
            try:
                result = handler(arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, indent=2)}],
                        "isError": isinstance(result, dict) and result.get("ok") is False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        if method == "resources/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "resources": [
                        {
                            "uri": "agora://board",
                            "name": "Phone Agora Live Board",
                            "mimeType": "application/json",
                        }
                    ]
                },
            }

        if method == "resources/read":
            uri = params.get("uri")
            if uri == "agora://board":
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "contents": [
                            {
                                "uri": "agora://board",
                                "mimeType": "application/json",
                                "text": json.dumps(self.store.get_board(), ensure_ascii=False, indent=2),
                            }
                        ]
                    },
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": f"Unknown resource: {uri}"},
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def run_mcp_stdio(store: AgoraStore, *, enable_adb: bool = True) -> None:
    """Run newline-delimited JSON-RPC MCP server over stdin/stdout."""
    dispatcher = McpDispatcher(store, enable_adb=enable_adb)
    for line in sys.stdin:
        raw = line.strip()
        if not raw:
            continue
        try:
            req = json.loads(raw)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue
        resp = dispatcher.handle_payload(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
