"""HTTP client for the original transport-only replay bench.

This lets the duty engine run as a separate access program against
``bench.py --listen`` without assuming that POST /commands changes the replay
log.  Command effects are correlated only through later uplink evidence.
"""

from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class ReplayClient:
    def __init__(self, base_url: str, timeout: float = 4.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _get_json(self, path: str) -> Any:
        with urlopen(self.base_url + path, timeout=self.timeout) as reply:
            return json.load(reply)

    def devices(self) -> dict[str, Any]:
        return self._get_json("/devices")

    def events(self, after: int = 0, limit: int = 100) -> dict[str, Any]:
        query = urlencode({"after": after, "limit": limit})
        return self._get_json(f"/events?{query}")

    def post_command(self, device: str, action: str, command_id: str, **fields: Any) -> dict[str, Any]:
        body = json.dumps({"device": device, "action": action, "id": command_id, **fields}).encode("utf-8")
        request = Request(
            self.base_url + "/commands",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=self.timeout) as reply:
            return json.load(reply)

    def sync_into(self, service: Any, max_pages: int = 1000) -> dict[str, Any]:
        """Pull all new events into a :class:`StationService`."""
        imported: list[dict[str, Any]] = []
        with service.lock:
            cursor = int(service.desk.get("cursor", 0))
            for _ in range(max_pages):
                page = self.events(after=cursor, limit=100)
                rows = page.get("events", [])
                for row in rows:
                    imported.append(service.ingest(row))
                new_cursor = int(page.get("cursor", cursor))
                if not rows or new_cursor == cursor:
                    cursor = new_cursor
                    break
                cursor = new_cursor
            return {"imported": len(imported), "cursor": service.desk["cursor"], "events": imported}

    def poll_forever(self, service: Any, interval_s: float = 1.0) -> None:
        while True:
            self.sync_into(service)
            time.sleep(interval_s)
