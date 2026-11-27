"""Chinese plain-text reports for the duty workbench."""

from __future__ import annotations

from typing import Any


def format_snapshot(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"场站时间 {snapshot['at']}s｜证据游标 {snapshot['cursor']}")
    lines.append("")
    lines.append("片区值守承诺")
    for area in snapshot["areas"]:
        mark = "✅" if area["protected"] else "🚨"
        lines.append(f"{mark} {area['area']}：{area['status']}（最长无观测 {area['max_gap']}s）")
        lines.append(f"   {area['reason']}")
        lines.append(f"   处置：{area['recommended_action']}")
    lines.append("")
    lines.append("告警")
    for alert in snapshot["alerts"]:
        state = alert.get("state") or alert.get("status")
        lines.append(f"- {alert['id']} [{state}] {alert.get('area') or ''} {alert.get('type') or ''} {alert.get('profile') or ''}")
        if alert.get("reason"):
            lines.append(f"  {alert['reason']}")
        for reason in alert.get("retention_reasons", []):
            lines.append(f"  保留依据：{reason}")
        for basis in alert.get("update_basis", []):
            lines.append(f"  可更新依据：{basis}")
        for basis in alert.get("clearance_basis", []):
            lines.append(f"  可解除依据：{basis}")
    lines.append("")
    open_gaps = [g for g in snapshot["gaps"] if g.get("open")]
    lines.append(f"当前采样空缺（{len(open_gaps)}）")
    for gap in open_gaps:
        lines.append(f"- {gap['device']} {gap['type']}：{gap['message']}")
    historical = [g for g in snapshot["gaps"] if not g.get("open")]
    if historical:
        lines.append(f"已闭合/历史空缺（{len(historical)}，最近 8 条）")
        for gap in historical[-8:]:
            lines.append(f"- {gap['device']} {gap['type']}：{gap['message']}")
    lines.append("")
    lines.append("换版证据")
    for migration in snapshot["migrations"]:
        lines.append(f"- {migration['id']}：{migration.get('decision', migration.get('origin'))}")
        for device in migration.get("devices", []):
            waiting = "；".join(w["message"] for w in device.get("waiting_for", []))
            lines.append(f"  · {device['device']}→{device['target']}：{device['state']} {waiting}")
    errors = [i for i in snapshot["issues"] if i["severity"] in {"error", "warning"}]
    if errors:
        lines.append("")
        lines.append("证据冲突/缺失")
        for issue in errors:
            lines.append(f"- [{issue['severity']}] {issue['message']}")
    return "\n".join(lines)
