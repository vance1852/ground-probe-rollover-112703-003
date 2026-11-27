"""Evidence ledger and duty-state engine for low-power water probes.

The module is intentionally standard-library only and independent of HTTP so
that scenarios can be replayed and asserted against directly.
"""

from __future__ import annotations

import copy
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable

WAKE_SECONDS = 6
REQUIRED_PROFILE_FIELDS = ("code", "sample_s", "threshold", "mode")
CONFIG_FIELD_ALIASES = {
    "threshold": "threshold",
    "sample_s": "sample_s",
    "sample_period": "sample_s",
    "mode": "mode",
    "count": "count",
    "duration_s": "duration_s",
}


def load_json(path: str | Path) -> Any:
    with Path(path).open(encoding="utf-8") as handle:
        return json_load(handle)


def json_load(handle) -> Any:
    import json

    return json.load(handle)


def load_scene(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load and validate the line-oriented event replay."""
    import json

    path = Path(path) if path else Path(__file__).resolve().parent.parent / "observations.ndjson"
    rows: list[dict[str, Any]] = []
    with path.open(encoding="utf-8") as source:
        for line in source:
            if line.strip():
                rows.append(json.loads(line))
    if [row.get("seq") for row in rows] != list(range(1, len(rows) + 1)):
        raise ValueError("观测序号须从 1 连续")
    if any(not row.get("device") or not row.get("kind") for row in rows):
        raise ValueError("观测须有设备和事件类型")
    return rows


def new_desk(devices: dict[str, Any], policy: dict[str, Any]) -> dict[str, Any]:
    return {
        "devices": copy.deepcopy(devices),
        "policy": copy.deepcopy(policy),
        "events": [],
        "cursor": 0,
        "clock": 0,
        "alerts": {},
        "commands": {},
        "migrations": {},
        "manual_actions": [],
        "counters": {"command": 0, "migration": 0, "issue": 0},
    }


def ingest_event(desk: dict[str, Any], event: dict[str, Any]) -> dict[str, Any]:
    """Append one event and update minimal durable indexes.

    Analysis is recomputed from the event log, allowing a late readback to
    reinterpret older buffered samples without mutating raw evidence.
    """
    row = copy.deepcopy(event)
    if "seq" not in row:
        desk["cursor"] += 1
        row["seq"] = desk["cursor"]
    else:
        seq = int(row["seq"])
        if seq <= desk["cursor"] and any(e["seq"] == seq for e in desk["events"]):
            raise ValueError(f"事件序号 {seq} 已存在")
        desk["cursor"] = max(desk["cursor"], seq)

    desk["events"].append(row)
    desk["events"].sort(key=lambda e: e["seq"])

    event_time = _knowledge_time(row)
    desk["clock"] = max(desk["clock"], _event_clock(row))

    kind = row.get("kind")
    if kind == "open_alert":
        alert_id = row["id"]
        desk["alerts"][alert_id] = {
            "id": alert_id,
            "lifecycle": row.get("lifecycle", "open"),
            "opened_at": row.get("at", 0),
            "event_seq": row["seq"],
            "area": row.get("area"),
            "claimed_from": row.get("claimed_from"),
            "type": row.get("type"),
            "source": row.get("source"),
            "profile": row.get("profile"),
            "raw": {k: v for k, v in row.items() if k not in ("seq", "kind", "device")},
            "actions": [],
        }
    elif kind in {"alert_action", "close_alert"}:
        alert_id = row.get("id") or row.get("alert")
        if alert_id in desk["alerts"]:
            action = {
                "action": row.get("action", kind),
                "at": row.get("at", event_time),
                "by": row.get("by", "值班员"),
                "reason": row.get("reason", ""),
                "basis": row.get("basis"),
                "seq": row["seq"],
            }
            desk["alerts"][alert_id]["actions"].append(action)
            if action["action"] in {"close", "closed", "resolve"}:
                desk["alerts"][alert_id]["lifecycle"] = "manually_closed"
            elif action["action"] in {"patrol_start", "patrol"}:
                desk["alerts"][alert_id]["lifecycle"] = "patrol"
            elif action["action"] == "retain":
                desk["alerts"][alert_id]["lifecycle"] = "open"
    elif kind == "propose":
        order = row["order"]
        desk["migrations"][order] = {
            "id": order,
            "origin": "proposal",
            "created_at": row.get("at", 0),
            "targets": row.get("targets", {}),
            "raw": row,
            "commands": [],
            "decision": row.get("decision", "proposed"),
        }
    return row


def _event_clock(event: dict[str, Any]) -> int | float:
    times = [event.get("at", 0) or 0]
    if event.get("arrived") is not None:
        times.append(event["arrived"])
    if event.get("ingested_at") is not None:
        times.append(event["ingested_at"])
    return max(times)


def _knowledge_time(event: dict[str, Any]) -> int | float:
    if event.get("arrived") is not None:
        return event["arrived"]
    return event.get("at", event.get("ingested_at", 0))


def visible_events(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    return [e for e in desk["events"] if _knowledge_time(e) <= at]


def probe_devices(desk: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        device_id: info
        for device_id, info in desk["devices"].items()
        if info.get("kind") != "watch"
    }


def code_map(policy: dict[str, Any]) -> dict[Any, list[str]]:
    result: dict[Any, list[str]] = defaultdict(list)
    for name, profile in policy.get("profiles", {}).items():
        result[profile.get("code")].append(name)
    return dict(result)


def _threshold_view(value: Any, profile_name: str | None, policy: dict[str, Any]) -> dict[str, Any]:
    if profile_name is None or not isinstance(value, (int, float)):
        return {"profile": profile_name, "over": None}
    profile = policy["profiles"][profile_name]
    return {
        "profile": profile_name,
        "threshold": profile["threshold"],
        "over": value > profile["threshold"],
        "mode": profile["mode"],
    }


def interpret_sample(
    sample: dict[str, Any],
    reports: list[dict[str, Any]],
    policy: dict[str, Any],
) -> dict[str, Any]:
    """Resolve the unique caliber of one sample.

    A readback boundary is keyed by boot segment and ``after_sample``.  It is
    stronger than a colliding short code; staged commands are deliberately
    never used here as proof of effectiveness.
    """
    profiles = policy.get("profiles", {})
    codes = code_map(policy)
    segment = sample.get("segment")
    sid = sample.get("sample_id")
    value = sample.get("water_mm")
    problems: list[dict[str, str]] = []

    segment_reports = [
        r
        for r in reports
        if r.get("kind") == "reported"
        and r.get("segment") == segment
        and isinstance(r.get("after_sample"), int)
    ]
    boundary: dict[str, Any] | None = None
    boundary_conflict = None
    if isinstance(sid, int):
        eligible = [r for r in segment_reports if r["after_sample"] < sid]
        if eligible:
            max_after = max(r["after_sample"] for r in eligible)
            level = [r for r in eligible if r["after_sample"] == max_after]
            revs = {r.get("rev") for r in level}
            if len(revs) == 1:
                boundary = max(level, key=lambda r: r.get("seq", 0))
            else:
                boundary_conflict = {
                    "code": "conflicting_reported_boundaries",
                    "message": f"段 {segment} 在 after_sample={max_after} 有互相冲突的生效版本",
                    "seqs": [r.get("seq") for r in level],
                    "revs": sorted(str(x) for x in revs),
                }
                problems.append(boundary_conflict)

    latest_boundary = max(segment_reports, key=lambda r: r.get("after_sample", -1), default=None)
    profile_name = boundary.get("rev") if boundary else None
    basis: list[str] = ["reported_boundary"] if boundary else []
    status = "confirmed"
    candidates: list[dict[str, Any]] = []

    if boundary and profile_name not in profiles:
        problems.append({
            "code": "unknown_reported_rev",
            "message": f"生效摘要报告了政策中不存在的版本 {profile_name}",
        })
        status = "conflict"

    declared = sample.get("rev")
    if declared is not None:
        if declared not in profiles:
            problems.append({"code": "unknown_declared_rev", "message": f"采样声明了未知版本 {declared}"})
            status = "conflict"
        elif profile_name and declared != profile_name:
            problems.append({
                "code": "rev_conflict",
                "message": f"采样声明 {declared}，但只读生效界限为 {profile_name}",
            })
            status = "conflict"
        elif not profile_name:
            profile_name = declared
            basis.append("device_declared_rev")

    short_code = sample.get("code")
    code_candidates = codes.get(short_code, []) if short_code is not None else []
    if short_code is not None:
        if profile_name:
            expected_code = profiles.get(profile_name, {}).get("code")
            if expected_code is not None and short_code != expected_code:
                problems.append({
                    "code": "short_code_conflict",
                    "message": f"短码 {short_code} 与生效版本 {profile_name} 的短码 {expected_code} 不一致",
                })
                status = "conflict"
            else:
                basis.append("short_code_matches_effective")
        elif len(code_candidates) == 1:
            profile_name = code_candidates[0]
            basis.append("unique_short_code")
        elif len(code_candidates) > 1:
            candidates = [_threshold_view(value, name, policy) for name in code_candidates]
            status = "ambiguous"
            problems.append({
                "code": "colliding_short_code",
                "message": f"短码 {short_code} 同时对应 {', '.join(code_candidates)}，且缺少唯一生效界限",
            })
        else:
            problems.append({"code": "unknown_short_code", "message": f"短码 {short_code} 不在配置表中"})
            status = "missing"

    if not profile_name and status == "confirmed":
        status = "missing"
        problems.append({"code": "caliber_missing", "message": "没有完整版本、唯一短码或生效摘要可确定口径"})

    if status == "conflict":
        # Preserve every plausible threshold result so older evidence can still
        # answer robust yes/no questions even while the official caliber is held.
        plausible = []
        for name in [boundary.get("rev") if boundary else None, declared, *code_candidates]:
            if name and name in profiles and name not in {x.get("profile") for x in plausible}:
                plausible.append(_threshold_view(value, name, policy))
        candidates = plausible
    elif status == "ambiguous" and not candidates:
        candidates = [_threshold_view(value, name, policy) for name in code_candidates]

    over_results = [c.get("over") for c in candidates if c.get("over") is not None]
    robust = None
    if over_results and all(x is True for x in over_results):
        robust = "over_all_calibers"
    elif over_results and all(x is False for x in over_results):
        robust = "under_all_calibers"

    late = sample.get("arrived") is not None and sample.get("arrived") > sample.get("at", 0)
    buffered_old = bool(
        late
        and latest_boundary
        and isinstance(sid, int)
        and sid <= latest_boundary.get("after_sample", -1)
    )

    usable = status == "confirmed" and profile_name in profiles and isinstance(value, (int, float))
    return {
        "status": status,
        "usable": usable,
        "profile": profile_name if profile_name in profiles else None,
        "basis": basis,
        "candidates": candidates,
        "robust_fact": robust,
        "problems": problems,
        "late_arrival": late,
        "buffered_old": buffered_old,
        "boundary_seq": boundary.get("seq") if boundary else None,
    }


def analyzed_samples(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    events = visible_events(desk, at)
    reports = [e for e in events if e.get("kind") == "reported"]
    result: list[dict[str, Any]] = []
    for event in events:
        if event.get("kind") != "sample":
            continue
        interpretation = interpret_sample(event, reports, desk["policy"])
        item = copy.deepcopy(event)
        item["knowledge_at"] = _knowledge_time(event)
        item["interpretation"] = interpretation
        result.append(item)
    result.sort(key=lambda s: (s.get("at", 0), s.get("seq", 0)))
    return result


def _link_state(desk: dict[str, Any], device: str, at: int | float) -> bool:
    up = True
    for event in visible_events(desk, at):
        if event.get("kind") == "link" and event.get("device") == device and event.get("at", 0) <= at:
            up = bool(event.get("up"))
    return up


def _wake_view(desk: dict[str, Any], device: str, at: int | float) -> dict[str, Any] | None:
    dev = desk["devices"].get(device, {})
    for start in dev.get("wakes", []):
        if start <= at < start + WAKE_SECONDS:
            return {"start": start, "through": start + WAKE_SECONDS, "active": True}
    future = [start for start in dev.get("wakes", []) if start + WAKE_SECONDS > at]
    if future:
        start = min(future)
        return {"start": start, "through": start + WAKE_SECONDS, "active": start <= at}
    return None


def current_report(
    desk: dict[str, Any], device: str, at: int | float
) -> dict[str, Any] | None:
    reports = [
        e
        for e in visible_events(desk, at)
        if e.get("kind") == "reported"
        and e.get("device") == device
        and (e.get("applied_at", e.get("at", 0)) <= at)
    ]
    if not reports:
        return None
    return max(reports, key=lambda e: (e.get("applied_at", e.get("at", 0)), e.get("seq", 0)))


def sampling_gaps(
    desk: dict[str, Any],
    at: int | float | None = None,
    area: str | None = None,
    device: str | None = None,
) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    devices = probe_devices(desk)
    wanted = set(devices)
    if area:
        wanted &= set(desk["policy"].get("areas", {}).get(area, {}).get("equivalents", []))
        # Device area tags remain useful when policy does not enumerate a member.
        wanted |= {d for d, info in devices.items() if area in info.get("area", [])}
    if device:
        wanted &= {device}

    samples = [s for s in analyzed_samples(desk, at) if s.get("device") in wanted]
    by_device: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for sample in samples:
        by_device[sample["device"]].append(sample)

    gaps: list[dict[str, Any]] = []
    for dev_id in sorted(wanted):
        rows = by_device.get(dev_id, [])
        by_segment: dict[Any, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_segment[row.get("segment")].append(row)
        for segment, seg_rows in by_segment.items():
            seg_rows.sort(key=lambda r: (r.get("sample_id") is None, r.get("sample_id", 0), r.get("at", 0)))
            for left, right in zip(seg_rows, seg_rows[1:]):
                lid, rid = left.get("sample_id"), right.get("sample_id")
                if isinstance(lid, int) and isinstance(rid, int) and rid > lid + 1:
                    gaps.append({
                        "device": dev_id,
                        "area": desk["devices"][dev_id].get("area", []),
                        "segment": segment,
                        "type": "missing_sample_ids",
                        "since": None,
                        "until": right.get("at"),
                        "missing_ids": list(range(lid + 1, rid)),
                        "open": False,
                        "evidence_seqs": [left["seq"], right["seq"]],
                        "message": f"{dev_id} 段 {segment} 缺少采样序号 {lid + 1}..{rid - 1}",
                    })
                lip = left["interpretation"].get("profile")
                rip = right["interpretation"].get("profile")
                if lip and lip == rip and left["interpretation"]["usable"]:
                    interval = desk["policy"]["profiles"][lip]["sample_s"]
                    delta = right["at"] - left["at"]
                    if delta > interval:
                        gaps.append({
                            "device": dev_id,
                            "area": desk["devices"][dev_id].get("area", []),
                            "segment": segment,
                            "type": "sample_deadline_miss",
                            "profile": lip,
                            "since": left["at"] + interval,
                            "until": right["at"],
                            "duration_s": delta - interval,
                            "open": False,
                            "evidence_seqs": [left["seq"], right["seq"]],
                            "message": f"{dev_id} 在 {left['at'] + interval}–{right['at']}s 超过 {interval}s 采样周期仍无观测",
                        })
        if rows:
            latest = max(rows, key=lambda r: (r.get("at", 0), r.get("seq", 0)))
            interp = latest["interpretation"]
            if interp.get("profile") and interp["usable"]:
                interval = desk["policy"]["profiles"][interp["profile"]]["sample_s"]
                due = latest["at"] + interval
                if at > due:
                    gaps.append({
                        "device": dev_id,
                        "area": desk["devices"][dev_id].get("area", []),
                        "segment": latest.get("segment"),
                        "type": "open_sample_gap",
                        "profile": interp["profile"],
                        "since": due,
                        "until": at,
                        "duration_s": at - due,
                        "latest_sample_at": latest["at"],
                        "open": True,
                        "evidence_seqs": [latest["seq"]],
                        "message": f"{dev_id} 自 {due}s 起未按 {interval}s 周期收到下一次有效观测",
                    })
            elif interp.get("status") in {"ambiguous", "conflict", "missing"}:
                gaps.append({
                    "device": dev_id,
                    "area": desk["devices"][dev_id].get("area", []),
                    "type": "cadence_unproven",
                    "since": latest.get("at"),
                    "until": at,
                    "open": True,
                    "evidence_seqs": [latest["seq"]],
                    "message": f"{dev_id} 最新观测口径未证实，无法承诺其采样周期",
                    "problems": interp.get("problems", []),
                })
    gaps.sort(key=lambda g: (g.get("since") is None, g.get("since") or 0, g["device"]))
    return gaps


def area_coverage(
    desk: dict[str, Any], at: int | float | None = None
) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    samples = analyzed_samples(desk, at)
    latest_by_device: dict[str, dict[str, Any]] = {}
    for sample in samples:
        dev = sample["device"]
        if dev not in latest_by_device or (sample.get("at", 0), sample["seq"]) > (
            latest_by_device[dev].get("at", 0),
            latest_by_device[dev]["seq"],
        ):
            latest_by_device[dev] = sample

    result = []
    for area_name, area in desk["policy"].get("areas", {}).items():
        max_gap = area["max_gap"]
        members = list(area.get("equivalents", []))
        member_views = []
        valid_until = None
        protected_by = []
        for dev_id in members:
            sample = latest_by_device.get(dev_id)
            view: dict[str, Any] = {"device": dev_id, "in_registry": dev_id in desk["devices"]}
            if not sample:
                view.update({"has_observation": False, "within_gap": False})
            else:
                interp = sample["interpretation"]
                age = at - sample.get("at", at)
                expiry = sample["at"] + max_gap
                within = interp["usable"] and age <= max_gap
                view.update({
                    "has_observation": True,
                    "latest_at": sample["at"],
                    "arrived": sample.get("arrived"),
                    "age_s": age,
                    "within_gap": within,
                    "usable": interp["usable"],
                    "interpretation_status": interp["status"],
                    "profile": interp.get("profile"),
                    "valid_until": expiry,
                    "water_mm": sample.get("water_mm"),
                    "problems": interp.get("problems", []),
                })
                if within:
                    protected_by.append(dev_id)
                    valid_until = expiry if valid_until is None else max(valid_until, expiry)
            member_views.append(view)

        protected = bool(protected_by)
        active_alerts = [
            alert_view
            for alert_view in alert_views(desk, at)
            if alert_view.get("area") == area_name
            and alert_view.get("state") not in {"manually_closed", "recovered"}
        ]
        open_area_gaps = [g for g in sampling_gaps(desk, at, area=area_name) if g.get("open")]
        if protected:
            status = "protected"
            reason = (
                f"{', '.join(protected_by)} 的最新有效观测未超过 {max_gap}s 值班间隔，"
                f"本片区监测承诺有效至 {valid_until}s"
            )
            recommended = "继续值守；按窗口推进尚未证实的换版证据"
        else:
            status = "manual_patrol_required"
            latest_ages = []
            for view in member_views:
                if view.get("latest_at") is not None:
                    latest_ages.append(f"{view['device']} 已 {view['age_s']}s 无有效口径观测")
                else:
                    latest_ages.append(f"{view['device']} 无可用观测")
            reason = f"同口径等效探头均不能在 {max_gap}s 内提供有效观测：" + "；".join(latest_ages)
            if active_alerts:
                reason += "。且存在未解除告警，不能借换版间隙默认解除"
            recommended = "先安排人工巡看并记录现场结论，再恢复/调整自动承诺"

        result.append({
            "area": area_name,
            "status": status,
            "protected": protected,
            "max_gap": max_gap,
            "equivalents": members,
            "protected_by": protected_by,
            "valid_until": valid_until,
            "at": at,
            "reason": reason,
            "recommended_action": recommended,
            "members": member_views,
            "active_alert_ids": [a["id"] for a in active_alerts],
            "open_gap_count": len(open_area_gaps),
        })
    return result


def _merge_intervals(intervals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(intervals, key=lambda item: (item["start"], item["end"]))
    merged: list[dict[str, Any]] = []
    for interval in ordered:
        if interval["end"] < interval["start"]:
            continue
        if not merged or interval["start"] > merged[-1]["end"]:
            merged.append({
                "start": interval["start"],
                "end": interval["end"],
                "devices": list(interval.get("devices", [])),
                "evidence_seqs": list(interval.get("evidence_seqs", [])),
            })
        else:
            current = merged[-1]
            current["end"] = max(current["end"], interval["end"])
            for device in interval.get("devices", []):
                if device not in current["devices"]:
                    current["devices"].append(device)
            current["evidence_seqs"].extend(interval.get("evidence_seqs", []))
    return merged


def _interval_gaps(segments: list[dict[str, Any]], start: float, end: float) -> list[dict[str, Any]]:
    gaps = []
    cursor = start
    for segment in segments:
        if segment["start"] > cursor:
            gaps.append({"start": cursor, "end": segment["start"], "duration_s": segment["start"] - cursor})
        cursor = max(cursor, segment["end"])
    if cursor < end:
        gaps.append({"start": cursor, "end": end, "duration_s": end - cursor})
    return gaps


def coverage_timeline(
    desk: dict[str, Any],
    at: int | float | None = None,
    area: str | None = None,
    start: int | float | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Return merged reliable-protection segments for equivalent probes."""
    if at is None:
        at = desk["clock"]
    samples = analyzed_samples(desk, at)
    result = []
    for area_name, policy_area in desk["policy"].get("areas", {}).items():
        if area and area_name != area:
            continue
        max_gap = policy_area["max_gap"]
        members = set(policy_area.get("equivalents", []))
        ground_intervals = []
        known_intervals = []
        for sample in samples:
            if sample["device"] not in members or not sample["interpretation"].get("usable"):
                continue
            end = sample["at"] + max_gap
            ground_intervals.append({
                "start": sample["at"],
                "end": end,
                "devices": [sample["device"]],
                "evidence_seqs": [sample["seq"]],
            })
            known_start = sample.get("knowledge_at", sample["at"])
            if known_start <= end:
                known_intervals.append({
                    "start": known_start,
                    "end": end,
                    "devices": [sample["device"]],
                    "evidence_seqs": [sample["seq"]],
                })
        ground_segments = _merge_intervals(ground_intervals)
        known_segments = _merge_intervals(known_intervals)
        window_start = start
        if window_start is None:
            window_start = ground_segments[0]["start"] if ground_segments else 0
        result.append({
            "area": area_name,
            "at": at,
            "start": window_start,
            "end": at,
            "max_gap": max_gap,
            "equivalents": sorted(members),
            "ground_segments": ground_segments,
            "known_segments": known_segments,
            "ground_gaps": _interval_gaps(ground_segments, window_start, at),
            "known_gaps": _interval_gaps(known_segments, window_start, at),
        })
    return result[0] if area else result


def _adjacent_sample_ids(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Adjacency by physical sample id, with an ordered-stream fallback.

    The protocol guarantees integer ``sample_id`` values, but compact API
    scenarios may omit them.  Two ID-less rows that survived all usability
    filters and are adjacent in sorted order can still form a consecutive run.
    """
    lid, rid = left.get("sample_id"), right.get("sample_id")
    if isinstance(lid, int) and isinstance(rid, int):
        return rid == lid + 1
    return lid is None and rid is None


def _consecutive_episodes(device: str, segment: Any, rows: list[dict], policy: dict) -> list[dict]:
    episodes = []
    run: list[dict] = []
    current_episode = None

    def flush_under(under_sample=None):
        nonlocal current_episode, run
        if current_episode:
            current_episode["status"] = "recovered"
            current_episode["state"] = "recovered"
            current_episode["ended_at"] = under_sample["at"] if under_sample else None
            current_episode["end_evidence_seq"] = under_sample["seq"] if under_sample else None
            episodes.append(current_episode)
            current_episode = None
        run = []

    for sample in rows:
        interp = sample["interpretation"]
        if not interp["usable"]:
            flush_under()
            continue
        profile_name = interp["profile"]
        profile = policy["profiles"][profile_name]
        if profile["mode"] != "consecutive":
            flush_under()
            continue
        over = sample["water_mm"] > profile["threshold"]
        if run:
            prev = run[-1]
            same_caliber = prev["interpretation"].get("profile") == profile_name
            adjacent_ids = _adjacent_sample_ids(prev, sample)
            if not same_caliber or not adjacent_ids:
                flush_under()
        if not over:
            flush_under(sample)
            continue
        run.append(sample)
        count = profile.get("count", 3)
        if len(run) == count and current_episode is None:
            first = run[0]
            third = run[-1]
            current_episode = {
                "id": f"derived:{device}:{segment}:{profile_name}:{first['sample_id']}",
                "derived": True,
                "source": device,
                "area": None,
                "profile": profile_name,
                "type": "consecutive",
                "status": "active",
                "state": "active",
                "claimed_from": first["at"],
                "started_at": first["at"],
                "triggered_at": third["at"],
                "sample_ids": [x.get("sample_id") for x in run],
                "evidence_seqs": [x["seq"] for x in run],
                "reason": f"{device} 在同一已证实口径 {profile_name} 下连续 {count} 次超过阈值 {profile['threshold']}",
            }
        elif current_episode is not None:
            current_episode["sample_ids"].append(sample.get("sample_id"))
            current_episode["evidence_seqs"].append(sample["seq"])
    if current_episode:
        episodes.append(current_episode)
    return episodes


def _continuous_episodes(device: str, segment: Any, rows: list[dict], policy: dict) -> list[dict]:
    episodes = []
    run: list[dict] = []
    active_episode = None

    def close(under=None):
        nonlocal active_episode, run
        if active_episode:
            active_episode["status"] = "recovered"
            active_episode["state"] = "recovered"
            active_episode["ended_at"] = under["at"] if under else None
            active_episode["end_evidence_seq"] = under["seq"] if under else None
            episodes.append(active_episode)
            active_episode = None
        run = []

    for sample in rows:
        interp = sample["interpretation"]
        if not interp["usable"]:
            close()
            continue
        profile_name = interp["profile"]
        profile = policy["profiles"][profile_name]
        if profile["mode"] != "continuous":
            close()
            continue
        over = sample["water_mm"] > profile["threshold"]
        if run:
            prev = run[-1]
            same = prev["interpretation"].get("profile") == profile_name
            adjacent = _adjacent_sample_ids(prev, sample)
            regular = sample["at"] - prev["at"] <= profile["sample_s"]
            if not (same and adjacent and regular):
                close()
        if not over:
            close(sample)
            continue
        run.append(sample)
        duration = profile.get("duration_s", 600)
        if active_episode is None and sample["at"] - run[0]["at"] >= duration:
            active_episode = {
                "id": f"derived-cont:{device}:{segment}:{profile_name}:{run[0]['sample_id']}",
                "derived": True,
                "source": device,
                "area": None,
                "profile": profile_name,
                "type": "continuous",
                "status": "active",
                "state": "active",
                "claimed_from": run[0]["at"],
                "started_at": run[0]["at"],
                "triggered_at": sample["at"],
                "sample_ids": [x.get("sample_id") for x in run],
                "evidence_seqs": [x["seq"] for x in run],
                "reason": f"{device} 在 {profile_name} 下持续超阈至少 {duration}s 且采样链无间断",
            }
        elif active_episode is not None:
            active_episode["sample_ids"].append(sample.get("sample_id"))
            active_episode["evidence_seqs"].append(sample["seq"])
    if active_episode:
        episodes.append(active_episode)
    return episodes


def derived_alerts(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    samples = analyzed_samples(desk, at)
    devices = probe_devices(desk)
    by_device_segment: dict[tuple[str, Any], list[dict]] = defaultdict(list)
    for sample in samples:
        by_device_segment[(sample["device"], sample.get("segment"))].append(sample)

    alerts = []
    for (device, segment), rows in by_device_segment.items():
        rows.sort(key=lambda r: (r.get("sample_id") is None, r.get("sample_id", 0), r.get("at", 0)))
        alerts.extend(_consecutive_episodes(device, segment, rows, desk["policy"]))
        alerts.extend(_continuous_episodes(device, segment, rows, desk["policy"]))
    for alert in alerts:
        dev = devices.get(alert["source"], {})
        alert["area"] = dev.get("area", [None])[0] if dev.get("area") else None
        alert["areas"] = dev.get("area", [])
    return alerts


def _assess_seed_alert(alert: dict[str, Any], desk: dict[str, Any], at: int | float) -> dict[str, Any]:
    view = copy.deepcopy(alert)
    lifecycle = "open"
    visible_actions = []
    for action in alert.get("actions", []):
        if action.get("at", 0) <= at:
            visible_actions.append(action)
            if action.get("action") in {"close", "closed", "resolve"}:
                lifecycle = "manually_closed"
            elif action.get("action") in {"patrol_start", "patrol"}:
                lifecycle = "patrol"
    view["actions"] = visible_actions
    view["lifecycle"] = lifecycle
    view["lifecycle_at"] = lifecycle
    if lifecycle == "manually_closed":
        view["state"] = "manually_closed"
        return view

    source = alert.get("source")
    samples = [s for s in analyzed_samples(desk, at) if s.get("device") == source]
    claimed_from = alert.get("claimed_from")
    window_samples = [s for s in samples if claimed_from is None or s.get("at", 0) >= claimed_from]
    reports = [
        e for e in visible_events(desk, at)
        if e.get("kind") == "reported" and e.get("device") == source
    ]
    old_profile_name = alert.get("profile")
    old_profile = desk["policy"]["profiles"].get(old_profile_name or "", {})

    retention: list[str] = []
    update_basis: list[str] = []
    clearance_basis: list[str] = []
    bridge = {"status": "not_assessed", "reasons": []}

    changes = [r for r in reports if r.get("rev") != old_profile_name]
    if changes:
        newest = max(changes, key=lambda r: r.get("seq", 0))
        new_profile = desk["policy"]["profiles"].get(newest.get("rev"), {})
        pre = [s for s in window_samples if s["interpretation"].get("profile") == old_profile_name]
        post = [s for s in window_samples if s["interpretation"].get("profile") == newest.get("rev")]
        semantic_same = (
            old_profile.get("mode") == new_profile.get("mode")
            and old_profile.get("threshold") == new_profile.get("threshold")
            and old_profile.get("count") == new_profile.get("count")
            and old_profile.get("duration_s") == new_profile.get("duration_s")
        )
        boundary_sid = newest.get("after_sample")
        segment = newest.get("segment")
        boundary_samples = [s for s in window_samples if s.get("segment") == segment]
        ids = sorted(s.get("sample_id") for s in boundary_samples if isinstance(s.get("sample_id"), int))
        chain_complete = True
        missing_around_boundary = []
        if isinstance(boundary_sid, int):
            # The boundary says IDs <= boundary_sid belong to the old era.  We
            # only require the immediate bridge IDs that evidence actually jumps
            # across to be identified; any observed ID jump is non-bridgeable.
            segment_rows = sorted(
                [s for s in boundary_samples if isinstance(s.get("sample_id"), int)],
                key=lambda s: s["sample_id"],
            )
            for left, right in zip(segment_rows, segment_rows[1:]):
                if right["sample_id"] != left["sample_id"] + 1:
                    chain_complete = False
                    missing_around_boundary.extend(
                        range(left["sample_id"] + 1, right["sample_id"])
                    )
        if not semantic_same:
            bridge["reasons"].append("旧版 continuous/阈值/时长 与新版口径不等价，累计证据不能直接换算")
        if not chain_complete:
            bridge["reasons"].append(f"换版界限两侧缺少连续采样序号 {missing_around_boundary}")
        if not semantic_same or not chain_complete:
            bridge["status"] = "unproven_semantic_gap"
            retention.append("同一告警事件窗跨越换版界限，但旧新版语义或采样链不能衔接")
        else:
            bridge["status"] = "bridgeable"
            update_basis.append("换版前后口径等价且采样链连续")

    latest = max(window_samples, key=lambda s: (s.get("at", 0), s.get("seq", 0)), default=None)
    clearance_sample = None
    latest_confirmed = max(
        (s for s in window_samples if s["interpretation"].get("usable")),
        key=lambda s: (s.get("at", 0), s.get("seq", 0)),
        default=None,
    )
    if latest is None:
        retention.append("缺少告警源在事件窗内的有效观测")
    else:
        interp = latest["interpretation"]
        value = latest.get("water_mm")
        clearance_sample = latest if interp.get("usable") else latest_confirmed
        if clearance_sample is not None and old_profile:
            clearance_value = clearance_sample.get("water_mm")
            if isinstance(clearance_value, (int, float)) and clearance_value <= old_profile.get("threshold", float("inf")):
                clearance_basis.append(
                    f"最近一条已证实观测 seq {clearance_sample['seq']} / {clearance_sample.get('at')}s "
                    f"为 {clearance_value}mm，不高于旧口径阈值 {old_profile.get('threshold')}mm，可作为解除/更新依据"
                )
        if old_profile and isinstance(value, (int, float)) and interp.get("usable") and value > old_profile.get("threshold", float("inf")):
            retention.append(
                f"最新值 {value}mm 仍高于旧口径阈值 {old_profile.get('threshold')}mm，缺少解除依据"
            )
        if interp.get("status") != "confirmed":
            retention.append("最新观测口径存在冲突或缺失，不能直接外推原告警；解除判断只向回使用最近已证实观测")

    matching_derived = [
        a for a in derived_alerts(desk, at)
        if a.get("source") == source
        and a.get("state") == "active"
        and (alert.get("area") == a.get("area") or alert.get("area") in a.get("areas", []))
    ]
    if matching_derived:
        update_basis.append("新口径已形成可证实的告警 episode：" + matching_derived[0]["id"])

    clearance_ready = bool(clearance_basis and clearance_sample and clearance_sample["interpretation"].get("usable"))
    if lifecycle == "patrol":
        state = "patrol"
    elif matching_derived:
        # A proven new-rule episode is a concrete replacement basis even when
        # the old and new accumulated evidence cannot be arithmetically bridged.
        state = "update_supported"
    elif clearance_ready:
        state = "clearance_supported"
    else:
        state = "active_retained"

    view.update({
        "state": state,
        "at": at,
        "retention_reasons": retention,
        "update_basis": update_basis,
        "clearance_basis": clearance_basis,
        "semantic_bridge": bridge,
        "latest_source_sample": _sample_brief(latest),
        "replacement_alerts": [a["id"] for a in matching_derived],
        "queryable": True,
    })
    return view


def _sample_brief(sample: dict[str, Any] | None) -> dict[str, Any] | None:
    if not sample:
        return None
    return {
        "seq": sample["seq"],
        "at": sample.get("at"),
        "arrived": sample.get("arrived"),
        "device": sample.get("device"),
        "segment": sample.get("segment"),
        "sample_id": sample.get("sample_id"),
        "water_mm": sample.get("water_mm"),
        "profile": sample["interpretation"].get("profile"),
        "status": sample["interpretation"].get("status"),
        "robust_fact": sample["interpretation"].get("robust_fact"),
    }


def alert_views(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    result = [_assess_seed_alert(a, desk, at) for a in desk["alerts"].values() if a.get("opened_at", 0) <= at]
    derived = derived_alerts(desk, at)
    overrides = desk.get("alert_overrides", {})
    for alert in derived:
        override = overrides.get(alert["id"])
        if override:
            actions = [a for a in override.get("actions", []) if a.get("at", 0) <= at]
            alert["manual_actions"] = actions
            if any(a.get("action") in {"close", "closed", "resolve", "patrol_complete"} for a in actions):
                alert["state"] = "manually_closed"
                alert["status"] = "manually_closed"
            elif any(a.get("action") in {"patrol_start", "patrol"} for a in actions):
                alert["state"] = "patrol"
        result.append(alert)
    result.sort(key=lambda a: (a.get("triggered_at", a.get("opened_at", 0)), a.get("id", "")))
    return result


def evidence_issues(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    issues: list[dict[str, Any]] = []
    seen = set()

    def add(issue_id: str, severity: str, kind: str, message: str, **extra):
        key = (issue_id, kind, message)
        if key in seen:
            return
        seen.add(key)
        issues.append({"id": issue_id, "severity": severity, "kind": kind, "message": message, **extra})

    by_seq = {e["seq"]: e for e in visible_events(desk, at)}
    for event in visible_events(desk, at):
        for ref in event.get("refs", []):
            if ref not in by_seq:
                add(f"ref-{event['seq']}-{ref}", "warning", "missing_ref",
                    f"事件 {event['seq']} 引用的 {ref} 在当前证据集中不存在", event_seq=event["seq"], ref=ref)
        if event.get("kind") == "sample":
            # refs are allowed to point to future seq in raw full log? Contract
            # in this repository requires earlier refs.  At a replay cursor, a
            # forward reference is simply not yet visible.
            for ref in event.get("refs", []):
                if ref >= event["seq"] and ref <= desk["cursor"]:
                    add(f"badref-{event['seq']}-{ref}", "warning", "invalid_ref_order",
                        f"事件 {event['seq']} 的引用 {ref} 不是更早证据")

    for sample in analyzed_samples(desk, at):
        interp = sample["interpretation"]
        for problem in interp.get("problems", []):
            severity = "error" if interp["status"] == "conflict" else "warning"
            add(
                f"sample-{sample['seq']}-{problem['code']}",
                severity,
                problem["code"],
                problem["message"],
                event_seq=sample["seq"],
                device=sample["device"],
                interpretation_status=interp["status"],
                candidates=interp.get("candidates"),
            )

    for migration in migration_views(desk, at):
        for device_view in migration.get("devices", []):
            for waiting in device_view.get("waiting_for", []):
                add(
                    f"migration-{migration['id']}-{device_view['device']}-{waiting['code']}",
                    "info",
                    waiting["code"],
                    waiting["message"],
                    migration=migration["id"],
                    device=device_view["device"],
                )
    return issues


def _required_fields_for_profile(profile: dict[str, Any]) -> set[str]:
    required = {"threshold", "sample_s", "mode"}
    if profile.get("mode") == "consecutive":
        required.add("count")
    elif profile.get("mode") == "continuous":
        required.add("duration_s")
    return required


def migration_views(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    events = visible_events(desk, at)
    staged = [e for e in events if e.get("kind") == "staged"]
    reports = [e for e in events if e.get("kind") == "reported"]
    result = []
    for order, migration in desk["migrations"].items():
        created = migration.get("created_at", migration.get("planned_at", 0))
        if created is not None and created > at:
            continue
        view = copy.deepcopy(migration)
        device_views = []
        for device, target_rev in migration.get("targets", {}).items():
            target_profile = desk["policy"]["profiles"].get(target_rev, {})
            required = _required_fields_for_profile(target_profile)
            order_staged = [s for s in staged if s.get("device") == device and s.get("order") == order]
            order_reports = [r for r in reports if r.get("device") == device and r.get("order") == order]
            matching_report = next((r for r in reversed(order_reports) if r.get("rev") == target_rev), None)
            fields: set[str] = set()
            for staged_event in order_staged:
                for raw_field in staged_event.get("fields", []):
                    fields.add(CONFIG_FIELD_ALIASES.get(raw_field, raw_field))
            missing_fields = sorted(required - fields)
            post_sample = None
            if matching_report:
                for sample in analyzed_samples(desk, at):
                    if (
                        sample.get("device") == device
                        and sample.get("segment") == matching_report.get("segment")
                        and isinstance(sample.get("sample_id"), int)
                        and sample["sample_id"] > matching_report.get("after_sample", -1)
                        and sample["interpretation"].get("profile") == target_rev
                        and sample["interpretation"].get("usable")
                    ):
                        if post_sample is None or sample["seq"] > post_sample["seq"]:
                            post_sample = sample
            waiting = []
            if matching_report and post_sample:
                state = "complete"
            elif matching_report:
                state = "effective_awaiting_sample"
                waiting.append({"code": "post_switch_sample", "message": f"等待 {device} 换版后首条已证实 {target_rev} 遥测"})
            elif order_staged and missing_fields:
                state = "partial_staged"
                waiting.append({"code": "complete_config_fields", "message": f"{device} 仅缓存 {sorted(fields)}，还缺 {missing_fields}；staged 不证明生效"})
                waiting.append({"code": "reported_summary", "message": f"等待 {device} 只读生效摘要证明 {target_rev}"})
            elif order_staged:
                state = "staged_awaiting_report"
                waiting.append({"code": "reported_summary", "message": f"{device} 已缓存字段，但仍等待 reported 生效界限；回复丢失时以读回为准"})
            else:
                state = "awaiting_delivery_or_report"
                waiting.append({"code": "window_delivery", "message": f"等待 {device} 在接收窗口收到 {target_rev} 的完整字段"})
                waiting.append({"code": "reported_summary", "message": "并等待只读生效摘要"})

            command_views = [desk["commands"].get(cid) for cid in migration.get("commands", []) if cid in desk["commands"]]
            wake_events = [
                w for w in events
                if w.get("kind") == "wake" and w.get("device") == device and w.get("at", 0) >= created
            ]
            wake_diagnostics = []
            for wake in wake_events:
                start = wake.get("at")
                through = wake.get("through", start + WAKE_SECONDS)
                link_at_close = _link_state(desk, device, min(at, through - 1))
                wake_diagnostics.append({
                    "seq": wake.get("seq"),
                    "window": [start, through],
                    "link_up_in_window": link_at_close,
                    "produced_staged": any(
                        s.get("device") == device and s.get("order") == order
                        and start <= s.get("at", start) < through
                        for s in order_staged
                    ),
                    "produced_report": any(
                        r.get("device") == device and r.get("order") == order
                        and start <= r.get("at", start) < through + 1
                        for r in order_reports
                    ),
                })
            known_wakes = desk["devices"].get(device, {}).get("wakes", [])
            future_wakes = [w for w in known_wakes if w + WAKE_SECONDS > at]
            device_views.append({
                "device": device,
                "target": target_rev,
                "state": state,
                "staged_fields": sorted(fields),
                "missing_fields": missing_fields,
                "report_seq": matching_report.get("seq") if matching_report else None,
                "post_switch_sample_seq": post_sample.get("seq") if post_sample else None,
                "waiting_for": waiting,
                "wake_evidence": wake_diagnostics,
                "link_up": _link_state(desk, device, at),
                "next_registered_wake": min(future_wakes) if future_wakes else None,
                "commands": command_views,
            })
        view["devices"] = device_views
        result.append(view)
    result.sort(key=lambda m: m.get("id", ""))
    return result


def device_views(desk: dict[str, Any], at: int | float | None = None) -> list[dict[str, Any]]:
    if at is None:
        at = desk["clock"]
    samples = analyzed_samples(desk, at)
    latest: dict[str, dict[str, Any]] = {}
    for sample in samples:
        dev = sample["device"]
        if dev not in latest or (sample.get("at", 0), sample["seq"]) > (latest[dev].get("at", 0), latest[dev]["seq"]):
            latest[dev] = sample
    gaps = sampling_gaps(desk, at)
    gap_by_device = defaultdict(list)
    for gap in gaps:
        gap_by_device[gap["device"]].append(gap)

    result = []
    for dev_id, info in probe_devices(desk).items():
        report = current_report(desk, dev_id, at)
        sample = latest.get(dev_id)
        result.append({
            "device": dev_id,
            "areas": info.get("area", []),
            "short_code": bool(info.get("short_code")),
            "link_up": _link_state(desk, dev_id, at),
            "current_wake": _wake_view(desk, dev_id, at),
            "proven_effective_rev": report.get("rev") if report else None,
            "effective_report_seq": report.get("seq") if report else None,
            "latest_sample": _sample_brief(sample),
            "open_gaps": [g for g in gap_by_device[dev_id] if g.get("open")],
            "all_gaps": gap_by_device[dev_id],
        })
    return result


def duty_snapshot(desk: dict[str, Any], at: int | float | None = None) -> dict[str, Any]:
    if at is None:
        at = desk["clock"]
    # Ensure callers can pass an integer-like query string indirectly via API.
    at = float(at) if isinstance(at, str) else at
    if float(at).is_integer():
        at = int(at)
    return {
        "at": at,
        "cursor": desk["cursor"],
        "clock": desk["clock"],
        "areas": area_coverage(desk, at),
        "devices": device_views(desk, at),
        "alerts": alert_views(desk, at),
        "gaps": sampling_gaps(desk, at),
        "issues": evidence_issues(desk, at),
        "migrations": migration_views(desk, at),
    }
