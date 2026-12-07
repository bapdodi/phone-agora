"""Reservation maintenance and optional delivery to an operator-configured webhook."""

from __future__ import annotations

import json
import logging
from threading import Event
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .store import AgoraStore


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class ReservationWorker:
    def __init__(self, store: AgoraStore, webhook: str | None = None, token: str | None = None) -> None:
        self.store = store
        self.webhook = webhook
        self.token = token
        self.opener = build_opener(NoRedirect())
        if webhook:
            url = urlsplit(webhook)
            if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password:
                raise ValueError("ready webhook must be an HTTP(S) URL without embedded credentials")

    def tick(self) -> None:
        self.store.maintenance_tick()
        if not self.webhook:
            return
        delivery = self.store.take_notification()
        if delivery is None:
            return
        payload, attempt = delivery
        reservation_id = payload["reservation_id"]
        headers = {
            "Content-Type": "application/json",
            "Idempotency-Key": f"phone-agora-reservation-{reservation_id}",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = Request(self.webhook, json.dumps(payload).encode(), headers, method="POST")
        try:
            with self.opener.open(request, timeout=5):
                pass
        except (URLError, OSError):
            logging.warning("Ready webhook failed for reservation #%s (attempt %s)", reservation_id, attempt)
        else:
            self.store.mark_notification_delivered(reservation_id, attempt)

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                self.tick()
            except Exception:
                logging.exception("Reservation maintenance failed")
            if stop.wait(2):
                break
