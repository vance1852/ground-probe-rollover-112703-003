#!/usr/bin/env python3
"""Command-line entry point for the local probe duty workbench."""

from __future__ import annotations

import argparse
import json
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from watchdesk.report import format_snapshot  # noqa: E402
from watchdesk.server import StationService, create_server  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="积水探头分批换版与有效值守工作台")
    parser.add_argument("--listen", type=int, metavar="PORT", help="在 127.0.0.1:PORT 启动本地 HTTP 工作台")
    parser.add_argument("--scene", type=Path, help="符合协议的 observations.ndjson 场景")
    parser.add_argument("--upstream", help="外部 bench.py 回放台地址，例如 http://127.0.0.1:8765")
    parser.add_argument("--poll", action="store_true", help="与 --listen/--upstream 一起使用时持续轮询上游事件")
    parser.add_argument("--devices", type=Path, help="设备表路径（默认 devices.json）")
    parser.add_argument("--policy", type=Path, help="值班/配置口径路径（默认 policy.json）")
    parser.add_argument("--state", type=Path, help="可选 JSON 状态文件，用于跨进程重启续办")
    parser.add_argument("--at", help="以指定场站秒生成报告，而不是回放末端")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 快照")
    return parser


def service_from_args(args: argparse.Namespace) -> StationService:
    devices = json.loads((args.devices or ROOT / "devices.json").read_text(encoding="utf-8"))
    policy = json.loads((args.policy or ROOT / "policy.json").read_text(encoding="utf-8"))
    if args.upstream:
        from watchdesk.client import ReplayClient

        client = ReplayClient(args.upstream)
        upstream_devices = client.devices()
        service = StationService(upstream_devices, policy, [], args.state)
        result = client.sync_into(service)
        from watchdesk.simulator import ProbeFleet

        service.fleet = ProbeFleet.from_evidence(upstream_devices, policy, service.desk["events"])
        print(f"已从上游同步 {result['imported']} 条事件，游标 {result['cursor']}", file=sys.stderr)
        service.replay_client = client
        return service

    scene = args.scene or ROOT / "observations.ndjson"
    from watchdesk.kernel import load_scene

    events = load_scene(scene)
    return StationService(devices, policy, events, args.state)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    service = service_from_args(args)

    if args.listen is not None:
        if args.poll and args.upstream:
            worker = threading.Thread(
                target=service.replay_client.poll_forever,
                args=(service,),
                kwargs={"interval_s": 1.0},
                daemon=True,
            )
            worker.start()
        server = create_server(service, args.listen)
        host, port = server.server_address[:2]
        print(f"值守工作台监听 http://{host}:{port}", flush=True)
        print("按 Ctrl+C 停止；GET /api/snapshot 查看完整状态", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
        return 0

    at = float(args.at) if args.at is not None else None
    if at is not None and at.is_integer():
        at = int(at)
    snapshot = service.snapshot(at)
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
    else:
        print(format_snapshot(snapshot))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
