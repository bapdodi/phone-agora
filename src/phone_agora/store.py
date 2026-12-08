"""SQLite-backed coordination store for shared Android/mobile devices."""

from __future__ import annotations

import json
import math
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .adb import run_device_hygiene, validate_hygiene

PRIORITY_RANK = {"normal": 1, "high": 2, "urgent": 3}
VALID_PRIORITIES = set(PRIORITY_RANK)
VALID_MODES = {"scheduled", "next_turn", "asap"}
MAX_REPEAT_DAYS = 90
SCHEDULE_GUARD_SECONDS = 60
VALID_MSG_KINDS = {"chat", "request_yield", "eta", "handoff", "alert"}


def default_db_path() -> Path:
    env_path = os.environ.get("PHONE_AGORA_DB")
    if env_path:
        return Path(env_path).expanduser()
    return Path.home() / ".local" / "share" / "phone-agora" / "agora.db"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return [str(x) for x in val] if isinstance(val, list) else []
    except json.JSONDecodeError:
        return []


def _json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except json.JSONDecodeError:
        return {}


@dataclass
class AgoraStore:
    """Thread- and multi-process-safe coordination store backed by SQLite WAL."""

    db_path: Path | str | None = None

    def __post_init__(self) -> None:
        self.path = Path(self.db_path).expanduser() if self.db_path else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _tx(self, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        conn = sqlite3.connect(str(self.path), timeout=10.0)
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            conn.executescript(
                """
                BEGIN IMMEDIATE;

                CREATE TABLE IF NOT EXISTS devices (
                    id TEXT PRIMARY KEY,
                    serial TEXT UNIQUE NOT NULL,
                    label TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'phone',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    notes TEXT NOT NULL DEFAULT '',
                    status_json TEXT NOT NULL DEFAULT '{}',
                    hygiene_json TEXT NOT NULL DEFAULT '{}',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS leases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
                    owner TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT '',
                    token TEXT NOT NULL,
                    pid INTEGER NOT NULL DEFAULT 0,
                    acquired_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    eta_seconds INTEGER,
                    progress_note TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    released_at REAL,
                    handoff_note TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_leases_active
                    ON leases(device_id, status);

                CREATE TABLE IF NOT EXISTS reservations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT REFERENCES devices(id) ON DELETE CASCADE,
                    required_tags_json TEXT NOT NULL DEFAULT '[]',
                    requester TEXT NOT NULL,
                    purpose TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'normal',
                    mode TEXT NOT NULL DEFAULT 'next_turn',
                    start_at REAL,
                    duration_sec INTEGER NOT NULL DEFAULT 300,
                    end_at REAL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    assigned_device_id TEXT,
                    callback_cmd TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_res_status
                    ON reservations(status, mode, start_at);

                CREATE TABLE IF NOT EXISTS reservation_series (
                    reservation_id INTEGER PRIMARY KEY REFERENCES reservations(id) ON DELETE CASCADE,
                    series_id INTEGER NOT NULL REFERENCES reservations(id) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_reservation_series ON reservation_series(series_id);

                CREATE TABLE IF NOT EXISTS reservation_notifications (
                    reservation_id INTEGER PRIMARY KEY REFERENCES reservations(id) ON DELETE CASCADE,
                    payload_json TEXT NOT NULL,
                    delivered_at REAL,
                    retry_at REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0
                );

                CREATE INDEX IF NOT EXISTS idx_leases_usage ON leases(released_at);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    device_id TEXT NOT NULL DEFAULT 'global',
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL DEFAULT 'all',
                    kind TEXT NOT NULL DEFAULT 'chat',
                    body TEXT NOT NULL,
                    ack_by_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_msg_created
                    ON messages(created_at DESC);
                """
            )
            if "hygiene_json" not in {row[1] for row in conn.execute("PRAGMA table_info(devices)")}:
                conn.execute("ALTER TABLE devices ADD COLUMN hygiene_json TEXT NOT NULL DEFAULT '{}'")
            conn.commit()
        finally:
            conn.close()

    def _resolve_device_row(self, conn: sqlite3.Connection, device_ref: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT * FROM devices WHERE id = ? OR serial = ?",
            (device_ref, device_ref),
        ).fetchone()

    def _expire_stale(self, conn: sqlite3.Connection, now: float | None = None) -> None:
        ts = now if now is not None else time.time()
        active_leases = conn.execute(
            "SELECT id, device_id, owner, pid, expires_at FROM leases WHERE status = 'active'"
        ).fetchall()
        for row in active_leases:
            if row["expires_at"] <= ts or not _pid_alive(int(row["pid"])):
                conn.execute(
                    "UPDATE leases SET status = 'expired', released_at = ?, handoff_note = ? WHERE id = ?",
                    (min(ts, row["expires_at"]), "Lease expired automatically (TTL/PID).", row["id"]),
                )
                conn.execute(
                    """
                    UPDATE reservations SET status = 'expired', updated_at = ?
                    WHERE status = 'claimed' AND assigned_device_id = ? AND requester = ?
                    """,
                    (ts, row["device_id"], row["owner"]),
                )
                conn.execute(
                    "INSERT INTO messages(device_id, sender, recipient, kind, body, created_at) VALUES (?, ?, 'all', 'alert', ?, ?)",
                    (
                        row["device_id"],
                        "system",
                        f"Lease held by {row['owner']} expired automatically; device is now free.",
                        ts,
                    ),
                )

        # Also expire queue entries with a requested wait deadline.
        conn.execute(
            """
            UPDATE reservations
            SET status = 'expired', updated_at = ?
            WHERE status = 'pending' AND end_at <= ?
            """,
            (ts, ts),
        )

    @staticmethod
    def _row_to_device(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "serial": row["serial"],
            "label": row["label"],
            "kind": row["kind"],
            "tags": _json_list(row["tags_json"]),
            "notes": row["notes"],
            "health": _json_dict(row["status_json"]),
            "hygiene": _json_dict(row["hygiene_json"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> dict[str, Any]:
        now = time.time()
        return {
            "id": row["id"],
            "device_id": row["device_id"],
            "owner": row["owner"],
            "purpose": row["purpose"],
            "token": row["token"],
            "pid": row["pid"],
            "acquired_at": row["acquired_at"],
            "expires_at": row["expires_at"],
            "remaining_ttl_sec": max(0, int(row["expires_at"] - now)),
            "eta_seconds": row["eta_seconds"],
            "progress_note": row["progress_note"],
            "status": row["status"],
            "released_at": row["released_at"],
            "handoff_note": row["handoff_note"],
        }

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "device_id": row["device_id"],
            "required_tags": _json_list(row["required_tags_json"]),
            "requester": row["requester"],
            "purpose": row["purpose"],
            "priority": row["priority"],
            "mode": row["mode"],
            "start_at": row["start_at"],
            "duration_sec": row["duration_sec"],
            "end_at": row["end_at"],
            "status": row["status"],
            "assigned_device_id": row["assigned_device_id"],
            "callback_cmd": row["callback_cmd"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "device_id": row["device_id"],
            "sender": row["sender"],
            "recipient": row["recipient"],
            "kind": row["kind"],
            "body": row["body"],
            "ack_by": _json_list(row["ack_by_json"]),
            "created_at": row["created_at"],
        }

    def register_device(
        self,
        serial: str,
        device_id: str | None = None,
        label: str | None = None,
        kind: str = "phone",
        tags: list[str] | None = None,
        notes: str | None = None,
        health: dict[str, Any] | None = None,
        hygiene: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert or update a managed Android device."""
        if hygiene is not None:
            validate_hygiene(hygiene)
        now = time.time()
        dev_id = device_id or serial
        with self._tx(write=True) as conn:
            existing = conn.execute(
                "SELECT * FROM devices WHERE id = ? OR serial = ?",
                (dev_id, serial),
            ).fetchone()
            if existing:
                new_label = label if label is not None else existing["label"]
                new_kind = kind if kind else existing["kind"]
                new_tags = tags if tags is not None else _json_list(existing["tags_json"])
                new_notes = notes if notes is not None else existing["notes"]
                new_health = health if health is not None else _json_dict(existing["status_json"])
                hygiene_json = json.dumps(hygiene) if hygiene is not None else existing["hygiene_json"]
                conn.execute(
                    """
                    UPDATE devices
                    SET serial = ?, label = ?, kind = ?, tags_json = ?, notes = ?, status_json = ?, hygiene_json = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        serial,
                        new_label,
                        new_kind,
                        json.dumps(new_tags, ensure_ascii=False),
                        new_notes,
                        json.dumps(new_health, ensure_ascii=False),
                        hygiene_json,
                        now,
                        existing["id"],
                    ),
                )
                row = conn.execute("SELECT * FROM devices WHERE id = ?", (existing["id"],)).fetchone()
            else:
                conn.execute(
                    """
                    INSERT INTO devices(id, serial, label, kind, tags_json, notes, status_json, hygiene_json, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dev_id,
                        serial,
                        label or dev_id,
                        kind or "phone",
                        json.dumps(tags or [], ensure_ascii=False),
                        notes or "",
                        json.dumps(health or {}, ensure_ascii=False),
                        json.dumps(hygiene or {}),
                        now,
                        now,
                    ),
                )
                row = conn.execute("SELECT * FROM devices WHERE id = ?", (dev_id,)).fetchone()
            assert row is not None
            return self._row_to_device(row)

    def update_device_health(self, device_ref: str, health: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()
        with self._tx(write=True) as conn:
            row = self._resolve_device_row(conn, device_ref)
            if not row:
                return None
            conn.execute(
                "UPDATE devices SET status_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(health, ensure_ascii=False), now, row["id"]),
            )
            updated = conn.execute("SELECT * FROM devices WHERE id = ?", (row["id"],)).fetchone()
            assert updated is not None
            return self._row_to_device(updated)

    def set_device_tags(self, device_ref: str, tags: list[str]) -> bool:
        """Update tags independently of concurrent health and registration changes."""
        with self._tx(write=True) as conn:
            row = self._resolve_device_row(conn, device_ref)
            if not row:
                return False
            conn.execute(
                "UPDATE devices SET tags_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(tags, ensure_ascii=False), time.time(), row["id"]),
            )
            return True

    def list_devices(self) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            rows = conn.execute("SELECT * FROM devices ORDER BY id ASC").fetchall()
            return [self._row_to_device(r) for r in rows]

    def get_device(self, device_ref: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            device = self._resolve_device_row(conn, device_ref)
            return self._row_to_device(device) if device else None

    def configure_hygiene(self, device_ref: str, hygiene: dict[str, Any]) -> dict[str, Any]:
        """Replace the device's hygiene configuration. An empty object clears it."""
        validate_hygiene(hygiene)
        with self._tx(write=True) as conn:
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found"}
            updated_at = time.time()
            conn.execute(
                "UPDATE devices SET hygiene_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(hygiene), updated_at, dev["id"]),
            )
            return {"ok": True, "device": {**self._row_to_device(dev), "hygiene": hygiene, "updated_at": updated_at}}

    @staticmethod
    def _apply_hygiene(device: sqlite3.Row, hygiene: dict[str, Any]) -> dict[str, Any]:
        try:
            return run_device_hygiene(device["serial"], hygiene)
        except ValueError as exc:
            return {"ok": False, "status": "invalid_configuration", "error": str(exc)}

    def reset_device(self, device_ref: str, *, enable_adb: bool = True) -> dict[str, Any]:
        """Run the configured actions while the device is idle."""
        if not enable_adb:
            return {"ok": False, "reason": "adb_disabled"}
        with self._tx(write=True) as conn:
            self._expire_stale(conn)
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found"}
            active = conn.execute(
                "SELECT 1 FROM leases WHERE device_id = ? AND status = 'active'", (dev["id"],),
            ).fetchone()
            if active:
                return {"ok": False, "reason": "active_lease"}
            hygiene = self._apply_hygiene(dev, _json_dict(dev["hygiene_json"]))
            result = {"ok": hygiene["ok"], "device_id": dev["id"], "hygiene": hygiene}
            if not hygiene["ok"]:
                result["reason"] = "hygiene_failed"
            return result

    def verify_lease(
        self, device_ref: str, owner: str, token: str | None = None, *, require_token: bool = False,
    ) -> dict[str, Any]:
        """Check lease ownership and optionally require proof via its token."""
        with self._tx(write=True) as conn:
            self._expire_stale(conn)
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found"}
            lease = conn.execute(
                "SELECT * FROM leases WHERE device_id = ? AND status = 'active' AND owner = ?",
                (dev["id"], owner),
            ).fetchone()
            if not lease:
                return {"ok": False, "reason": "no_active_lease"}
            if token is None and require_token:
                return {"ok": False, "reason": "token_required"}
            if token is not None and (
                not isinstance(token, str)
                or not token.isascii()
                or not secrets.compare_digest(token, lease["token"])
            ):
                return {"ok": False, "reason": "invalid_token"}
            return {"ok": True, "device": self._row_to_device(dev), "lease": self._row_to_lease(lease)}

    def _device_matches_tags(self, device_tags: list[str], required_tags: list[str]) -> bool:
        if not required_tags:
            return True
        tag_set = {t.strip().lower() for t in device_tags if t.strip()}
        return all(req.strip().lower() in tag_set for req in required_tags if req.strip())

    def _reservation_matches_device(self, res_row: sqlite3.Row, dev_row: sqlite3.Row) -> bool:
        if res_row["device_id"]:
            return res_row["device_id"] == dev_row["id"]
        req_tags = _json_list(res_row["required_tags_json"])
        dev_tags = _json_list(dev_row["tags_json"])
        return self._device_matches_tags(dev_tags, req_tags)

    def _ordered_pending_reservations(self, conn: sqlite3.Connection) -> list[sqlite3.Row]:
        rows = conn.execute(
            "SELECT * FROM reservations WHERE status = 'pending' ORDER BY created_at ASC"
        ).fetchall()
        return sorted(
            rows,
            key=lambda r: (
                0 if r["mode"] == "scheduled" else 1,
                -PRIORITY_RANK.get(r["priority"], 1),
                r["start_at"] if r["start_at"] is not None else r["created_at"],
                r["created_at"],
            ),
        )

    def claim_device(
        self,
        owner: str,
        purpose: str = "",
        device_ref: str | None = None,
        required_tags: list[str] | None = None,
        ttl_sec: int = 1500,
        pid: int = 0,
        eta_sec: int | None = None,
        reservation_id: int | None = None,
        *,
        enable_adb: bool = True,
    ) -> dict[str, Any]:
        """Claim an available device immediately if no conflicting lease/reservation blocks it."""
        tags_req = [t for t in (required_tags or []) if t.strip()]
        with self._tx(write=True) as conn:
            now = time.time()
            self._expire_stale(conn, now)

            if device_ref:
                dev_row = self._resolve_device_row(conn, device_ref)
                if not dev_row:
                    return {"ok": False, "reason": "device_not_found", "device_ref": device_ref}
                candidates = [dev_row]
            else:
                all_devs = conn.execute("SELECT * FROM devices ORDER BY id ASC").fetchall()
                candidates = [
                    d for d in all_devs if self._device_matches_tags(_json_list(d["tags_json"]), tags_req)
                ]
                if not candidates:
                    return {
                        "ok": False,
                        "reason": "no_matching_device",
                        "required_tags": tags_req,
                    }

            pending_res = self._ordered_pending_reservations(conn)
            if reservation_id is not None:
                explicit = next((row for row in pending_res if row["id"] == reservation_id), None)
                if explicit is None or explicit["requester"] != owner:
                    return {"ok": False, "reason": "invalid_reservation"}
                candidates = [device for device in candidates if self._reservation_matches_device(explicit, device)]

            # A plain claim can renew an existing lease.
            for dev in candidates:
                own_lease = conn.execute(
                    "SELECT * FROM leases WHERE device_id = ? AND status = 'active' AND owner = ?",
                    (dev["id"], owner),
                ).fetchone()
                if own_lease and reservation_id is None:
                    new_exp = self._lease_deadline(
                        conn, pending_res, dev, owner, now, now + max(10, int(ttl_sec)),
                    )
                    if new_exp <= now:
                        return {"ok": False, "reason": "reservation_due"}

                    conn.execute(
                        """
                        UPDATE leases
                        SET purpose = ?, expires_at = ?, eta_seconds = ?, pid = ?
                        WHERE id = ?
                        """,
                        (
                            purpose or own_lease["purpose"],
                            new_exp,
                            eta_sec if eta_sec is not None else own_lease["eta_seconds"],
                            int(pid),
                            own_lease["id"],
                        ),
                    )
                    updated = conn.execute("SELECT * FROM leases WHERE id = ?", (own_lease["id"],)).fetchone()
                    assert updated is not None
                    return {
                        "ok": True,
                        "renewed": True,
                        "device": self._row_to_device(dev),
                        "lease": self._row_to_lease(updated),
                    }

            busy_details: list[dict[str, Any]] = []

            for dev in candidates:
                active = conn.execute(
                    "SELECT * FROM leases WHERE device_id = ? AND status = 'active'",
                    (dev["id"],),
                ).fetchone()
                if active:
                    busy_details.append(
                        {
                            "device_id": dev["id"],
                            "reason": "active_lease",
                            "lease": self._row_to_lease(active),
                        }
                    )
                    continue

                next_res = self._next_for_device(pending_res, dev, now)
                if (next_res is not None and (
                    next_res["requester"] != owner
                    or (next_res["mode"] == "scheduled" and next_res["start_at"] > now)
                    or (reservation_id is not None and next_res["id"] != reservation_id)
                )) or (reservation_id is not None and next_res is None):
                    busy_details.append({
                        "device_id": dev["id"], "reason": "reserved",
                        "reservation": self._row_to_reservation(next_res) if next_res is not None else None,
                    })
                    continue

                matching_own_res = next_res
                token = secrets.token_hex(12)
                expires_at = self._lease_deadline(
                    conn, pending_res, dev, owner, now, now + max(10, int(ttl_sec)),
                )
                if matching_own_res is not None and matching_own_res["mode"] == "scheduled":
                    expires_at = min(expires_at, matching_own_res["end_at"])
                if expires_at <= now:
                    continue
                cur = conn.execute(
                    """
                    INSERT INTO leases(
                        device_id, owner, purpose, token, pid, acquired_at, expires_at, eta_seconds, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')
                    """,
                    (dev["id"], owner, purpose, token, int(pid), now, expires_at, eta_sec),
                )
                lease_id = cur.lastrowid
                if matching_own_res is not None:
                    conn.execute(
                        """
                        UPDATE reservations
                        SET status = 'claimed', assigned_device_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (dev["id"], now, matching_own_res["id"]),
                    )
                lease_row = conn.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
                assert lease_row is not None
                result = {
                    "ok": True,
                    "renewed": False,
                    "device": self._row_to_device(dev),
                    "lease": self._row_to_lease(lease_row),
                    "claimed_reservation_id": matching_own_res["id"] if matching_own_res else None,
                }
                hygiene = result["device"]["hygiene"]
                if enable_adb and hygiene.get("on_claim"):
                    # Keep the lease transition and bounded hook serialized across processes.
                    result["hygiene"] = self._apply_hygiene(dev, hygiene)
                return result

            return {
                "ok": False,
                "reason": "unavailable",
                "details": busy_details,
            }

    def heartbeat(
        self,
        device_ref: str,
        owner: str,
        eta_sec: int | None = None,
        progress_note: str | None = None,
        extend_ttl_sec: int | None = None,
        token: str | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx(write=True) as conn:
            self._expire_stale(conn, now)
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found"}
            lease = conn.execute(
                "SELECT * FROM leases WHERE device_id = ? AND status = 'active' AND owner = ?",
                (dev["id"], owner),
            ).fetchone()
            if not lease:
                return {"ok": False, "reason": "no_active_lease"}
            if token and lease["token"] != token:
                return {"ok": False, "reason": "invalid_token"}

            new_exp = now + int(extend_ttl_sec) if extend_ttl_sec else lease["expires_at"]
            if extend_ttl_sec:
                new_exp = self._lease_deadline(
                    conn, self._ordered_pending_reservations(conn), dev, owner, now, new_exp,
                )
                if new_exp <= now:
                    return {"ok": False, "reason": "reservation_due"}
            new_eta = eta_sec if eta_sec is not None else lease["eta_seconds"]
            new_note = progress_note if progress_note is not None else lease["progress_note"]
            conn.execute(
                "UPDATE leases SET expires_at = ?, eta_seconds = ?, progress_note = ? WHERE id = ?",
                (new_exp, new_eta, new_note, lease["id"]),
            )
            if progress_note or eta_sec is not None:
                parts = []
                if progress_note:
                    parts.append(progress_note)
                if eta_sec is not None:
                    parts.append(f"ETA ~{eta_sec}s")
                conn.execute(
                    "INSERT INTO messages(device_id, sender, recipient, kind, body, created_at) VALUES (?, ?, 'all', 'eta', ?, ?)",
                    (dev["id"], owner, " | ".join(parts), now),
                )
            updated = conn.execute("SELECT * FROM leases WHERE id = ?", (lease["id"],)).fetchone()
            assert updated is not None
            return {"ok": True, "lease": self._row_to_lease(updated)}

    def release_device(
        self,
        device_ref: str,
        owner: str,
        handoff_note: str = "",
        token: str | None = None,
        force: bool = False,
        lease_id: int | None = None,
        *,
        enable_adb: bool = True,
    ) -> dict[str, Any]:
        now = time.time()
        with self._tx(write=True) as conn:
            self._expire_stale(conn, now)
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found"}
            if force:
                lease = conn.execute(
                    "SELECT * FROM leases WHERE device_id = ? AND status = 'active'",
                    (dev["id"],),
                ).fetchone()
            else:
                lease = conn.execute(
                    "SELECT * FROM leases WHERE device_id = ? AND status = 'active' AND owner = ?",
                    (dev["id"], owner),
                ).fetchone()
            if not lease:
                return {"ok": False, "reason": "no_active_lease"}
            if lease_id is not None and lease["id"] != lease_id:
                return {"ok": False, "reason": "lease_changed"}
            if not force and token and lease["token"] != token:
                return {"ok": False, "reason": "invalid_token"}

            conn.execute(
                "UPDATE leases SET status = 'released', released_at = ?, handoff_note = ? WHERE id = ?",
                (now, handoff_note, lease["id"]),
            )
            conn.execute(
                """
                UPDATE reservations
                SET status = 'completed', updated_at = ?
                WHERE status = 'claimed' AND assigned_device_id = ? AND requester = ?
                """,
                (now, dev["id"], lease["owner"]),
            )
            if handoff_note:
                conn.execute(
                    "INSERT INTO messages(device_id, sender, recipient, kind, body, created_at) VALUES (?, ?, 'all', 'handoff', ?, ?)",
                    (dev["id"], owner if not force else f"{owner} (force)", handoff_note, now),
                )

            result = {
                "ok": True,
                "device_id": dev["id"],
                "released_owner": lease["owner"],
            }
            hygiene = _json_dict(dev["hygiene_json"])
            if enable_adb and hygiene.get("on_release"):
                result["hygiene"] = self._apply_hygiene(dev, hygiene)
                now = time.time()
                self._expire_stale(conn, now)
            next_waiting = self._next_for_device(self._ordered_pending_reservations(conn), dev, now)
            result["next_reservation"] = self._row_to_reservation(next_waiting) if next_waiting else None
            return result

    def _next_for_device(
        self, pending: list[sqlite3.Row], device: sqlite3.Row, now: float,
    ) -> sqlite3.Row | None:
        upcoming = queued = None
        for row in pending:
            if not self._reservation_matches_device(row, device):
                continue
            if row["mode"] == "scheduled":
                if row["start_at"] <= now < row["end_at"]:
                    return row
                if upcoming is None and now < row["start_at"] <= now + SCHEDULE_GUARD_SECONDS:
                    upcoming = row
            elif queued is None:
                queued = row
        return upcoming if upcoming is not None else queued

    def _lease_deadline(
        self, conn: sqlite3.Connection, pending: list[sqlite3.Row],
        device: sqlite3.Row, owner: str, now: float, requested: float,
    ) -> float:
        next_res = self._next_for_device(pending, device, now)
        if (next_res is not None and next_res["mode"] == "scheduled"
                and next_res["start_at"] <= now and next_res["requester"] != owner):
            return now
        claimed_end = conn.execute(
            """
            SELECT MIN(end_at) FROM reservations
            WHERE status = 'claimed' AND mode = 'scheduled' AND assigned_device_id = ? AND requester = ?
            """,
            (device["id"], owner),
        ).fetchone()[0]
        if claimed_end is not None:
            requested = min(requested, claimed_end)
        for row in pending:
            if (row["mode"] == "scheduled" and row["start_at"] > now
                    and self._reservation_matches_device(row, device)):
                requested = min(requested, row["start_at"])
        return requested

    def reserve_device(
        self,
        requester: str,
        purpose: str = "",
        device_ref: str | None = None,
        required_tags: list[str] | None = None,
        mode: str = "next_turn",
        priority: str = "normal",
        start_at: float | None = None,
        duration_sec: int = 300,
        callback_cmd: str = "",
        repeat_days: int = 1,
        repeat_timezone: str = "UTC",
        wait_timeout_sec: int | None = None,
    ) -> dict[str, Any]:
        """Book one slot, an atomic daily series, or a queue entry."""
        if mode not in VALID_MODES:
            return {"ok": False, "reason": "invalid_mode", "valid": sorted(VALID_MODES)}
        if priority not in VALID_PRIORITIES:
            return {"ok": False, "reason": "invalid_priority", "valid": sorted(VALID_PRIORITIES)}
        if not 1 <= repeat_days <= MAX_REPEAT_DAYS or (repeat_days > 1 and mode != "scheduled"):
            return {"ok": False, "reason": "invalid_repeat_days"}
        if wait_timeout_sec is not None and (wait_timeout_sec <= 0 or mode == "scheduled"):
            return {"ok": False, "reason": "invalid_wait_timeout"}
        tags = [tag.strip() for tag in (required_tags or []) if tag.strip()]
        dur = max(30, int(duration_sec))

        with self._tx(write=True) as conn:
            now = time.time()
            self._expire_stale(conn, now)
            if device_ref:
                device = self._resolve_device_row(conn, device_ref)
                if not device:
                    return {"ok": False, "reason": "device_not_found", "device_ref": device_ref}
                devices = [device]
            else:
                devices = conn.execute("SELECT * FROM devices ORDER BY id").fetchall()
                if not devices and not tags:
                    return {"ok": False, "reason": "no_devices_registered"}
            device_id = devices[0]["id"] if device_ref else None
            intervals: list[tuple[float | None, float | None]] = [
                (None, now + wait_timeout_sec if wait_timeout_sec else None)
            ]

            if mode == "scheduled":
                start = now if start_at is None else start_at
                if not math.isfinite(start) or not math.isfinite(start + dur) or start + dur <= now:
                    return {"ok": False, "reason": "invalid_schedule"}
                starts = [start]
                if repeat_days > 1:
                    try:
                        zone = ZoneInfo(repeat_timezone)
                        local = datetime.fromtimestamp(start, zone)
                        for day in range(1, repeat_days):
                            occurrence = local + timedelta(days=day)
                            stamp = occurrence.timestamp()
                            if datetime.fromtimestamp(stamp, zone).replace(tzinfo=None) != occurrence.replace(tzinfo=None):
                                return {"ok": False, "reason": "nonexistent_local_time", "date": occurrence.isoformat()}
                            starts.append(stamp)
                    except (ZoneInfoNotFoundError, OverflowError, ValueError, OSError):
                        return {"ok": False, "reason": "invalid_repeat_timezone_or_date"}
                    if any(left + dur > right for left, right in zip(starts, starts[1:])):
                        return {"ok": False, "reason": "series_self_conflict"}

                candidates = [
                    d for d in devices if device_ref or self._device_matches_tags(_json_list(d["tags_json"]), tags)
                ]
                if not candidates:
                    return {"ok": False, "reason": "no_matching_device"}
                existing = conn.execute(
                    """
                    SELECT * FROM reservations WHERE mode = 'scheduled'
                      AND status IN ('pending', 'claimed') AND start_at < ? AND end_at > ?
                    """,
                    (starts[-1] + dur, start),
                ).fetchall()
                active = {
                    row["device_id"]: row for row in conn.execute("SELECT * FROM leases WHERE status = 'active'")
                }
                conflicts: dict[int, dict[str, Any]] = {}
                busy_devices = []
                for candidate in candidates:
                    candidate_id = candidate["id"]
                    overlaps = [
                        row for row in existing
                        if ((row["assigned_device_id"] == candidate_id or self._reservation_matches_device(row, candidate))
                            and any(row["start_at"] < stamp + dur and row["end_at"] > stamp for stamp in starts))
                    ]
                    conflicts.update((row["id"], self._row_to_reservation(row)) for row in overlaps)
                    if candidate_id in active and active[candidate_id]["expires_at"] > start:
                        busy_devices.append(candidate_id)
                    elif not overlaps:
                        device_id = candidate_id
                        break
                else:
                    return {
                        "ok": False, "reason": "schedule_conflict", "conflicts": list(conflicts.values()),
                        "busy_devices": busy_devices,
                    }
                intervals = [(stamp, stamp + dur) for stamp in starts]

            reservation_ids = []
            for start, end in intervals:
                cur = conn.execute(
                    """
                    INSERT INTO reservations(
                        device_id, required_tags_json, requester, purpose, priority, mode,
                        start_at, duration_sec, end_at, status, callback_cmd, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                    """,
                    (device_id, json.dumps(tags, ensure_ascii=False), requester, purpose, priority, mode,
                     start, dur, end, callback_cmd, now, now),
                )
                reservation_ids.append(cur.lastrowid)
            first_id = reservation_ids[0]
            if repeat_days > 1:
                conn.executemany(
                    "INSERT INTO reservation_series(reservation_id, series_id) VALUES (?, ?)",
                    [(res_id, first_id) for res_id in reservation_ids],
                )
            # The queue and lookahead already signal when a scheduled reservation approaches.
            target = device_id or (f"tags:{','.join(tags)}" if tags else "global")
            conn.execute(
                "INSERT INTO messages(device_id, sender, recipient, kind, body, created_at) VALUES (?, ?, 'all', ?, ?, ?)",
                (device_id or "global", requester, "alert",
                 f"Reserved [{mode}/{priority}] on {target} ({dur}s, {repeat_days} slots): {purpose}", now),
            )
            row = conn.execute("SELECT * FROM reservations WHERE id = ?", (first_id,)).fetchone()
            result = {"ok": True, "reservation": self._row_to_reservation(row)}
            if repeat_days > 1:
                result.update(series_id=first_id, reservation_ids=reservation_ids)
            return result

    def cancel_reservation(
        self, reservation_id: int, requester: str | None = None, series: bool = False,
    ) -> dict[str, Any]:
        with self._tx(write=True) as conn:
            now = time.time()
            self._expire_stale(conn, now)
            row = conn.execute("SELECT * FROM reservations WHERE id = ?", (reservation_id,)).fetchone()
            if not row:
                return {"ok": False, "reason": "not_found"}
            if requester and row["requester"] != requester:
                return {"ok": False, "reason": "not_owner", "owner": row["requester"]}
            if series:
                group = conn.execute(
                    "SELECT series_id FROM reservation_series WHERE reservation_id = ?", (reservation_id,)
                ).fetchone()
                if group:
                    cancelled = conn.execute(
                        """
                        UPDATE reservations SET status = 'cancelled', updated_at = ?
                        WHERE status = 'pending' AND id IN
                            (SELECT reservation_id FROM reservation_series WHERE series_id = ?)
                        """,
                        (now, group["series_id"]),
                    ).rowcount
                    return {"ok": True, "reservation_id": reservation_id, "cancelled": cancelled}
            if row["status"] not in ("pending", "claimed"):
                return {"ok": False, "reason": "already_closed", "status": row["status"]}
            conn.execute(
                "UPDATE reservations SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (now, reservation_id),
            )
            return {"ok": True, "reservation_id": reservation_id}

    def check_yield(
        self,
        device_ref: str,
        owner: str,
        lookahead_sec: int = 300,
    ) -> dict[str, Any]:
        """Check whether the current owner should yield the device after their current atomic step."""
        now = time.time()
        with self._tx(write=True) as conn:
            self._expire_stale(conn, now)
            dev = self._resolve_device_row(conn, device_ref)
            if not dev:
                return {"ok": False, "reason": "device_not_found", "should_yield": False}

            return self._yield_status(conn, dev, owner, now, lookahead_sec, self._ordered_pending_reservations(conn))

    def _yield_status(
        self, conn: sqlite3.Connection, dev: sqlite3.Row, owner: str, now: float,
        lookahead_sec: int, pending: list[sqlite3.Row],
    ) -> dict[str, Any]:
        waiting_res: list[dict[str, Any]] = []
        for res in pending:
            if res["requester"] == owner:
                continue
            if not self._reservation_matches_device(res, dev):
                continue
            if res["mode"] == "scheduled":
                if res["start_at"] is not None and res["start_at"] <= (now + lookahead_sec):
                    waiting_res.append(self._row_to_reservation(res))
            else:
                waiting_res.append(self._row_to_reservation(res))

        # Unacknowledged yield requests directed to this device or owner
        msgs = conn.execute(
            """
            SELECT * FROM messages
            WHERE kind = 'request_yield'
              AND sender != ?
              AND (device_id = ? OR device_id = 'global')
              AND (recipient = 'all' OR recipient = ?)
              AND created_at >= ?
            ORDER BY created_at DESC
            LIMIT 20
            """,
            (owner, dev["id"], owner, now - 1800),
        ).fetchall()
        unacked = [
            self._row_to_message(m)
            for m in msgs
            if owner not in _json_list(m["ack_by_json"])
        ]

        should_yield = bool(waiting_res or unacked)
        return {
            "ok": True,
            "device_id": dev["id"],
            "should_yield": should_yield,
            "waiting_reservations": waiting_res,
            "yield_requests": unacked,
        }

    def post_message(
        self,
        sender: str,
        body: str,
        device_ref: str = "global",
        recipient: str = "all",
        kind: str = "chat",
    ) -> dict[str, Any]:
        if kind not in VALID_MSG_KINDS:
            return {"ok": False, "reason": "invalid_kind", "valid": sorted(VALID_MSG_KINDS)}
        now = time.time()
        with self._tx(write=True) as conn:
            target_dev = "global"
            if device_ref and device_ref != "global":
                dev = self._resolve_device_row(conn, device_ref)
                target_dev = dev["id"] if dev else device_ref
            cur = conn.execute(
                """
                INSERT INTO messages(device_id, sender, recipient, kind, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (target_dev, sender, recipient or "all", kind, body, now),
            )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
            assert row is not None
            return {"ok": True, "message": self._row_to_message(row)}

    def ack_messages(self, agent: str, message_ids: list[int]) -> dict[str, Any]:
        if not message_ids:
            return {"ok": True, "updated": 0}
        with self._tx(write=True) as conn:
            updated = 0
            for mid in message_ids:
                row = conn.execute("SELECT id, ack_by_json FROM messages WHERE id = ?", (mid,)).fetchone()
                if not row:
                    continue
                acked = _json_list(row["ack_by_json"])
                if agent not in acked:
                    acked.append(agent)
                    conn.execute(
                        "UPDATE messages SET ack_by_json = ? WHERE id = ?",
                        (json.dumps(acked, ensure_ascii=False), mid),
                    )
                    updated += 1
            return {"ok": True, "updated": updated}

    def list_messages(
        self,
        device_ref: str | None = None,
        recipient: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            clauses: list[str] = []
            params: list[Any] = []
            if device_ref:
                dev = self._resolve_device_row(conn, device_ref)
                dev_id = dev["id"] if dev else device_ref
                clauses.append("(device_id = ? OR device_id = 'global')")
                params.append(dev_id)
            if recipient:
                clauses.append("(recipient = 'all' OR recipient = ?)")
                params.append(recipient)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, min(200, int(limit))))
            rows = conn.execute(
                f"SELECT * FROM messages {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def _ready_turns(
        self, conn: sqlite3.Connection, pending: list[sqlite3.Row], now: float,
    ) -> Iterator[tuple[sqlite3.Row, sqlite3.Row]]:
        idle = conn.execute(
            """
            SELECT d.* FROM devices d WHERE NOT EXISTS
                (SELECT 1 FROM leases l WHERE l.device_id = d.id AND l.status = 'active')
            ORDER BY d.id
            """
        )
        for device in idle:
            row = self._next_for_device(pending, device, now)
            if row is not None and (row["mode"] != "scheduled" or row["start_at"] <= now):
                yield device, row

    def get_inbox(self, agent: str, message_limit: int = 25) -> dict[str, Any]:
        """Return one agent's leases, reservation turns and unread messages."""
        if not isinstance(agent, str) or not agent.strip():
            raise ValueError("agent must be a nonempty string")
        limit = max(1, min(200, int(message_limit)))
        with self._tx(write=True) as conn:
            now = time.time()
            self._expire_stale(conn, now)
            pending = self._ordered_pending_reservations(conn)
            active = conn.execute(
                "SELECT * FROM leases WHERE status = 'active' AND owner = ? ORDER BY device_id", (agent,),
            ).fetchall()
            leases = []
            for row in active:
                device = self._resolve_device_row(conn, row["device_id"])
                assert device is not None
                status = self._yield_status(conn, device, agent, now, 300, pending)
                lease = self._row_to_lease(row)
                lease.pop("token")
                lease["should_yield"] = status["should_yield"]
                leases.append(lease)

            ready_devices: dict[int, list[str]] = {}
            for device, row in self._ready_turns(conn, pending, now):
                if row["requester"] == agent:
                    ready_devices.setdefault(row["id"], []).append(device["id"])
            ready, waiting = [], []
            for row in pending:
                if row["requester"] != agent:
                    continue
                reservation = self._row_to_reservation(row)
                if row["id"] in ready_devices:
                    ready.append({**reservation, "claimable_device_ids": ready_devices[row["id"]]})
                else:
                    waiting.append(reservation)

            unread = []
            for row in conn.execute(
                "SELECT * FROM messages WHERE recipient IN (?, 'all') ORDER BY id DESC", (agent,),
            ):
                if agent not in _json_list(row["ack_by_json"]):
                    unread.append(self._row_to_message(row))
                    if len(unread) == limit:
                        break
            return {
                "agent": agent,
                "timestamp": now,
                "active_leases": leases,
                "ready_reservations": ready,
                "waiting_reservations": waiting,
                "unread_messages": unread,
            }

    def maintenance_tick(self) -> None:
        """Expire stale state and record the first time a pending turn is claimable."""
        with self._tx(write=True) as conn:
            now = time.time()
            self._expire_stale(conn, now)
            pending = self._ordered_pending_reservations(conn)
            seen: set[int] = set()
            for device, row in self._ready_turns(conn, pending, now):
                res_id = row["id"]
                if res_id in seen:
                    continue
                seen.add(res_id)
                payload = {
                    "event": "reservation.ready", "reservation_id": res_id,
                    "requester": row["requester"], "device_id": device["id"],
                    "mode": row["mode"], "start_at": row["start_at"], "end_at": row["end_at"],
                }
                inserted = conn.execute(
                    "INSERT OR IGNORE INTO reservation_notifications(reservation_id, payload_json) VALUES (?, ?)",
                    (res_id, json.dumps(payload, ensure_ascii=False)),
                ).rowcount
                if inserted:
                    conn.execute(
                        """
                        INSERT INTO messages(device_id, sender, recipient, kind, body, created_at)
                        VALUES (?, 'system', ?, 'alert', ?, ?)
                        """,
                        (device["id"], row["requester"], f"Reservation #{res_id} is ready to claim.", now),
                    )

    def take_notification(self) -> tuple[dict[str, Any], int] | None:
        """Reserve a webhook delivery attempt across workers, with persisted backoff."""
        with self._tx(write=True) as conn:
            now = time.time()
            row = conn.execute(
                """
                SELECT n.* FROM reservation_notifications n JOIN reservations r ON r.id = n.reservation_id
                WHERE n.delivered_at IS NULL AND n.retry_at <= ?
                  AND r.status = 'pending' AND (r.end_at IS NULL OR r.end_at > ?)
                ORDER BY n.retry_at, n.reservation_id LIMIT 1
                """,
                (now, now),
            ).fetchone()
            if row is None:
                return None
            attempt = row["attempts"] + 1
            delay = min(300, 15 * 2 ** min(attempt - 1, 5))
            conn.execute(
                "UPDATE reservation_notifications SET retry_at = ?, attempts = ? WHERE reservation_id = ?",
                (now + delay, attempt, row["reservation_id"]),
            )
            return json.loads(row["payload_json"]), attempt

    def mark_notification_delivered(self, reservation_id: int, attempt: int) -> None:
        with self._tx(write=True) as conn:
            conn.execute(
                """
                UPDATE reservation_notifications SET delivered_at = ?
                WHERE reservation_id = ? AND attempts = ? AND delivered_at IS NULL
                """,
                (time.time(), reservation_id, attempt),
            )

    def get_board(self, message_limit: int = 25, usage_start: float | None = None) -> dict[str, Any]:
        """Return a complete snapshot of devices, active leases, reservations, and messages."""
        now = time.time()
        with self._tx(write=True) as conn:
            self._expire_stale(conn, now)
            devs = conn.execute("SELECT * FROM devices ORDER BY id ASC").fetchall()
            active_leases = conn.execute("SELECT * FROM leases WHERE status = 'active'").fetchall()
            lease_by_dev = {r["device_id"]: self._row_to_lease(r) for r in active_leases}

            res_rows = self._ordered_pending_reservations(conn)
            series = dict(conn.execute(
                """
                SELECT s.reservation_id, s.series_id FROM reservation_series s
                JOIN reservations r ON r.id = s.reservation_id WHERE r.status = 'pending'
                """
            ))
            reservations = [
                {**self._row_to_reservation(r), "series_id": series.get(r["id"])}
                for r in res_rows
            ]

            if usage_start is None or not now - 26 * 3600 <= usage_start <= now:
                usage_start = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            usage = conn.execute(
                """
                SELECT owner, SUM(MAX(0, MIN(COALESCE(released_at, expires_at), ?) - MAX(acquired_at, ?))) AS seconds
                FROM leases
                WHERE released_at > ? OR status = 'active'
                GROUP BY owner HAVING seconds > 0 ORDER BY seconds DESC, owner
                """,
                (now, usage_start, usage_start),
            ).fetchall()

            msg_rows = conn.execute(
                "SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                (max(1, min(200, int(message_limit))),),
            ).fetchall()

            window_start = now - 8 * 86400
            timeline_rows = conn.execute(
                """
                SELECT * FROM leases
                WHERE status = 'active' OR released_at >= ? OR acquired_at >= ?
                ORDER BY acquired_at ASC
                """,
                (window_start, window_start),
            ).fetchall()

            device_cards: list[dict[str, Any]] = []
            for d in devs:
                card = self._row_to_device(d)
                lease = lease_by_dev.get(d["id"])
                card["active_lease"] = lease
                card["state"] = "busy" if lease else "idle"
                card["upcoming_reservations"] = [
                    self._row_to_reservation(r)
                    for r in res_rows
                    if self._reservation_matches_device(r, d)
                ]
                last_handoff = conn.execute(
                    """
                    SELECT owner, handoff_note, released_at FROM leases
                    WHERE device_id = ? AND handoff_note != ''
                    ORDER BY id DESC LIMIT 1
                    """,
                    (d["id"],),
                ).fetchone()
                card["last_handoff"] = (
                    {
                        "owner": last_handoff["owner"],
                        "note": last_handoff["handoff_note"],
                        "at": last_handoff["released_at"],
                    }
                    if last_handoff
                    else None
                )
                device_cards.append(card)

            return {
                "timestamp": now,
                "devices": device_cards,
                "pending_reservations": reservations,
                "timeline_leases": [self._row_to_lease(r) for r in timeline_rows],
                "usage_today": {"start_at": usage_start, "by_agent": [dict(row) for row in usage]},
                "messages": [self._row_to_message(m) for m in msg_rows],
            }
