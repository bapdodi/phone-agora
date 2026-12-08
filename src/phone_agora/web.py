"""Built-in Timetable Calendar Web Dashboard and JSON REST API for phone-agora."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import datetime
from http import HTTPStatus
from importlib.resources import files
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .adb import capture_screenshot, list_adb_devices, probe_device_health
from .mcp_server import McpDispatcher
from .notifications import ReservationWorker
from .store import AgoraStore


class DashboardAdb:
    def __init__(self, store: AgoraStore) -> None:
        self.store = store
        self.lock = threading.Lock()

    def refresh(self, register: bool = False) -> list[dict[str, Any]]:
        """Probe known devices and optionally register newly connected serials."""
        with self.lock:
            existing = {d["serial"]: d for d in self.store.list_devices()}
            online = {d["serial"]: d for d in list_adb_devices() if d["adb_state"] == "device"}
            synced = []
            for serial, device in existing.items():
                health = probe_device_health(serial) if serial in online else {"adb_online": False}
                prev_settings = (device.get("health") or {}).get("settings")
                if "settings" not in health and prev_settings:
                    health["settings"] = prev_settings
                updated = self.store.update_device_health(device["id"], {**health, "checked_at": time.time()})
                if updated and health["adb_online"]:
                    synced.append(updated)
            if register:
                for serial in online.keys() - existing.keys():
                    health = probe_device_health(serial)
                    if health["adb_online"]:
                        synced.append(self.store.register_device(
                            serial=serial, label=online[serial]["model"] or serial,
                            kind="emulator" if serial.startswith("emulator-") else "phone",
                            health={**health, "checked_at": time.time()},
                        ))
            return synced

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                self.refresh()
            except Exception:
                logging.exception("ADB health refresh failed")
            if stop.wait(20):
                break


def make_handler(
    store: AgoraStore, adb: DashboardAdb | None = None, *, enable_adb: bool = True, api_token: str | None = None,
) -> type[BaseHTTPRequestHandler]:
    adb = adb or DashboardAdb(store)
    dispatcher = McpDispatcher(store, enable_adb=enable_adb)
    expected_token = api_token.encode("utf-8") if api_token else None
    dashboard = files("phone_agora").joinpath("dashboard.html")

    class AgoraHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            if status == HTTPStatus.UNAUTHORIZED:
                self.send_header("WWW-Authenticate", "Bearer")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self, path: str) -> bool:
            if expected_token is None or not (path == "/mcp" or path.startswith("/api/")):
                return True
            scheme, _, token = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() == "bearer" and secrets.compare_digest(token.strip().encode("utf-8"), expected_token):
                return True
            self._send_json({"ok": False, "reason": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
            return False

        def _read_json(self, *, rpc: bool = False) -> Any:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length < 0 or length > 65536:
                raise ValueError("invalid request size")
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8")
            if rpc:
                return json.loads(raw)
            value = json.loads(raw) if raw.strip() else {}
            if not isinstance(value, dict):
                raise ValueError("expected a JSON object")
            return value

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            path = url.path
            if not self._authorized(path):
                return
            if path in ("/", "/index.html"):
                body = dashboard.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if path == "/api/board":
                usage_start = parse_qs(url.query).get("usage_start", [None])[0]
                try:
                    usage_start = float(usage_start) if usage_start is not None else None
                except ValueError:
                    self._send_json({"ok": False, "reason": "invalid_usage_start"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({**store.get_board(usage_start=usage_start), "adb_enabled": enable_adb})
                return
            if path == "/api/devices":
                self._send_json({"devices": store.list_devices()})
                return
            if path == "/api/messages":
                self._send_json({"messages": store.list_messages()})
                return
            if path == "/api/auth-check":
                self._send_json({"ok": True})
                return
            if path == "/api/inbox":
                params = parse_qs(url.query)
                try:
                    result = store.get_inbox(params.get("agent", [""])[0], int(params.get("message_limit", ["25"])[0]))
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(result)
                return
            if path == "/api/screenshot":
                self._screenshot(parse_qs(url.query).get("device_id", [""])[0])
                return
            if path == "/mcp":
                self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
                self.send_header("Allow", "POST")
                self.end_headers()
                return
            if path == "/healthz":
                self._send_json({"ok": True, "ts": time.time()})
                return
            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

        def _screenshot(self, device_ref: str) -> None:
            if not enable_adb:
                self._send_json({"ok": False, "reason": "adb_disabled"}, HTTPStatus.SERVICE_UNAVAILABLE)
                return
            device = store.get_device(device_ref)
            if device is None:
                self._send_json({"ok": False, "reason": "device_not_found"}, HTTPStatus.NOT_FOUND)
                return
            png = capture_screenshot(device["serial"])
            if png is None:
                self._send_json({"ok": False, "reason": "capture_failed"}, HTTPStatus.BAD_GATEWAY)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(png)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(png)

        def _handle_mcp(self) -> None:
            try:
                payload = self._read_json(rpc=True)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send_json(dispatcher.rpc_error(-32700, "Parse error"))
                return
            reply = dispatcher.handle_payload(payload)
            if reply is None:
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
            else:
                self._send_json(reply)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if not self._authorized(path):
                return
            try:
                if self.headers.get("Sec-Fetch-Site") == "cross-site":
                    self._send_json({"ok": False, "error": "cross_site_request"}, HTTPStatus.FORBIDDEN)
                    return
                if path == "/mcp":
                    self._handle_mcp()
                    return
                self._dispatch_post(path, self._read_json())
            except (KeyError, ValueError, TypeError, OverflowError, AttributeError) as exc:
                self._send_json({"ok": False, "error": f"invalid_request: {exc}"}, HTTPStatus.BAD_REQUEST)

        def _dispatch_post(self, path: str, data: dict[str, Any]) -> None:
            if path == "/api/claim":
                res = store.claim_device(
                    owner=data["owner"],
                    purpose=data.get("purpose", ""),
                    device_ref=data.get("device_id"),
                    required_tags=data.get("required_tags"),
                    ttl_sec=int(data.get("ttl_sec", 1500)),
                    pid=int(data.get("pid", 0)),
                    eta_sec=data.get("eta_sec"),
                    reservation_id=data.get("reservation_id"),
                    enable_adb=enable_adb,
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.CONFLICT)
                return

            if path == "/api/heartbeat":
                res = store.heartbeat(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    eta_sec=data.get("eta_sec"),
                    progress_note=data.get("progress_note"),
                    extend_ttl_sec=data.get("extend_ttl_sec"),
                    token=data.get("token"),
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/release":
                res = store.release_device(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    handoff_note=data.get("handoff_note", ""),
                    token=data.get("token"),
                    force=bool(data.get("force", False)),
                    lease_id=int(data["lease_id"]) if "lease_id" in data else None,
                    enable_adb=enable_adb,
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.BAD_REQUEST)
                return

            if path == "/api/reserve":
                start_raw = data.get("start_at")
                start_ts = float(start_raw) if isinstance(start_raw, (int, float)) else (
                    datetime.fromisoformat(start_raw).timestamp() if isinstance(start_raw, str) and start_raw else None
                )
                res = store.reserve_device(
                    requester=data["requester"],
                    purpose=data.get("purpose", ""),
                    device_ref=data.get("device_id"),
                    required_tags=data.get("required_tags"),
                    mode=data.get("mode", "next_turn"),
                    priority=data.get("priority", "normal"),
                    start_at=start_ts,
                    duration_sec=int(data.get("duration_sec", 300)),
                    repeat_days=int(data.get("repeat_days", 1)),
                    repeat_timezone=data.get("repeat_timezone", "UTC"),
                    wait_timeout_sec=int(data["wait_timeout_sec"]) if data.get("wait_timeout_sec") is not None else None,
                )
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.CONFLICT)
                return

            if path == "/api/cancel":
                res = store.cancel_reservation(
                    reservation_id=int(data["reservation_id"]),
                    requester=data.get("requester"),
                    series=bool(data.get("series", False)),
                )
                self._send_json(res)
                return

            if path == "/api/yield-check":
                res = store.check_yield(
                    device_ref=data["device_id"],
                    owner=data["owner"],
                    lookahead_sec=int(data.get("lookahead_sec", 300)),
                )
                self._send_json(res)
                return

            if path == "/api/messages":
                res = store.post_message(
                    sender=data["sender"],
                    body=data["body"],
                    device_ref=data.get("device_id", "global"),
                    recipient=data.get("recipient", "all"),
                    kind=data.get("kind", "chat"),
                )
                self._send_json(res)
                return

            if path == "/api/devices":
                dev = store.register_device(
                    serial=data["serial"],
                    device_id=data.get("device_id"),
                    label=data.get("label"),
                    kind=data.get("kind", "phone"),
                    tags=data.get("tags"),
                    notes=data.get("notes"),
                )
                self._send_json({"ok": True, "device": dev})
                return

            if path == "/api/sync-adb":
                if not enable_adb:
                    self._send_json({"ok": False, "reason": "adb_disabled"}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                synced = adb.refresh(register=True)
                self._send_json({"ok": True, "synced_count": len(synced), "devices": synced})
                return

            if path == "/api/device-tags":
                tags = data["tags"]
                if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                    raise ValueError("tags must be a list of strings")
                ok = store.set_device_tags(data["device_id"], tags)
                self._send_json(
                    {"ok": True} if ok else {"ok": False, "reason": "device_not_found"},
                    HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND,
                )
                return

            if path == "/api/device-hygiene":
                res = store.configure_hygiene(data["device_id"], data["hygiene"])
                self._send_json(res, HTTPStatus.OK if res["ok"] else HTTPStatus.NOT_FOUND)
                return

            if path == "/api/reset":
                res = store.reset_device(data["device_id"], enable_adb=enable_adb)
                status = {
                    "adb_disabled": HTTPStatus.SERVICE_UNAVAILABLE,
                    "device_not_found": HTTPStatus.NOT_FOUND,
                    "active_lease": HTTPStatus.CONFLICT,
                    "hygiene_failed": HTTPStatus.BAD_GATEWAY,
                }.get(res.get("reason"), HTTPStatus.OK)
                self._send_json(res, status)
                return

            self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)

    return AgoraHandler


def serve_http(
    store: AgoraStore, host: str = "127.0.0.1", port: int = 7788, worker: ReservationWorker | None = None,
    *, enable_adb: bool = True, api_token: str | None = None,
) -> None:
    adb = DashboardAdb(store)
    server = ThreadingHTTPServer((host, port), make_handler(store, adb, enable_adb=enable_adb, api_token=api_token))
    stop = threading.Event()
    if enable_adb:
        threading.Thread(target=adb.run, args=(stop,), daemon=True, name="adb-health").start()
    threading.Thread(target=(worker or ReservationWorker(store)).run, args=(stop,),
                     daemon=True, name="reservations").start()
    print(f"phone-agora dashboard listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
