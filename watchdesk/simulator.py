"""Deterministic simulated low-power probes.

The fleet understands wake windows, partial staging, lost acknowledgements,
effective readbacks, delayed buffered uplinks and old/new sample encodings.
Time is integer station seconds and is advanced explicitly, which keeps
downlink/uplink ordering reproducible in tests and local demos.
"""

from __future__ import annotations

import copy
from typing import Any

from .kernel import WAKE_SECONDS, ingest_event


class ProbeFleet:
    def __init__(self, devices: dict[str, Any], policy: dict[str, Any]):
        self.devices = devices
        self.policy = policy
        self.probes: dict[str, dict[str, Any]] = {}
        for device_id, info in devices.items():
            if info.get("kind") == "watch":
                continue
            initial_rev = info.get("initial_rev", "water-40")
            profile = policy["profiles"].get(initial_rev, next(iter(policy["profiles"].values())))
            self.probes[device_id] = {
                "segment": info.get("initial_segment", "boot-1"),
                "next_sample_id": 1,
                "next_sample_at": info.get("initial_next_sample_at", 0),
                "last_sample_at": None,
                "effective_rev": initial_rev if initial_rev in policy["profiles"] else None,
                "effective_config": copy.deepcopy(profile),
                "after_sample": 0,
                "applied_at": 0,
                "staged_fields": {},
                "link_up": True,
                "buffer": [],
                "processed_commands": [],
                "battery_percent": float(info.get("battery_percent", 100)),
                "drain_per_sample": float(info.get("drain_per_sample", 0.4)),
                "drain_per_wake": float(info.get("drain_per_wake", 0.2)),
                "behavior": {
                    "command_lost": False,
                    "ack_lost": False,
                    "report_lost": False,
                    "uplink_lost": False,
                    "partial_fields": None,
                },
            }

    @classmethod
    def from_evidence(cls, devices, policy, events: list[dict[str, Any]]) -> "ProbeFleet":
        fleet = cls(devices, policy)
        for event in events:
            device = event.get("device")
            if device not in fleet.probes:
                continue
            probe = fleet.probes[device]
            kind = event.get("kind")
            if kind == "reported":
                probe["segment"] = event.get("segment", probe["segment"])
                probe["effective_rev"] = event.get("rev", probe["effective_rev"])
                if event.get("rev") in policy["profiles"]:
                    probe["effective_config"] = copy.deepcopy(policy["profiles"][event["rev"]])
                probe["after_sample"] = event.get("after_sample", probe["after_sample"])
                probe["applied_at"] = event.get("applied_at", event.get("at", 0))
                probe["next_sample_id"] = max(probe["next_sample_id"], event.get("after_sample", 0) + 1)
            elif kind == "sample":
                probe["segment"] = event.get("segment", probe["segment"])
                sid = event.get("sample_id")
                if isinstance(sid, int):
                    probe["next_sample_id"] = max(probe["next_sample_id"], sid + 1)
                at = event.get("at")
                if isinstance(at, (int, float)):
                    probe["last_sample_at"] = max(probe["last_sample_at"] or at, at)
            elif kind == "link":
                probe["link_up"] = bool(event.get("up"))
        for device, probe in fleet.probes.items():
            interval = probe["effective_config"].get("sample_s", 60)
            if probe["last_sample_at"] is not None:
                probe["next_sample_at"] = probe["last_sample_at"] + interval
            elif probe["next_sample_at"] == 0:
                probe["next_sample_at"] = interval
            evidence_clock = max(
                [events[-1].get("at", 0) if events else 0]
                + [(e.get("arrived", 0) or 0) for e in events]
                + [0]
            )
            # Do not fabricate observations inside the already-replayed past.
            # The kernel still reports those due deadlines as sampling gaps.
            while probe["next_sample_at"] <= evidence_clock:
                probe["next_sample_at"] += interval
        return fleet

    def set_behavior(self, device: str, **behavior: Any) -> None:
        if device not in self.probes:
            raise KeyError(device)
        self.probes[device]["behavior"].update(behavior)

    def set_link(self, desk: dict[str, Any], device: str, up: bool, at: int | float) -> list[dict]:
        if device not in self.probes:
            raise KeyError(device)
        self.probes[device]["link_up"] = up
        event = ingest_event(desk, {"device": device, "kind": "link", "at": at, "up": up})
        flushed = []
        if up:
            flushed = self.flush_buffer(desk, device, at)
        return [event, *flushed]

    def flush_buffer(self, desk: dict[str, Any], device: str, at: int | float) -> list[dict]:
        probe = self.probes[device]
        emitted = []
        buffered = probe["buffer"]
        probe["buffer"] = []
        for index, sample in enumerate(buffered):
            # Old buffered material is delivered first after rejoin.
            sample = copy.deepcopy(sample)
            sample["arrived"] = at + index
            sample["buffered"] = True
            emitted.append(ingest_event(desk, sample))
        return emitted

    def rejoin(
        self,
        desk: dict[str, Any],
        device: str,
        at: int | float,
        new_segment: str | None = None,
    ) -> list[dict]:
        """Reconnect, flush the old segment buffer, then start a boot segment."""
        events = self.set_link(desk, device, True, at)
        probe = self.probes[device]
        if new_segment:
            probe["segment"] = new_segment
            probe["next_sample_id"] = 1
        return events

    def deliver_command(
        self,
        desk: dict[str, Any],
        command: dict[str, Any],
        until: int | float | None = None,
    ) -> list[dict]:
        """Advance one command through its six-second receive window.

        Unlike a one-shot script, this method is safe to call repeatedly as the
        deterministic clock advances.  Events later than ``until`` are not yet
        written, so historical snapshots remain temporally honest.
        """
        device = command["device"]
        probe = self.probes[device]
        start, end = command.get("window") or [
            command.get("at", desk["clock"]),
            command.get("at", desk["clock"]) + WAKE_SECONDS,
        ]
        if until is None:
            until = end - 1
        emitted: list[dict] = []
        if until < start:
            return emitted

        if not command.get("wake_seq"):
            probe["battery_percent"] = max(0.0, probe["battery_percent"] - probe["drain_per_wake"])
            wake = ingest_event(desk, {"device": device, "kind": "wake", "at": start, "through": end})
            emitted.append(wake)
            command["wake_seq"] = wake["seq"]
            command["delivery_started_at"] = start

        if not probe["link_up"] or probe["behavior"].get("command_lost"):
            command["delivery"] = "lost_in_transport"
            command["status"] = "lost"
            command["simulated"] = True
            return emitted

        staged_at = min(start + 3, end - 1)
        if not command.get("staged_seq"):
            if until < staged_at:
                return emitted
            config = command.get("config") or {}
            rev = command.get("profile") or config.get("rev")
            partial = command.get("partial_fields", probe["behavior"].get("partial_fields"))
            if partial is not None:
                fields = list(partial)
            else:
                fields = [k for k in ("threshold", "sample_s", "mode", "count", "duration_s") if k in config]
            staged_event = ingest_event(desk, {
                "device": device,
                "kind": "staged",
                "at": staged_at,
                "fields": fields,
                "order": command.get("order"),
                "command_id": command["id"],
            })
            emitted.append(staged_event)
            command["staged_seq"] = staged_event["seq"]
            for field in fields:
                canonical = {"sample_period": "sample_s"}.get(field, field)
                if field in config:
                    probe["staged_fields"][canonical] = config[field]
                elif canonical in config:
                    probe["staged_fields"][canonical] = config[canonical]
            probe["pending_rev"] = rev
            command["delivery"] = "staged"

        required = {"threshold", "sample_s", "mode"}
        staged_keys = set(probe["staged_fields"])
        if probe["staged_fields"].get("mode") == "consecutive":
            required.add("count")
        elif probe["staged_fields"].get("mode") == "continuous":
            required.add("duration_s")

        if not required.issubset(staged_keys):
            command["status"] = "partially_staged"
            command["missing_fields"] = sorted(required - staged_keys)
            command["simulated"] = True
            return emitted

        applied_at = min(start + 4, end - 1)
        if not command.get("applied"):
            if until < applied_at:
                return emitted
            rev = command.get("profile") or command.get("config", {}).get("rev")
            effective = copy.deepcopy(probe["staged_fields"])
            if rev in self.policy["profiles"]:
                # Policy is the contract; staged numeric values are still
                # echoed in the event evidence above.
                effective = copy.deepcopy(self.policy["profiles"][rev])
            probe["effective_rev"] = rev
            probe["effective_config"] = effective
            probe["after_sample"] = probe["next_sample_id"] - 1
            probe["applied_at"] = applied_at
            probe["next_sample_at"] = applied_at + 2
            probe["staged_fields"] = {}
            if command.get("clear_partial_behavior", True):
                probe["behavior"]["partial_fields"] = None
            command["applied"] = True

            if not probe["behavior"].get("ack_lost"):
                ack = ingest_event(desk, {
                    "device": device,
                    "kind": "ack",
                    "at": applied_at,
                    "command_id": command["id"],
                    "order": command.get("order"),
                    "ok": True,
                })
                emitted.append(ack)
                command["ack"] = ack["seq"]
            else:
                command["ack"] = "lost"

        report_at = min(start + 5, end - 1)
        if until < report_at:
            return emitted
        rev = command.get("profile") or command.get("config", {}).get("rev")
        if not command.get("report_seq") and not command.get("report_lost_recorded"):
            if not probe["behavior"].get("report_lost"):
                report = ingest_event(desk, {
                    "device": device,
                    "kind": "reported",
                    "at": report_at,
                    "applied_at": applied_at,
                    "rev": rev,
                    "segment": probe["segment"],
                    "after_sample": probe["after_sample"],
                    "order": command.get("order"),
                    "command_id": command["id"],
                })
                emitted.append(report)
                command["report_seq"] = report["seq"]
                command["status"] = "effective_reported"
            else:
                command["report"] = "lost"
                command["report_lost_recorded"] = True
                command["status"] = "effective_report_lost"
        probe["processed_commands"].append(command["id"])
        command["simulated"] = True
        return emitted

    def generate_samples(self, desk: dict[str, Any], device: str, until: int | float) -> list[dict]:
        probe = self.probes[device]
        emitted = []
        if probe["battery_percent"] <= 0:
            return emitted
        while probe["next_sample_at"] <= until:
            at = probe["next_sample_at"]
            profile = probe["effective_config"]
            rev = probe["effective_rev"]
            sample = {
                "device": device,
                "kind": "sample",
                "at": at,
                "segment": probe["segment"],
                "sample_id": probe["next_sample_id"],
                "water_mm": self._reading(device, at, probe["next_sample_id"]),
            }
            if self.devices[device].get("short_code"):
                sample["code"] = profile.get("code")
            elif rev:
                sample["rev"] = rev
            probe["battery_percent"] = max(0.0, probe["battery_percent"] - probe["drain_per_sample"])
            probe["last_sample_at"] = at
            probe["next_sample_id"] += 1
            probe["next_sample_at"] = at + profile.get("sample_s", 60)

            if not probe["link_up"] or probe["behavior"].get("uplink_lost"):
                probe["buffer"].append(sample)
            else:
                emitted.append(ingest_event(desk, sample))
            if probe["battery_percent"] <= 0:
                break
        return emitted

    def _reading(self, device: str, at: int | float, sample_id: int) -> float:
        """Small deterministic synthetic hydrograph.

        Tests can replace this method or inject observations directly.  Values
        are deliberately modest; scenario tests supply their own edge cases.
        """
        # Stable across PYTHONHASHSEED processes; built-in hash() would make
        # long demo runs scenario-dependent.
        name_seed = sum((index + 1) * ord(char) for index, char in enumerate(device))
        cycle = (sample_id // 4) % 9
        base = 18 + ((sample_id * 7 + cycle * 3 + name_seed) % 9)
        pulse = 24 if (sample_id % 9 in (6, 7, 8)) else 0
        return float(base + pulse)

    def advance(self, desk: dict[str, Any], to: int | float) -> list[dict]:
        emitted: list[dict] = []
        # Deliver all stateful commands whose windows start at or before ``to``.
        commands = sorted(desk.get("commands", {}).values(), key=lambda c: c.get("window", [c.get("at", 0)])[0])
        for command in commands:
            if command["device"] not in self.probes:
                continue
            if command.get("simulated"):
                continue
            window = command.get("window")
            if not window or window[0] > to or not command.get("dispatch_allowed", True):
                continue
            # A due physical sample immediately before the wake belongs to the
            # old boundary and must not be erased by command processing order.
            emitted.extend(self.generate_samples(desk, command["device"], window[0]))
            emitted.extend(self.deliver_command(desk, command, to))

        for device in self.probes:
            emitted.extend(self.generate_samples(desk, device, to))
        return emitted

    def status(self) -> dict[str, Any]:
        result = {}
        for device, p in self.probes.items():
            sample_s = p["effective_config"].get("sample_s")
            samples_per_hour = 3600 / sample_s if sample_s else None
            remaining_samples = p["battery_percent"] / p["drain_per_sample"] if p["drain_per_sample"] else None
            result[device] = {
                "segment": p["segment"],
                "next_sample_id": p["next_sample_id"],
                "next_sample_at": p["next_sample_at"],
                "effective_rev": p["effective_rev"],
                "sample_s": sample_s,
                "samples_per_hour": samples_per_hour,
                "estimated_sample_only_hours": (
                    remaining_samples / samples_per_hour
                    if remaining_samples is not None and samples_per_hour
                    else None
                ),
                "link_up": p["link_up"],
                "buffered": len(p["buffer"]),
                "battery_percent": round(p["battery_percent"], 2),
                "behavior": p["behavior"],
            }
        return result
