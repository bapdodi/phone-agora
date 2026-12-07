"""Regression coverage for concurrent scheduling, expiry and webhook delivery."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
from threading import Barrier, Thread
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from phone_agora.notifications import ReservationWorker
from phone_agora.store import AgoraStore


class ReservationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = AgoraStore(Path(tmp.name) / "test.db")
        self.store.register_device("serial-a", device_id="a", tags=["camera"])
        self.store.register_device("serial-b", device_id="b", tags=["camera"])
        self.clock = patch("phone_agora.store.time.time", return_value=1_780_000_000)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.base = self.now.return_value

    def test_daily_series_is_atomic_and_cancellable(self):
        start = self.base + 3600
        later = self.store.reserve_device("other", device_ref="a", mode="scheduled", start_at=start + 86400)
        conflict = self.store.reserve_device("agent", device_ref="a", mode="scheduled", start_at=start, repeat_days=3)
        self.assertEqual(conflict["reason"], "schedule_conflict")
        self.assertEqual([r["id"] for r in self.store.get_board()["pending_reservations"]], [later["reservation"]["id"]])

        series = self.store.reserve_device("agent", required_tags=["camera"], mode="scheduled", start_at=start, repeat_days=3)
        pending = [r for r in self.store.get_board()["pending_reservations"] if r["series_id"] == series["series_id"]]
        self.assertEqual([r["device_id"] for r in pending], ["b"] * 3)
        self.assertEqual([r["start_at"] for r in pending], [start + i * 86400 for i in range(3)])
        self.assertEqual(self.store.cancel_reservation(series["reservation_ids"][1], "agent", series=True)["cancelled"], 3)
        self.assertEqual(len(self.store.get_board()["pending_reservations"]), 1)

    def test_daily_series_preserves_wall_clock_across_dst(self):
        zone = ZoneInfo("America/New_York")
        start = datetime(2027, 3, 13, 9, tzinfo=zone).timestamp()
        result = self.store.reserve_device(
            "agent", device_ref="a", mode="scheduled", start_at=start, repeat_days=3, repeat_timezone=zone.key,
        )
        self.assertTrue(result["ok"])
        slots = self.store.get_board()["pending_reservations"]
        self.assertEqual([datetime.fromtimestamp(r["start_at"], zone).hour for r in slots], [9, 9, 9])
        self.assertEqual(slots[1]["start_at"] - slots[0]["start_at"], 23 * 3600)
        nonexistent = self.store.reserve_device(
            "agent", device_ref="a", mode="scheduled", start_at=datetime(2027, 3, 13, 2, 30, tzinfo=zone).timestamp(),
            repeat_days=2, repeat_timezone=zone.key,
        )
        self.assertEqual(nonexistent["reason"], "nonexistent_local_time")

    def test_concurrent_writers_cannot_double_book(self):
        barrier = Barrier(2)

        def book(owner):
            barrier.wait()
            return self.store.reserve_device(owner, device_ref="a", mode="scheduled", start_at=self.base + 600)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(book, ["agent-a", "agent-b"]))
        self.assertEqual(sum(r["ok"] for r in results), 1)
        self.assertIn("schedule_conflict", [r.get("reason") for r in results])

    def test_claim_respects_owner_start_end_and_adjacent_priority(self):
        start = self.base + 100
        first = self.store.reserve_device("one", device_ref="a", mode="scheduled", start_at=start, duration_sec=60)
        self.store.reserve_device("two", device_ref="a", mode="scheduled", start_at=start + 60, priority="urgent")
        res_id = first["reservation"]["id"]
        self.assertEqual(self.store.claim_device("intruder", device_ref="a", reservation_id=res_id)["reason"], "invalid_reservation")
        self.assertFalse(self.store.claim_device("one", device_ref="a", reservation_id=res_id)["ok"])
        earlier = self.store.claim_device("other", device_ref="a")
        self.assertEqual(earlier["lease"]["expires_at"], start)
        self.assertEqual(self.store.heartbeat("a", "other", extend_ttl_sec=1000)["lease"]["expires_at"], start)

        self.now.return_value = start + 5
        claim = self.store.claim_device("one", device_ref="a", reservation_id=res_id)
        self.assertEqual(claim["lease"]["expires_at"], start + 60)
        self.assertEqual(self.store.heartbeat("a", "one", extend_ttl_sec=1000)["lease"]["expires_at"], start + 60)
        self.now.return_value = start + 65
        self.assertTrue(self.store.claim_device("two", device_ref="a")["ok"])
        usage = {row["owner"]: row["seconds"] for row in self.store.get_board(usage_start=self.base+20)["usage_today"]["by_agent"]}
        self.assertEqual(usage, {"other": 80, "one": 55})

    def test_queue_timeout_and_stale_release(self):
        first = self.store.claim_device("first", device_ref="a")
        self.store.reserve_device("waiting", device_ref="a", wait_timeout_sec=20)
        self.now.return_value += 21
        self.store.maintenance_tick()
        self.assertFalse(self.store.get_board()["pending_reservations"])
        self.assertFalse(self.store.check_yield("a", "first")["should_yield"])
        self.store.release_device("a", "first")
        second = self.store.claim_device("second", device_ref="a")
        self.assertEqual(self.store.release_device("a", "human", force=True, lease_id=first["lease"]["id"])["reason"], "lease_changed")
        self.assertEqual(self.store.get_board()["devices"][0]["active_lease"]["id"], second["lease"]["id"])

    def test_webhook_retries_and_board_notice_is_unique(self):
        requests = []

        class Receiver(BaseHTTPRequestHandler):
            def do_POST(self):
                requests.append((
                    json.loads(self.rfile.read(int(self.headers["Content-Length"]))),
                    self.headers["Idempotency-Key"],
                ))
                self.send_response(503 if len(requests) == 1 else 204)
                self.end_headers()

            def log_message(self, *_):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as receiver:
            runner = Thread(target=receiver.serve_forever)
            runner.start()
            try:
                self.store.claim_device("holder", device_ref="a")
                r = self.store.reserve_device("waiting", device_ref="a")
                worker = ReservationWorker(self.store, f"http://127.0.0.1:{receiver.server_port}/ready")
                worker.tick()
                self.assertEqual(requests, [])
                self.store.release_device("a", "holder")
                with self.assertLogs(level="WARNING"):
                    worker.tick()
                self.assertEqual(len(requests), 1)
                worker.tick()
                self.assertEqual(len(requests), 1)
                self.now.return_value += 15
                worker.tick()
                worker.tick()
                self.assertEqual(len(requests), 2)
                self.assertEqual(requests[0], requests[1])
                self.assertEqual(requests[0][0]["reservation_id"], r["reservation"]["id"])
                self.assertEqual(requests[0][0]["device_id"], "a")
                notices = [m for m in self.store.list_messages() if "ready to claim" in m["body"]]
                self.assertEqual(len(notices), 1)
            finally:
                receiver.shutdown()
                runner.join()


if __name__ == "__main__":
    unittest.main()
