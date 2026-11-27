#!/usr/bin/env python3
"""End-to-end local demo: conditional batch rollout and simulated uplink."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from watchdesk.report import format_snapshot
from watchdesk.server import StationService


def main() -> int:
    service = StationService.from_files(ROOT)

    print("== 1. 在 250s 策划 west 下一批：P1 先走，P2 等待 P1 证据 ==")
    plan = service.create_migration({
        "at": 250,
        "area": "west",
        "profile": "water-50",
        "order": "R8-DEMO",
        "windows": {"P1": 400, "P2": 410},
    })
    print(json.dumps({
        "order": plan["order"],
        "decision": plan["decision"],
        "devices": [
            {"device": d["device"], "decision": d["decision"], "gate": d.get("gate")}
            for d in plan["devices"]
        ],
    }, ensure_ascii=False, indent=2))

    print("\n== 2. 推进 P1 的 400–406s 接收窗和换版后采样 ==")
    first = service.advance_simulation({"to": 406})
    print("新增证据：", [(e["seq"], e["device"], e["kind"]) for e in first])

    print("\n== 3. 再推进到 416s；自动闸门释放 P2 并完成窗口 ==")
    second = service.advance_simulation({"to": 416})
    print("新增证据：", [(e["seq"], e["device"], e["kind"]) for e in second])

    snapshot = service.snapshot(416)
    print("\n== 4. 416s 值班快照 ==")
    print(format_snapshot(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
