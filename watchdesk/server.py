"""Thread-safe local JSON/HTTP station for probes and duty officers."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .kernel import duty_snapshot, ingest_event, load_scene, new_desk
from .operations import (
    OperationError,
    plan_migration,
    record_alert_action,
    release_ready_commands,
)
from .simulator import ProbeFleet

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web" / "index.html"


class StationService:
    def __init__(
        self,
        devices: dict[str, Any],
        policy: dict[str, Any],
        scene_events: list[dict[str, Any]] | None = None,
        state_path: str | Path | None = None,
    ):
        self.devices = devices
        self.policy = policy
        self.state_path = Path(state_path) if state_path else None
        self.lock = threading.RLock()
        if self.state_path and self.state_path.exists():
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            self.desk = state["desk"]
            self.fleet = ProbeFleet(devices, policy)
            self.fleet.probes = state["fleet"]
        else:
            self.desk = new_desk(devices, policy)
            for event in scene_events or []:
                ingest_event(self.desk, event)
            self.fleet = ProbeFleet.from_evidence(devices, policy, self.desk["events"])
        if self.state_path:
            self.save()

    @classmethod
    def from_files(
        cls,
        root: str | Path | None = None,
        scene: str | Path | None = None,
        state_path: str | Path | None = None,
    ) -> "StationService":
        root = Path(root) if root else ROOT
        with (root / "devices.json").open(encoding="utf-8") as handle:
            devices = json.load(handle)
        with (root / "policy.json").open(encoding="utf-8") as handle:
            policy = json.load(handle)
        events = load_scene(scene or root / "observations.ndjson")
        return cls(devices, policy, events, state_path)

    def save(self) -> None:
        if not self.state_path:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "desk": self.desk,
            "fleet": self.fleet.probes,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.state_path)

    def snapshot(self, at: Any | None = None) -> dict[str, Any]:
        with self.lock:
            snapshot = duty_snapshot(self.desk, self._at(at))
            snapshot["simulator"] = self.fleet.status()
            return snapshot

    def _at(self, at: Any | None) -> int | float | None:
        if at is None or at == "":
            return None
        value = float(at)
        return int(value) if value.is_integer() else value

    def ingest(self, event: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            row = ingest_event(self.desk, event)
            self._auto_release()
            self.save()
            return row

    def create_migration(self, request: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            result = plan_migration(self.desk, request, self._at(request.get("at")))
            self.save()
            return result

    def release(self, order: str, body: dict[str, Any] | Any | None = None, at: Any | None = None) -> dict[str, Any]:
        with self.lock:
            if isinstance(body, dict):
                at_value = self._at(body.get("at", at))
                patrol = body.get("patrol")
                if isinstance(patrol, dict):
                    from .operations import record_patrol
                    record_patrol(
                        self.desk,
                        patrol.get("area") or body.get("area"),
                        at_value if at_value is not None else self.desk["clock"],
                        result=patrol.get("result", "completed"),
                        by=patrol.get("by", "值班员/巡看班组"),
                        valid_until=self._at(patrol.get("valid_until")),
                        valid_for_s=patrol.get("valid_for_s"),
                        note=patrol.get("note", ""),
                    )
            else:
                at_value = self._at(at if at is not None else body)
            result = release_ready_commands(self.desk, order, at_value)
            self.save()
            return result

    def record_patrol(self, body: dict[str, Any]) -> dict[str, Any]:
        from .operations import record_patrol
        with self.lock:
            at = self._at(body.get("at"))
            row = record_patrol(
                self.desk,
                body["area"],
                at if at is not None else self.desk["clock"],
                result=body.get("result", "completed"),
                by=body.get("by", "值班员/巡看班组"),
                valid_until=self._at(body.get("valid_until")),
                valid_for_s=body.get("valid_for_s"),
                note=body.get("note", ""),
            )
            self._auto_release()
            self.save()
            return row

    def alert_action(self, alert_id: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            at = self._at(body.get("at"))
            visible_ids = {a["id"] for a in duty_snapshot(self.desk, at)["alerts"]}
            if alert_id not in visible_ids:
                raise OperationError(f"未知或在该时间不可见的告警 {alert_id}")
            row = record_alert_action(
                self.desk,
                alert_id,
                body.get("action", "retain"),
                at if at is not None else self.desk["clock"],
                reason=body.get("reason", ""),
                by=body.get("by", "值班员"),
                basis=body.get("basis"),
                area=body.get("area"),
                patrol_result=body.get("patrol_result", "normal"),
                valid_until=self._at(body.get("valid_until")),
                valid_for_s=body.get("valid_for_s"),
            )
            self._auto_release(at)
            self.save()
            return row

    def create_command(self, body: dict[str, Any]) -> dict[str, Any]:
        from .operations import create_command

        with self.lock:
            command = create_command(
                self.desk,
                body["device"],
                body.get("action", "probe"),
                command_id=body.get("id"),
                at=self._at(body.get("at")),
                **{k: v for k, v in body.items() if k not in {"device", "action", "id", "at"}},
            )
            self.save()
            return command

    def advance_simulation(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        to = self._at(body.get("to"))
        if to is None:
            raise OperationError("sim/advance 需要 to 场站时间")
        created: list[dict[str, Any]] = []
        with self.lock:
            for _ in range(16):
                before = self.desk["cursor"]
                created.extend(self.fleet.advance(self.desk, to))
                self._auto_release(to)
                if self.desk["cursor"] == before:
                    break
            self.save()
            return created

    def _auto_release(self, at: Any | None = None) -> None:
        for order, migration in list(self.desk.get("migrations", {}).items()):
            if migration.get("auto_stagger", True) and migration.get("decision") in {
                "conditionally_approved", "held"
            }:
                try:
                    release_ready_commands(self.desk, order, at)
                except OperationError:
                    pass

    def link(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        with self.lock:
            at = self._at(body.get("at"))
            events = self.fleet.set_link(
                self.desk, body["device"], bool(body["up"]),
                at if at is not None else self.desk["clock"],
            )
            self._auto_release()
            self.save()
            return events

    def rejoin(self, body: dict[str, Any]) -> list[dict[str, Any]]:
        with self.lock:
            at = self._at(body.get("at"))
            events = self.fleet.rejoin(
                self.desk,
                body["device"],
                at if at is not None else self.desk["clock"],
                body.get("new_segment"),
            )
            self.save()
            return events

    def behavior(self, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            device = body["device"]
            options = {k: v for k, v in body.items() if k not in {"device", "at"}}
            self.fleet.set_behavior(device, **options)
            self.save()
            return self.fleet.status()[device]


def create_server(service: StationService, port: int = 0, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, status: int, payload: Any, content_type: str = "application/json; charset=utf-8"):
            if not isinstance(payload, (str, bytes)):
                data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
            elif isinstance(payload, str):
                data = payload.encode("utf-8")
            else:
                data = payload
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def _json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                raise OperationError("请求体为空或过大")
            try:
                body = json.loads(self.rfile.read(length))
            except json.JSONDecodeError as exc:
                raise OperationError(f"JSON 不合法：{exc}") from exc
            if not isinstance(body, dict):
                raise OperationError("请求体必须是 JSON 对象")
            return body

        def do_GET(self):
            url = urlsplit(self.path)
            path = url.path.rstrip("/") or "/"
            query = parse_qs(url.query)
            at = query.get("at", [None])[0]
            try:
                if path == "/api/health":
                    self._send(200, {"ok": True})
                elif path in {"/api/snapshot", "/api/status", "/state"}:
                    self._send(200, service.snapshot(at))
                elif path in {"/api/devices", "/devices"}:
                    self._send(200, service.devices)
                elif path == "/api/policy":
                    self._send(200, service.policy)
                elif path == "/api/commands":
                    self._send(200, service.desk["commands"])
                elif path in {"/api/migrations", "/migrations"}:
                    self._send(200, service.snapshot(at)["migrations"])
                elif path in {"/api/alerts", "/alerts"}:
                    self._send(200, service.snapshot(at)["alerts"])
                elif path in {"/api/coverage", "/coverage"}:
                    from .kernel import coverage_timeline
                    area = query.get("area", [None])[0]
                    if area and area not in service.policy.get("areas", {}):
                        self._send(404, {"error": f"未知片区 {area}"})
                        return
                    start = query.get("start", [None])[0]
                    with service.lock:
                        self._send(200, coverage_timeline(
                            service.desk,
                            service._at(at),
                            area=area,
                            start=service._at(start),
                        ))
                elif path in {"/api/gaps", "/gaps"}:
                    snap = service.snapshot(at)
                    gaps = snap["gaps"]
                    area = query.get("area", [None])[0]
                    device = query.get("device", [None])[0]
                    open_only = query.get("open", ["0"])[0] in {"1", "true", "yes"}
                    if area:
                        from .kernel import sampling_gaps
                        with service.lock:
                            gaps = sampling_gaps(service.desk, service._at(at), area=area)
                    if device:
                        gaps = [g for g in gaps if g["device"] == device]
                    if open_only:
                        gaps = [g for g in gaps if g.get("open")]
                    self._send(200, gaps)
                elif path in {"/api/issues", "/issues"}:
                    self._send(200, service.snapshot(at)["issues"])
                elif path == "/api/sim/status":
                    with service.lock:
                        self._send(200, service.fleet.status())
                elif path == "/events":
                    try:
                        after = int(query.get("after", ["0"])[0])
                        limit = int(query.get("limit", ["16"])[0])
                        if after < 0 or not 1 <= limit <= 100:
                            raise ValueError
                    except ValueError:
                        self._send(400, {"error": "游标或数量超出范围"})
                        return
                    with service.lock:
                        page = service.desk["events"][after:after + limit]
                        cursor = page[-1]["seq"] if page else after
                    self._send(200, {"events": page, "cursor": cursor})
                elif path == "/api/events":
                    after = int(query.get("after", ["0"])[0])
                    limit = min(int(query.get("limit", ["100"])[0]), 500)
                    if after < 0 or limit < 1:
                        raise ValueError("bad cursor")
                    with service.lock:
                        events = [e for e in service.desk["events"] if e["seq"] > after][:limit]
                        cursor = events[-1]["seq"] if events else after
                    self._send(200, {"events": events, "cursor": cursor})
                elif path == "/":
                    if WEB.exists():
                        self._send(200, WEB.read_text(encoding="utf-8"), "text/html; charset=utf-8")
                    else:
                        self._send(200, {"service": "watchdesk", "docs": "/api/snapshot"})
                else:
                    self._send(404, {"error": "路径不存在"})
            except Exception as exc:  # noqa: BLE001 - local JSON API boundary
                self._send(400, {"error": str(exc)})

        def do_POST(self):
            url = urlsplit(self.path)
            path = url.path.rstrip("/")
            try:
                body = self._json_body()
                if path in {"/api/events", "/api/observations", "/api/telemetry"}:
                    row = service.ingest(body)
                    self._send(201, row)
                elif path == "/commands":
                    # Preserve the original replay-channel contract exactly.
                    device = body.get("device")
                    request_id = body.get("id")
                    action = body.get("action")
                    if (
                        device not in service.devices
                        or not isinstance(request_id, str)
                        or not request_id
                        or not isinstance(action, str)
                        or not action
                    ):
                        self._send(400, {"error": "消息没有合法设备或请求标识"})
                        return
                    self._send(202, {"id": request_id, "device": device, "receipt": "transport-only"})
                elif path == "/api/commands":
                    self._send(201, service.create_command(body))
                elif path in {"/api/migrations", "/api/proposals"}:
                    try:
                        self._send(201, service.create_migration(body))
                    except OperationError as exc:
                        self._send(200, {"decision": "rejected", "ok": False, "error": str(exc)})
                elif path.endswith("/release") and path.startswith("/api/migrations/"):
                    order = path.split("/")[3]
                    self._send(200, service.release(order, body))
                elif path.startswith("/api/alerts/") and path.endswith("/actions"):
                    alert_id = path.split("/")[3]
                    self._send(200, service.alert_action(alert_id, body))
                elif path == "/api/patrols":
                    self._send(201, service.record_patrol(body))
                elif path == "/api/sim/advance":
                    events = service.advance_simulation(body)
                    self._send(200, {"created": len(events), "events": events})
                elif path == "/api/sim/link":
                    self._send(200, {"events": service.link(body)})
                elif path == "/api/sim/rejoin":
                    self._send(200, {"events": service.rejoin(body)})
                elif path == "/api/sim/behavior":
                    self._send(200, service.behavior(body))
                else:
                    self._send(404, {"error": "路径不存在"})
            except OperationError as exc:
                self._send(400, {"error": str(exc)})
            except (KeyError, TypeError, ValueError) as exc:
                self._send(400, {"error": f"请求不合法：{exc}"})
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": repr(exc)})

        def log_message(self, fmt, *args):
            pass

    return ThreadingHTTPServer((host, port), Handler)
