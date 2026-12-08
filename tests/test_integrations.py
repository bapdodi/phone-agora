"""Integration coverage for lease-gated ADB, hygiene, inbox, and HTTP MCP."""

import io
import json
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from phone_agora.adb import PNG_SIGNATURE, capture_screenshot, execute_adb, run_device_hygiene
from phone_agora.cli import main
from phone_agora.mcp_server import McpDispatcher
from phone_agora.store import AgoraStore
from phone_agora.web import make_handler


def tool_request(name, arguments, request_id=1):
    return {
        "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }


def tool_result(response):
    result = response["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "agora.db"
        self.store = AgoraStore(self.path)
        self.store.register_device("serial-a", device_id="a", tags=["camera"])

    @contextmanager
    def http(self, **options):
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store, **options)) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.01,))
            thread.start()
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

            def request(path, data=None, *, token=None, method=None):
                headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                    if not isinstance(data, bytes):
                        data = json.dumps(data)
                connection.request(method or ("GET" if data is None else "POST"), path, data, headers)
                response = connection.getresponse()
                return response.status, dict(response.getheaders()), response.read()

            try:
                yield request
            finally:
                connection.close()
                server.shutdown()
                thread.join()

    def cli(self, *args):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["--db", str(self.path), *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_verify_lease_requires_owner_and_checks_optional_or_required_token(self):
        self.assertEqual(self.store.verify_lease("missing", "agent")["reason"], "device_not_found")
        self.assertEqual(self.store.verify_lease("a", "agent")["reason"], "no_active_lease")
        with patch("phone_agora.store.time.time", return_value=1000) as clock:
            lease = self.store.claim_device("agent", device_ref="a", ttl_sec=10)["lease"]
            self.assertEqual(self.store.verify_lease("a", "other", lease["token"])["reason"], "no_active_lease")
            self.assertEqual(self.store.verify_lease("a", "agent", "")["reason"], "invalid_token")
            self.assertEqual(self.store.verify_lease("a", "agent", "오류")["reason"], "invalid_token")
            self.assertTrue(self.store.verify_lease("serial-a", "agent")["ok"])
            self.assertEqual(self.store.verify_lease("a", "agent", require_token=True)["reason"], "token_required")
            verified = self.store.verify_lease("serial-a", "agent", lease["token"], require_token=True)
            self.assertEqual(verified["device"]["id"], "a")
            self.assertEqual(verified["lease"]["id"], lease["id"])
            clock.return_value = 1010
            self.assertEqual(self.store.verify_lease("a", "agent", lease["token"])["reason"], "no_active_lease")
        self.assertEqual(self.store.list_messages()[0]["kind"], "alert")

    def test_cli_adb_preserves_arguments_streams_and_status(self):
        command = ["adb", "a", "--owner", "agent"]
        with patch("phone_agora.adb.find_adb_binary", return_value="/fake/adb"), patch(
            "phone_agora.adb.subprocess.run",
            return_value=subprocess.CompletedProcess([], 7, b"out\n", b"err\n"),
        ) as run:
            self.assertIn("no_active_lease", self.cli(*command, "--", "get-state")[2])
            lease = self.store.claim_device("agent", device_ref="a")["lease"]
            self.assertIn("invalid_token", self.cli(*command, "--token", "wrong", "get-state")[2])
            run.assert_not_called()
            result = self.cli(
                *command, "--token", lease["token"], "--timeout", "3", "--", "shell", "echo", "--owner", "literal",
            )
            self.assertEqual(result, (7, "out\n", "err\n"))
            run.assert_called_once_with(
                ["/fake/adb", "-s", "serial-a", "shell", "echo", "--owner", "literal"],
                capture_output=True, timeout=3.0,
            )
            self.assertEqual(self.cli(*command, "get-state")[0], 7)

    def test_adb_rejects_global_options_and_handles_subprocess_errors(self):
        with patch("phone_agora.adb.subprocess.run") as run:
            for args in (["-s", "serial-b", "shell"], ["kill-server"], [], "shell"):
                with self.subTest(args=args), self.assertRaises(ValueError):
                    execute_adb("serial-a", args)
            with self.assertRaises(ValueError):
                execute_adb("serial-a", ["get-state"], float("nan"))
            run.assert_not_called()
            run.side_effect = subprocess.TimeoutExpired("adb", 1, output=b"partial")
            result = execute_adb("serial-a", ["get-state"], timeout=1)
            self.assertEqual(result.returncode, 124)
            self.assertEqual(result.stdout, b"partial")
            run.side_effect = FileNotFoundError("adb")
            self.assertEqual(execute_adb("serial-a", ["get-state"]).returncode, 127)

    def test_mcp_adb_enforces_lease_and_reports_output(self):
        dispatcher = McpDispatcher(self.store)
        arguments = {"device_id": "a", "owner": "agent", "args": ["get-state"]}
        request = tool_request("agora_adb", arguments)
        with patch("phone_agora.mcp_server.execute_adb") as run:
            self.assertEqual(tool_result(dispatcher.handle_request(request)), (True, {"ok": False, "reason": "no_active_lease"}))
            lease = self.store.claim_device("agent", device_ref="a")["lease"]
            arguments["token"] = "wrong"
            self.assertEqual(tool_result(dispatcher.handle_request(request))[1]["reason"], "invalid_token")
            run.assert_not_called()
            arguments.update(token=lease["token"], timeout_sec=2)
            run.return_value = subprocess.CompletedProcess([], 0, b"device\n", b"")
            self.assertEqual(tool_result(dispatcher.handle_request(request)), (
                False, {"ok": True, "exit_code": 0, "stdout": "device\n", "stderr": ""},
            ))
            run.assert_called_once_with("serial-a", ["get-state"], timeout=2)

    def test_hygiene_schema_migrates_and_configuration_survives_updates(self):
        legacy_path = self.path.with_name("legacy.db")
        with sqlite3.connect(legacy_path) as conn:
            conn.executescript("""
                CREATE TABLE devices (
                    id TEXT PRIMARY KEY,
                    serial TEXT UNIQUE NOT NULL,
                    label TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'phone',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    status_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                INSERT INTO devices(id, serial, label, created_at, updated_at)
                VALUES ('a', 'serial-a', 'Old phone', 1, 1);
            """)
        legacy = AgoraStore(legacy_path)
        self.assertEqual(legacy.get_device("a")["hygiene"], {})
        hygiene = {"wake": True, "force_stop": ["com.example.App_1"], "on_release": True}
        self.assertTrue(legacy.configure_hygiene("serial-a", hygiene)["ok"])
        legacy.update_device_health("a", {"adb_online": False})
        device = legacy.register_device("serial-a", label="Phone")
        self.assertEqual(device["hygiene"], hygiene)
        self.assertEqual(device["health"], {"adb_online": False})
        for invalid in ([], {"wake": 1}, {"clear_data": "com.app"}, {"other": True},
                        {"force_stop": ["bad"]}, {"clear_data": ["com.app; cmd"]}, {"clear_data": ["com.app\n"]}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                legacy.configure_hygiene("a", invalid)
        self.assertEqual(legacy.get_device("a")["hygiene"], hygiene)
        self.assertEqual(legacy.configure_hygiene("a", {})["device"]["hygiene"], {})

    def test_hygiene_runs_only_on_new_claim_and_authorized_release(self):
        config = {"home": True, "on_claim": True, "on_release": True}
        self.store.configure_hygiene("a", config)
        failure = {"ok": False, "status": "failed", "steps": []}
        with patch("phone_agora.store.run_device_hygiene", return_value=failure) as run:
            claimed = self.store.claim_device("agent", device_ref="a")
            self.assertTrue(claimed["ok"])
            self.assertEqual(claimed["hygiene"], failure)
            self.assertTrue(self.store.claim_device("agent", device_ref="a")["renewed"])
            self.assertFalse(self.store.release_device("a", "other")["ok"])
            self.assertFalse(self.store.reset_device("a")["ok"])
            run.assert_called_once_with("serial-a", config)
            released = self.store.release_device("a", "agent", token=claimed["lease"]["token"])
            self.assertTrue(released["ok"])
            self.assertEqual(released["hygiene"], failure)
            self.assertEqual(run.call_count, 2)
            self.assertEqual(self.store.get_board()["devices"][0]["state"], "idle")

    def test_hygiene_uses_safe_commands_and_reports_pm_clear_failure(self):
        with patch("phone_agora.adb.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0, b"", b""),
            subprocess.CompletedProcess([], 0, b"", b""),
            subprocess.CompletedProcess([], 0, b"", b""),
            subprocess.CompletedProcess([], 0, b"Failed\n", b""),
        ]) as run:
            result = run_device_hygiene("serial-a", {
                "wake": True, "home": True, "force_stop": ["com.example.app"], "clear_data": ["com.example.app"],
            })
        self.assertFalse(result["ok"])
        self.assertEqual([step["ok"] for step in result["steps"]], [True, True, True, False])
        self.assertEqual([call.args[0][1:] for call in run.call_args_list], [
            ["-s", "serial-a", "shell", "input", "keyevent", "KEYCODE_WAKEUP"],
            ["-s", "serial-a", "shell", "input", "keyevent", "KEYCODE_HOME"],
            ["-s", "serial-a", "shell", "am", "force-stop", "com.example.app"],
            ["-s", "serial-a", "shell", "pm", "clear", "com.example.app"],
        ])
        with patch("phone_agora.adb.subprocess.run", side_effect=FileNotFoundError):
            self.store.configure_hygiene("a", {"on_release": True, "home": True})
            self.store.claim_device("agent", device_ref="a")
            result = self.store.release_device("a", "agent")
            self.assertTrue(result["ok"])
            self.assertEqual(result["hygiene"]["steps"][0]["exit_code"], 127)

    def test_hygiene_configuration_and_reset_in_cli_mcp_and_http(self):
        dispatch = McpDispatcher(self.store)
        code, out, _ = self.cli("device", "hygiene", "a", '{"wake": true}')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["device"]["hygiene"], {"wake": True})
        req = tool_request("agora_configure_hygiene", {"device_id": "a", "hygiene": {"home": True}})
        self.assertFalse(tool_result(dispatch.handle_request(req))[0])
        with self.http() as request, patch(
            "phone_agora.adb.subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"", b""),
        ) as run:
            self.assertEqual(request("/api/device-hygiene", {"device_id": "a", "hygiene": {"home": "yes"}})[0], 400)
            self.assertEqual(request("/api/device-hygiene", {"device_id": "missing", "hygiene": {}})[0], 404)
            self.assertEqual(request("/api/device-hygiene", {"device_id": "a", "hygiene": {"wake": True}})[0], 200)
            self.assertEqual(request("/api/reset", {"device_id": "missing"})[0], 404)
            self.assertEqual(self.cli("device", "reset", "a")[0], 0)
            self.assertFalse(tool_result(dispatch.handle_request(tool_request("agora_reset_device", {"device_id": "a"})))[0])
            status, _, body = request("/api/reset", {"device_id": "a"})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["hygiene"]["status"], "completed")
            self.store.claim_device("agent", device_ref="a")
            self.assertEqual(request("/api/reset", {"device_id": "a"})[0], 409)
            self.assertEqual(run.call_count, 3)
            self.store.release_device("a", "agent")
            run.return_value = subprocess.CompletedProcess([], 1, b"", b"device offline")
            self.assertEqual(request("/api/reset", {"device_id": "a"})[0], 502)

    def test_inbox_filters_reservations_and_messages_before_limit(self):
        for device_id in ("b", "c", "d"):
            self.store.register_device("serial-"+device_id, device_id=device_id, tags=["camera"] if device_id == "b" else [])
        self.store.claim_device("agent", device_ref="a")
        self.store.reserve_device("other", device_ref="a")
        self.store.reserve_device("other", device_ref="c", priority="urgent")
        blocked = self.store.reserve_device("agent", device_ref="c")["reservation"]
        ready = self.store.reserve_device("agent", required_tags=["camera"])["reservation"]
        start = time.time() + 120
        scheduled = self.store.reserve_device("agent", device_ref="d", mode="scheduled", start_at=start)["reservation"]
        broadcast = self.store.post_message("other", "broadcast")["message"]
        self.store.post_message("other", "private", recipient="other")
        direct = self.store.post_message("other", "direct", recipient="agent")["message"]
        self.store.ack_messages("agent", [direct["id"]])
        self.store.ack_messages("someone-else", [broadcast["id"]])
        inbox = self.store.get_inbox("agent", message_limit=1)
        self.assertEqual([lease["device_id"] for lease in inbox["active_leases"]], ["a"])
        self.assertTrue(inbox["active_leases"][0]["should_yield"])
        self.assertEqual([r["id"] for r in inbox["ready_reservations"]], [ready["id"]])
        self.assertEqual(inbox["ready_reservations"][0]["claimable_device_ids"], ["b"])
        self.assertEqual({r["id"] for r in inbox["waiting_reservations"]}, {blocked["id"], scheduled["id"]})
        self.assertEqual([m["id"] for m in inbox["unread_messages"]], [broadcast["id"]])
        with patch("phone_agora.store.time.time", return_value=start):
            inbox = self.store.get_inbox("agent")
            self.assertEqual([r["id"] for r in inbox["ready_reservations"]], [scheduled["id"], ready["id"]])

    def test_inbox_available_across_interfaces_with_legacy_cli(self):
        self.store.post_message("other", "hello", recipient="agent")
        self.assertEqual(self.cli("inbox", "--agent", "agent", "--json")[0], 0)
        self.assertEqual(json.loads(self.cli("inbox", "--agent", "agent", "--json")[1])["agent"], "agent")
        self.assertIn("hello", self.cli("inbox", "--agent", "agent")[1])
        self.assertIsInstance(json.loads(self.cli("inbox", "--json")[1]), list)
        response = McpDispatcher(self.store).handle_request(tool_request("agora_inbox", {"agent": "agent"}))
        self.assertEqual(tool_result(response)[1]["unread_messages"][0]["body"], "hello")
        with self.http() as request:
            self.assertEqual(request("/api/inbox")[0], 400)
            status, _, body = request("/api/inbox?agent=agent")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["unread_messages"][0]["body"], "hello")

    def test_http_mcp_batches_notifications_and_errors(self):
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        with self.http() as request:
            status, _, body = request("/mcp", ping)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body), {"jsonrpc": "2.0", "id": 1, "result": {}})
            status, _, body = request("/mcp", [ping, notification, 1, {**ping, "id": 2}])
            self.assertEqual(status, 200)
            replies = json.loads(body)
            self.assertEqual([reply["id"] for reply in replies], [1, None, 2])
            self.assertEqual(replies[1]["error"]["code"], -32600)
            self.assertEqual(request("/mcp", notification)[::2], (204, b""))
            self.assertEqual(request("/mcp", [notification])[::2], (204, b""))
            self.assertEqual(json.loads(request("/mcp", [])[2])["error"]["code"], -32600)
            self.assertEqual(json.loads(request("/mcp", b"{invalid")[2])["error"]["code"], -32700)

    def test_http_no_adb_blocks_mcp_rest_and_automatic_hooks(self):
        self.store.configure_hygiene("a", {"wake": True, "on_claim": True, "on_release": True})
        with self.http(enable_adb=False) as request, patch("phone_agora.adb.subprocess.run") as run:
            status, _, body = request("/mcp", tool_request("agora_claim", {"device_id": "a", "owner": "agent"}))
            self.assertEqual(status, 200)
            self.assertTrue(tool_result(json.loads(body))[1]["ok"])
            for name in ("agora_sync_adb", "agora_reset_device", "agora_adb"):
                call = tool_request(name, {"device_id": "a", "owner": "agent", "args": ["get-state"]})
                self.assertEqual(tool_result(json.loads(request("/mcp", call)[2]))[1]["reason"], "adb_disabled")
            self.assertEqual(request("/api/release", {"device_id": "a", "owner": "agent"})[0], 200)
            self.assertEqual(request("/api/claim", {"device_id": "a", "owner": "agent"})[0], 200)
            self.assertEqual(request("/mcp", tool_request("agora_release", {"device_id": "a", "owner": "agent"}))[0], 200)
            self.assertEqual(request("/api/reset", {"device_id": "a"})[0], 503)
            self.assertEqual(request("/api/screenshot?device_id=a")[0], 503)
            self.assertEqual(request("/api/sync-adb", {})[0], 503)
            run.assert_not_called()

    def test_screenshot_requires_png_and_preserves_binary_http_body(self):
        png = PNG_SIGNATURE + b"\x00\xff"
        with self.http() as request, patch("phone_agora.adb.find_adb_binary", return_value="/fake/adb"), patch(
            "phone_agora.adb.subprocess.run", return_value=subprocess.CompletedProcess([], 0, png, b""),
        ) as run:
            self.assertEqual(request("/api/screenshot?device_id=missing")[0], 404)
            run.assert_not_called()
            status, headers, body = request("/api/screenshot?device_id=serial-a")
            self.assertEqual((status, headers["Content-Type"], body), (200, "image/png", png))
            self.assertEqual(headers["Cache-Control"], "no-store")
            run.assert_called_once_with(
                ["/fake/adb", "-s", "serial-a", "exec-out", "screencap", "-p"], capture_output=True, timeout=8.0,
            )
            run.return_value = subprocess.CompletedProcess([], 0, b"not a PNG", b"")
            self.assertEqual(request("/api/screenshot?device_id=a")[0], 502)
            run.return_value = subprocess.CompletedProcess([], 1, png, b"device offline")
            self.assertIsNone(capture_screenshot("serial-a"))

    def test_bearer_token_protects_api_and_mcp_and_keeps_dashboard_public(self):
        with self.http(api_token="local-token") as request, patch("phone_agora.web.capture_screenshot") as capture:
            status, _, html = request("/")
            self.assertEqual(status, 200)
            self.assertIn(b"/api/auth-check", html)
            self.assertIn(b"screen-image", html)
            self.assertNotIn(b"local-token", html)
            self.assertEqual(request("/healthz")[0], 200)
            status, headers, _ = request("/api/auth-check")
            self.assertEqual((status, headers["WWW-Authenticate"]), (401, "Bearer"))
            self.assertEqual(request("/api/board", token="wrong")[0], 401)
            self.assertEqual(request("/api/screenshot?device_id=a")[0], 401)
            self.assertEqual(request("/api/claim", {"device_id": "a", "owner": "agent"})[0], 401)
            ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            self.assertEqual(request("/mcp", ping)[0], 401)
            for path in ("/api/auth-check", "/api/board"):
                self.assertEqual(request(path, token="local-token")[0], 200)
            self.assertEqual(request("/mcp", ping, token="local-token")[0], 200)
            capture.assert_not_called()
        self.assertEqual(self.store.verify_lease("a", "agent")["reason"], "no_active_lease")

    def test_serve_cli_reads_env_token_and_explicit_override(self):
        with patch.dict("os.environ", {"PHONE_AGORA_API_TOKEN": "env-token"}), patch("phone_agora.cli.serve_http") as serve:
            self.assertEqual(self.cli("serve", "--no-adb")[0], 0)
            self.assertEqual(serve.call_args.kwargs["api_token"], "env-token")
            self.assertFalse(serve.call_args.kwargs["enable_adb"])
            self.assertEqual(self.cli("serve", "--api-token", "flag-token")[0], 0)
            self.assertEqual(serve.call_args.kwargs["api_token"], "flag-token")
