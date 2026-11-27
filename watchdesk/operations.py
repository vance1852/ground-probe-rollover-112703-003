"""Operator operations: commands, conditional migration approval and actions."""

from __future__ import annotations

import re
from typing import Any

from .kernel import WAKE_SECONDS, duty_snapshot, ingest_event, migration_views


class OperationError(ValueError):
    pass


def next_order_id(desk: dict[str, Any]) -> str:
    numbers = [
        int(match.group(1))
        for order_id in desk.get("migrations", {})
        if (match := re.fullmatch(r"R(\d+)", str(order_id)))
    ]
    return f"R{max(numbers, default=0) + 1}"


def create_command(
    desk: dict[str, Any],
    device: str,
    action: str,
    command_id: str | None = None,
    at: int | float | None = None,
    **fields: Any,
) -> dict[str, Any]:
    if device not in desk["devices"]:
        raise OperationError(f"未知设备 {device}")
    if desk["devices"][device].get("kind") == "watch":
        raise OperationError("值班台不是探头，不能接收下行配置")
    if not action or not isinstance(action, str):
        raise OperationError("动作不能为空")
    desk["counters"]["command"] += 1
    cid = command_id or f"CMD-{desk['counters']['command']}"
    if cid in desk["commands"]:
        raise OperationError(f"命令标识 {cid} 已使用")
    now = desk["clock"] if at is None else at
    window = fields.pop("window", None)
    command = {
        "id": cid,
        "device": device,
        "action": action,
        "at": now,
        "created_at": now,
        "window": window,
        "status": "scheduled" if window and window[0] > now else ("active" if window and window[0] <= now < window[1] else "accepted"),
        "dispatch_allowed": fields.pop("dispatch_allowed", True),
        "receipt": "stateful-local",
        **fields,
    }
    desk["commands"][cid] = command
    return command


def _normalise_window(
    desk: dict[str, Any],
    device: str,
    raw_start: Any | None,
    raw_window: Any | None,
    earliest_at: int | float | None,
    strict_windows: bool,
) -> tuple[list[int | float] | None, list[str]]:
    info = desk["devices"].get(device, {})
    known_starts = list(info.get("wakes", []))
    warnings: list[str] = []

    start = raw_start
    through = None
    if isinstance(raw_window, dict):
        start = raw_window.get("start", start)
        through = raw_window.get("through")
    elif isinstance(raw_window, (list, tuple)) and len(raw_window) == 2:
        start, through = raw_window

    if start is None and earliest_at is not None:
        future = [w for w in known_starts if w + WAKE_SECONDS > earliest_at]
        if future:
            start = min(future)
        else:
            start = earliest_at
            warnings.append("registry_has_no_future_wake")

    if start is None:
        future = [w for w in known_starts if w + WAKE_SECONDS > desk["clock"]]
        if future:
            start = min(future)

    if start is None:
        return None, ["未指定接收窗口，且设备表中没有可用 wake"]

    start = int(start)
    end = int(through) if through is not None else start + WAKE_SECONDS
    if end - start != WAKE_SECONDS:
        raise OperationError(f"{device} 的接收窗必须为 {WAKE_SECONDS} 秒，端点左闭右开")
    if strict_windows and start not in known_starts:
        raise OperationError(f"{start} 不是 {device} 已登记的 wake 起点")
    if start not in known_starts:
        warnings.append("custom_window_not_in_registry")
    return [start, end], warnings


def plan_migration(
    desk: dict[str, Any],
    request: dict[str, Any],
    at: int | float | None = None,
) -> dict[str, Any]:
    """Validate and conditionally approve a batch version/sample-period change.

    The returned plan is persisted.  Held devices still receive a command
    record, but ``dispatch_allowed`` is false until their named evidence gate
    is satisfied.
    """
    if at is None:
        at = request.get("at", desk["clock"])
    at = int(at)
    area_name = request.get("area")
    common_profile = request.get("profile")
    targets: dict[str, str] = dict(request.get("targets") or {})
    devices = request.get("devices")
    if common_profile and devices:
        for device in devices:
            targets[device] = common_profile
    elif common_profile and area_name and not targets:
        targets = {d: common_profile for d in desk["policy"]["areas"].get(area_name, {}).get("equivalents", [])}

    if not targets:
        raise OperationError("必须通过 area+profile、devices+profile 或 targets 指定换版探头")

    if area_name:
        area = desk["policy"].get("areas", {}).get(area_name)
        if not area:
            raise OperationError(f"未知片区 {area_name}")
        allowed = set(area.get("equivalents", []))
        for device in targets:
            if device not in allowed:
                raise OperationError(
                    f"{device} 不在 {area_name} 的等效替代清单 {sorted(allowed)}；临时/局部覆盖不能算作该片区等效探头"
                )

    for device, rev in targets.items():
        if device not in desk["devices"]:
            raise OperationError(f"未知设备 {device}")
        if rev not in desk["policy"].get("profiles", {}):
            raise OperationError(f"未知配置版本 {rev}")

    order = request.get("order") or next_order_id(desk)
    if order in desk["migrations"] and desk["migrations"][order].get("origin") == "proposal":
        # Operators are acting on an already proposed order such as R7.
        migration = desk["migrations"][order]
        if migration.get("targets") != targets:
            raise OperationError(f"既有建议单 {order} 的 targets 与本次选择不一致")
    elif order in desk["migrations"]:
        raise OperationError(f"换版单号 {order} 已存在")
    else:
        migration = {
            "id": order,
            "origin": "operator",
            "created_at": at,
            "targets": targets,
            "commands": [],
            "decision": "planning",
            "area": area_name,
            "auto_stagger": bool(request.get("auto_stagger", True)),
        }
        desk["migrations"][order] = migration

    strict = bool(request.get("strict_windows", False))
    earliest = request.get("earliest_at", at)
    raw_windows = request.get("windows", {})
    device_plans: list[dict[str, Any]] = []
    for device, rev in targets.items():
        raw_spec = raw_windows.get(device) if isinstance(raw_windows, dict) else None
        if isinstance(raw_spec, dict):
            start = raw_spec.get("start", request.get("wake_at"))
            win = raw_spec
        elif isinstance(raw_spec, (list, tuple)):
            start = None
            win = raw_spec
        elif raw_spec is not None:
            start = raw_spec
            win = None
        else:
            start = request.get("wake_at")
            win = request.get("window") if request.get("window_device") in (None, device) else None
        window, warnings = _normalise_window(desk, device, start, win, earliest, strict)
        if window[1] <= at:
            raise OperationError(f"{device} 选择的接收窗 {window} 已结束，不能在当前时间 {at} 下发")
        device_plans.append({
            "device": device,
            "target": rev,
            "window": window,
            "warnings": warnings,
            "decision": "go",
            "hold_reasons": [],
            "gate": None,
        })

    coverage = {a["area"]: a for a in duty_snapshot(desk, at)["areas"]}
    affected_areas = {area_name} if area_name else set()
    for device in targets:
        affected_areas.update(desk["devices"][device].get("area", []))

    # A broken duty interval cannot be repaired by assuming a remote switch
    # worked; a human must look unless a fresh observation restores coverage.
    for area in affected_areas:
        view = coverage.get(area)
        if view and not view["protected"]:
            for plan in device_plans:
                if area in desk["devices"][plan["device"]].get("area", []) or plan["device"] in view["equivalents"]:
                    plan["decision"] = "hold"
                    plan["hold_reasons"].append("area_currently_outside_max_gap")
                    plan["gate"] = {
                        "require": "fresh_valid_observation_or_completed_patrol",
                        "area": area,
                        "message": f"{area} 当前已超过最长无有效观测时长；先取得新有效观测或完成人工巡看",
                    }

    # Stagger members that are contractually equivalent.  The first selected
    # window may go; later devices wait for concrete evidence from that peer.
    for area in affected_areas:
        area_policy = desk["policy"].get("areas", {}).get(area)
        if not area_policy:
            continue
        equivalents = area_policy.get("equivalents", [])
        targeted_here = [p for p in device_plans if p["device"] in equivalents]
        if len(equivalents) >= 2 and len(targeted_here) >= 2:
            targeted_here.sort(key=lambda p: p["window"][0])
            previous = targeted_here[0]
            for plan in targeted_here[1:]:
                overlap = max(previous["window"][0], plan["window"][0]) < min(previous["window"][1], plan["window"][1])
                if overlap:
                    plan["hold_reasons"].append("overlapping_switch_windows")
                plan["decision"] = "conditional" if previous["decision"] == "go" else "hold"
                plan["gate"] = {
                    "wait_for": previous["device"],
                    "require": request.get("gate", "complete"),
                    "message": (
                        f"暂缓 {plan['device']}：按交错顺序等待 {previous['device']} 收到 {previous['target']}、"
                        "readback 证明生效并回报换版后有效遥测，避免等效探头同时处于口径未证实状态"
                    ),
                }
                previous = plan

    # If two windows overlap even across area grouping, call out the risk.
    ordered = sorted(device_plans, key=lambda p: p["window"][0])
    for left, right in zip(ordered, ordered[1:]):
        if max(left["window"][0], right["window"][0]) < min(left["window"][1], right["window"][1]):
            if "overlapping_switch_windows" not in right["hold_reasons"]:
                right["hold_reasons"].append("overlapping_switch_windows")
            if right["decision"] == "go":
                right["decision"] = "conditional"
                right["gate"] = {
                    "wait_for": left["device"],
                    "require": "reported",
                    "message": f"{left['device']} 与 {right['device']} 接收窗重叠；在确认前者生效前暂缓后者",
                }

    go_count = sum(p["decision"] == "go" for p in device_plans)
    if go_count == len(device_plans):
        decision = "approved"
    elif go_count:
        decision = "conditionally_approved"
    else:
        decision = "held"

    migration.update({
        "area": area_name,
        "decision": decision,
        "planned_at": at,
        "device_plans": device_plans,
        "request": request,
    })

    profile_payload_cache = {}
    for plan in device_plans:
        rev = plan["target"]
        profile = desk["policy"]["profiles"][rev]
        profile_payload_cache[rev] = {
            "rev": rev,
            "threshold": profile["threshold"],
            "sample_s": profile["sample_s"],
            "mode": profile["mode"],
            **({"count": profile["count"]} if "count" in profile else {}),
            **({"duration_s": profile["duration_s"]} if "duration_s" in profile else {}),
        }
        allowed = plan["decision"] == "go"
        command = create_command(
            desk,
            plan["device"],
            "configure",
            command_id=request.get("command_ids", {}).get(plan["device"]) if isinstance(request.get("command_ids"), dict) else None,
            at=at,
            order=order,
            profile=rev,
            config=profile_payload_cache[rev],
            window=plan["window"],
            dispatch_allowed=allowed,
            gate=plan.get("gate"),
            warnings=plan.get("warnings", []),
        )
        if command["id"] not in migration["commands"]:
            migration["commands"].append(command["id"])
        plan["command_id"] = command["id"]

    return {
        "order": order,
        "decision": decision,
        "at": at,
        "area": area_name,
        "devices": device_plans,
        "migration": migration_views(desk, at),
    }


def record_patrol(
    desk: dict[str, Any],
    area: str,
    at: int | float | None = None,
    result: str = "completed",
    by: str = "值班员/巡看班组",
    valid_until: int | float | None = None,
    valid_for_s: int | float | None = None,
    note: str = "",
) -> dict[str, Any]:
    if area not in desk["policy"].get("areas", {}):
        raise OperationError(f"未知片区 {area}")
    at = desk["clock"] if at is None else at
    if valid_until is None:
        duration = valid_for_s
        if duration is None:
            duration = desk["policy"]["areas"][area].get("patrol_valid_s", desk["policy"]["areas"][area]["max_gap"])
        valid_until = at + duration
    return ingest_event(desk, {
        "kind": "patrol_completed",
        "device": "desk",
        "at": at,
        "area": area,
        "result": result,
        "by": by,
        "note": note,
        "valid_until": valid_until,
    })


def release_ready_commands(
    desk: dict[str, Any], order: str, at: int | float | None = None
) -> dict[str, Any]:
    if order not in desk["migrations"]:
        raise OperationError(f"未知换版单 {order}")
    if at is None:
        at = desk["clock"]
    view = next((m for m in migration_views(desk, at) if m["id"] == order), None)
    device_states = {d["device"]: d for d in (view or {}).get("devices", [])}
    migration = desk["migrations"][order]
    released = []
    still_waiting = []

    area_views = {a["area"]: a for a in duty_snapshot(desk, at)["areas"]}
    for command_id in migration.get("commands", []):
        command = desk["commands"][command_id]
        gate = command.get("gate") or {}
        if command.get("dispatch_allowed"):
            continue
        can_release = False
        if gate.get("wait_for"):
            evidence = device_states.get(gate["wait_for"], {})
            required = gate.get("require", "complete")
            if required == "complete":
                can_release = evidence.get("state") == "complete"
            elif required == "reported":
                can_release = evidence.get("report_seq") is not None
            else:
                can_release = evidence.get("state") == required
        elif gate.get("area"):
            area = area_views.get(gate["area"], {})
            patrol_ok = any(
                e.get("kind") == "patrol_completed"
                and e.get("area") == gate["area"]
                and e.get("at", 0) <= at
                and e.get("valid_until", e.get("at", 0)) >= at
                for e in desk.get("events", [])
            )
            can_release = bool(area.get("protected") or patrol_ok)
            if not can_release:
                gate = {**gate, "waiting_for_evidence": "fresh sample or valid patrol_completed"}
        if can_release:
            command["dispatch_allowed"] = True
            command["status"] = "scheduled" if command.get("window", [at, at + 6])[0] > at else "active"
            command["released_at"] = at
            command.pop("gate", None)
            released.append(command_id)
        elif gate:
            still_waiting.append({"command": command_id, "gate": gate})
    if released and migration.get("decision") == "held":
        migration["decision"] = "conditionally_approved"
    return {"order": order, "released": released, "still_waiting": still_waiting}


def record_alert_action(
    desk: dict[str, Any],
    alert_id: str,
    action: str,
    at: int | float | None = None,
    reason: str = "",
    by: str = "值班员",
    basis: Any = None,
    area: str | None = None,
    patrol_result: str = "normal",
    valid_until: int | float | None = None,
    valid_for_s: int | float | None = None,
) -> dict[str, Any]:
    at = desk["clock"] if at is None else at
    event = {
        "kind": "alert_action",
        "id": alert_id,
        "action": action,
        "at": at,
        "reason": reason,
        "by": by,
        "basis": basis,
    }
    row = ingest_event(desk, event)
    desk.setdefault("alert_overrides", {}).setdefault(alert_id, {"actions": []})
    desk["alert_overrides"][alert_id]["actions"].append(row)
    patrol_row = None
    if action in {"patrol_complete", "complete_patrol", "patrol_done", "resolve_patrol"}:
        target_area = area or desk.get("alerts", {}).get(alert_id, {}).get("area")
        if target_area:
            patrol_row = record_patrol(
                desk, target_area, at, result=patrol_result, by=by,
                valid_until=valid_until, valid_for_s=valid_for_s, note=reason,
            )
            row["patrol_event_seq"] = patrol_row["seq"]
    return row
