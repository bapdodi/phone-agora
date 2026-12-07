"""End-to-end tests for phone-agora store, MCP server, HTTP API, and CLI."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from phone_agora.cli import main as cli_main
from phone_agora.mcp_server import McpDispatcher
from phone_agora.store import AgoraStore
from phone_agora.web import make_handler


class PhoneAgoraTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "agora.db"
        self.store = AgoraStore(self.db_path)
        self.store.register_device(
            serial="100.83.92.8:5555",
            device_id="phone-main",
            label="Galaxy S10",
            kind="phone",
            tags=["kakao", "carrot", "insta:sy_jang11"],
        )
        self.store.register_device(
            serial="100.125.97.36:5555",
            device_id="tablet-1",
            label="Tab S9",
            kind="tablet",
            tags=["insta:wiek.da", "insta:jb_ejjdk"],
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_claim_renew_and_release_with_handoff(self) -> None:
        r1 = self.store.claim_device(owner="event-runner", purpose="Apply event #1", device_ref="phone-main", eta_sec=120)
        self.assertTrue(r1["ok"])
        token = r1["lease"]["token"]

        # Another agent cannot claim the same device while leased
        r2 = self.store.claim_device(owner="blog-agent", purpose="Kakao login", device_ref="phone-main")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "unavailable")

        # Same owner renews idempotently
        r1_renew = self.store.claim_device(owner="event-runner", purpose="Apply event #1 step 2", device_ref="phone-main")
        self.assertTrue(r1_renew["ok"])
        self.assertTrue(r1_renew["renewed"])

        # Heartbeat updates ETA and posts eta message
        hb = self.store.heartbeat("phone-main", owner="event-runner", eta_sec=30, progress_note="Submitting form", token=token)
        self.assertTrue(hb["ok"])
        self.assertEqual(hb["lease"]["eta_seconds"], 30)

        # Release with handoff note
        rel = self.store.release_device("phone-main", owner="event-runner", handoff_note="Kakao logged in, battery 80%", token=token)
        self.assertTrue(rel["ok"])

        board = self.store.get_board()
        self.assertEqual(board["devices"][0]["state"], "idle")
        self.assertEqual(board["devices"][0]["last_handoff"]["note"], "Kakao logged in, battery 80%")

    def test_tag_matching_and_dead_pid_expiry(self) -> None:
        # Claim by capability tag without specifying device serial
        r1 = self.store.claim_device(
            owner="insta-worker",
            purpose="Comment on post",
            required_tags=["insta:wiek.da"],
            pid=999999,  # non-existent PID should auto-expire on next check
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["device"]["id"], "tablet-1")

        # Next check detects dead PID and frees device automatically
        r2 = self.store.claim_device(owner="another-worker", purpose="Follow", required_tags=["insta:wiek.da"])
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["device"]["id"], "tablet-1")

    def test_next_turn_reservation_and_soft_yield(self) -> None:
        # event-runner holds phone-main
        claim = self.store.claim_device(owner="event-runner", purpose="Event #10", device_ref="phone-main")
        self.assertTrue(claim["ok"])

        # Initially no yield needed
        y0 = self.store.check_yield("phone-main", owner="event-runner")
        self.assertFalse(y0["should_yield"])

        # blog-agent books next_turn with high priority for kakao
        res = self.store.reserve_device(
            requester="blog-agent",
            purpose="Kakao 2FA approval",
            required_tags=["kakao"],
            mode="next_turn",
            priority="high",
            duration_sec=120,
        )
        self.assertTrue(res["ok"])

        # event-runner checks yield -> now should_yield is True!
        y1 = self.store.check_yield("phone-main", owner="event-runner")
        self.assertTrue(y1["should_yield"])
        self.assertEqual(len(y1["waiting_reservations"]), 1)

        # event-runner releases; next_reservation points to blog-agent
        rel = self.store.release_device("phone-main", owner="event-runner", handoff_note="Yielding to blog-agent")
        self.assertTrue(rel["ok"])
        self.assertIsNotNone(rel["next_reservation"])
        self.assertEqual(rel["next_reservation"]["requester"], "blog-agent")

        # A third unreserved agent trying to cut in gets blocked by blog-agent's reservation
        cut_in = self.store.claim_device(owner="random-agent", purpose="Cut in", device_ref="phone-main")
        self.assertFalse(cut_in["ok"])

        # blog-agent claims and fulfills its reservation
        blog_claim = self.store.claim_device(owner="blog-agent", purpose="Kakao 2FA approval", device_ref="phone-main")
        self.assertTrue(blog_claim["ok"])
        self.assertEqual(blog_claim["claimed_reservation_id"], res["reservation"]["id"])

    def test_scheduled_conflict_detection(self) -> None:
        t0 = time.time() + 600
        r1 = self.store.reserve_device(
            requester="agent-a",
            purpose="Scheduled run",
            device_ref="phone-main",
            mode="scheduled",
            start_at=t0,
            duration_sec=300,
        )
        self.assertTrue(r1["ok"])

        # Overlapping slot fails
        r2 = self.store.reserve_device(
            requester="agent-b",
            purpose="Overlapping run",
            device_ref="phone-main",
            mode="scheduled",
            start_at=t0 + 120,
            duration_sec=180,
        )
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "schedule_conflict")

        # Non-overlapping slot succeeds
        r3 = self.store.reserve_device(
            requester="agent-b",
            purpose="Later run",
            device_ref="phone-main",
            mode="scheduled",
            start_at=t0 + 400,
            duration_sec=180,
        )
        self.assertTrue(r3["ok"])

    def test_messages_and_ack(self) -> None:
        msg = self.store.post_message(
            sender="carrot-agent",
            recipient="event-runner",
            device_ref="phone-main",
            kind="request_yield",
            body="Need phone-main for 30s to reply to buyer",
        )
        self.assertTrue(msg["ok"])
        y = self.store.check_yield("phone-main", owner="event-runner")
        self.assertTrue(y["should_yield"])
        self.assertEqual(len(y["yield_requests"]), 1)

        ack = self.store.ack_messages("event-runner", [msg["message"]["id"]])
        self.assertEqual(ack["updated"], 1)
        y_after = self.store.check_yield("phone-main", owner="event-runner")
        self.assertFalse(y_after["should_yield"])

    def test_mcp_dispatcher(self) -> None:
        disp = McpDispatcher(self.store)
        init = disp.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        assert init is not None
        self.assertEqual(init["result"]["serverInfo"]["name"], "phone-agora")

        tools = disp.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert tools is not None
        names = {t["name"] for t in tools["result"]["tools"]}
        self.assertIn("agora_claim", names)
        self.assertIn("agora_reserve", names)
        self.assertIn("agora_check_yield", names)

        call = disp.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "agora_claim",
                    "arguments": {"owner": "claude-1", "purpose": "Check app", "device_id": "phone-main"},
                },
            }
        )
        assert call is not None
        self.assertFalse(call["result"]["isError"])
        payload = json.loads(call["result"]["content"][0]["text"])
        self.assertTrue(payload["ok"])

        res_read = disp.handle_request(
            {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "agora://board"}}
        )
        assert res_read is not None
        board_json = json.loads(res_read["result"]["contents"][0]["text"])
        self.assertEqual(len(board_json["devices"]), 2)

    def test_http_api_and_dashboard(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.store))
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("phone-agora", html)

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/reserve",
                data=json.dumps(
                    {"requester": "web-user", "device_id": "phone-main", "purpose": "Test UI"}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/board") as resp:
                board = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(board["pending_reservations"]), 1)
        finally:
            server.shutdown()
            server.server_close()

    def test_cli_flow(self) -> None:
        db = str(self.db_path)
        self.assertEqual(cli_main(["--db", db, "claim", "phone-main", "--owner", "cli-a", "--purpose", "test"]), 0)
        self.assertEqual(cli_main(["--db", db, "reserve", "phone-main", "--who", "cli-b", "--purpose", "next"]), 0)
        # yield-check returns exit code 2 when should_yield is True
        self.assertEqual(cli_main(["--db", db, "yield-check", "phone-main", "--owner", "cli-a"]), 2)
        self.assertEqual(cli_main(["--db", db, "release", "phone-main", "--owner", "cli-a", "--handoff", "done"]), 0)


if __name__ == "__main__":
    unittest.main()
