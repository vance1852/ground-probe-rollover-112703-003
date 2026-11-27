"""Behavior tests for evidence resolution, duty coverage and simulation."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from watchdesk.kernel import coverage_timeline, duty_snapshot, ingest_event, load_scene, new_desk
from watchdesk.operations import plan_migration
from watchdesk.server import StationService, create_server

ROOT = Path(__file__).resolve().parent.parent


def make_scene_desk():
    devices = json.loads((ROOT / "devices.json").read_text(encoding="utf-8"))
    policy = json.loads((ROOT / "policy.json").read_text(encoding="utf-8"))
    desk = new_desk(devices, policy)
    for event in load_scene(ROOT / "observations.ndjson"):
        ingest_event(desk, event)
    return desk, devices, policy


class SuppliedSceneTests(unittest.TestCase):
    def setUp(self):
        self.desk, self.devices, self.policy = make_scene_desk()

    def test_final_duty_status_matches_evidence(self):
        snap = duty_snapshot(self.desk, 362)
        areas = {a["area"]: a for a in snap["areas"]}

        west = areas["west"]
        self.assertFalse(west["protected"])
        self.assertEqual(west["status"], "manual_patrol_required")
        self.assertEqual(west["protected_by"], [])
        self.assertNotIn("P3", west["equivalents"])
        self.assertIn("P1 已 147s", west["reason"])

        east = areas["east"]
        self.assertTrue(east["protected"])
        self.assertEqual(east["protected_by"], ["P4"])
        self.assertEqual(east["valid_until"], 492)

        west_edge = areas["west-edge"]
        self.assertFalse(west_edge["protected"])

    def test_coverage_expires_at_max_gap_boundary(self):
        self.assertTrue(duty_snapshot(self.desk, 315)["areas"][0]["protected"])
        west_316 = next(a for a in duty_snapshot(self.desk, 316)["areas"] if a["area"] == "west")
        self.assertFalse(west_316["protected"])

    def test_coverage_timeline_identifies_protected_segment_and_tail_gap(self):
        timeline = coverage_timeline(self.desk, 362, "west")
        self.assertEqual(len(timeline["ground_segments"]), 1)
        self.assertEqual(timeline["ground_segments"][0]["start"], 65)
        self.assertEqual(timeline["ground_segments"][0]["end"], 315)
        self.assertEqual(timeline["ground_gaps"], [{"start": 315, "end": 362, "duration_s": 47}])

    def test_report_retroactively_resolves_colliding_code(self):
        at_129 = {s["seq"]: s for s in duty_snapshot(self.desk, 129) and __import__("watchdesk.kernel", fromlist=["analyzed_samples"]).analyzed_samples(self.desk, 129)}
        self.assertEqual(at_129[15]["interpretation"]["profile"], "water-40")
        self.assertEqual(at_129[15]["interpretation"]["status"], "confirmed")

        final = {s["seq"]: s for s in __import__("watchdesk.kernel", fromlist=["analyzed_samples"]).analyzed_samples(self.desk, 362)}
        self.assertEqual(final[15]["interpretation"]["profile"], "water-50")
        self.assertEqual(final[21]["interpretation"]["profile"], "water-50")
        self.assertTrue(final[21]["interpretation"]["basis"])

    def test_old_alert_is_retained_across_semantic_switch_gap(self):
        alert = next(a for a in duty_snapshot(self.desk, 362)["alerts"] if a["id"] == "A-18")
        self.assertEqual(alert["state"], "active_retained")
        self.assertEqual(alert["semantic_bridge"]["status"], "unproven_semantic_gap")
        self.assertTrue(any("语义" in r for r in alert["retention_reasons"]))
        self.assertTrue(any("仍高于旧口径阈值" in r for r in alert["retention_reasons"]))

    def test_r7_evidence_distinguishes_complete_and_waiting_devices(self):
        migration = next(m for m in duty_snapshot(self.desk, 362)["migrations"] if m["id"] == "R7")
        states = {d["device"]: d["state"] for d in migration["devices"]}
        self.assertEqual(states["P1"], "complete")
        self.assertEqual(states["P4"], "complete")
        self.assertIn("awaiting", states["P2"])
        p2 = next(d for d in migration["devices"] if d["device"] == "P2")
        self.assertTrue(p2["waiting_for"])

    def test_open_sampling_gap_for_p1_uses_new_interval(self):
        gaps = duty_snapshot(self.desk, 362)["gaps"]
        p1_open = [g for g in gaps if g["device"] == "P1" and g.get("open")]
        self.assertEqual(len(p1_open), 1)
        self.assertEqual(p1_open[0]["since"], 305)
        self.assertEqual(p1_open[0]["profile"], "water-50")


class EvidenceAmbiguityTests(unittest.TestCase):
    def test_colliding_short_code_is_ambiguous_without_boundary(self):
        policy = {
            "areas": {},
            "profiles": {
                "old": {"code": 7, "sample_s": 30, "threshold": 40, "mode": "continuous", "duration_s": 600},
                "new": {"code": 7, "sample_s": 90, "threshold": 50, "mode": "consecutive", "count": 3},
            },
        }
        desk = new_desk({"PX": {"area": ["x"], "short_code": True}}, policy)
        ingest_event(desk, {"seq": 1, "device": "PX", "kind": "sample", "at": 10,
                            "segment": "s1", "sample_id": 1, "code": 7, "water_mm": 52})
        sample = duty_snapshot(desk, 10)["devices"][0]["latest_sample"]
        self.assertEqual(sample["status"], "ambiguous")
        self.assertEqual(sample["robust_fact"], "over_all_calibers")

        ingest_event(desk, {"seq": 2, "device": "PX", "kind": "sample", "at": 40,
                            "segment": "s1", "sample_id": 2, "code": 7, "water_mm": 45})
        second = next(s for s in __import__("watchdesk.kernel", fromlist=["analyzed_samples"]).analyzed_samples(desk, 40) if s["seq"] == 2)
        self.assertEqual(second["interpretation"]["status"], "ambiguous")
        self.assertIsNone(second["interpretation"]["robust_fact"])
        self.assertFalse(duty_snapshot(desk, 40)["devices"][0]["latest_sample"]["status"] == "confirmed")

    def test_declared_rev_conflicting_with_readback_is_not_usable(self):
        policy = {"areas": {}, "profiles": {
            "old": {"code": 7, "sample_s": 30, "threshold": 40, "mode": "continuous", "duration_s": 600},
            "new": {"code": 8, "sample_s": 90, "threshold": 50, "mode": "consecutive", "count": 3},
        }}
        desk = new_desk({"PX": {"area": ["x"], "short_code": False}}, policy)
        ingest_event(desk, {"seq": 1, "device": "PX", "kind": "reported", "at": 0,
                            "rev": "old", "segment": "s1", "after_sample": 0})
        ingest_event(desk, {"seq": 2, "device": "PX", "kind": "sample", "at": 30,
                            "segment": "s1", "sample_id": 1, "rev": "new", "water_mm": 99})
        interp = __import__("watchdesk.kernel", fromlist=["analyzed_samples"]).analyzed_samples(desk, 30)[0]["interpretation"]
        self.assertEqual(interp["status"], "conflict")
        self.assertFalse(interp["usable"])
        self.assertTrue(any(i["kind"] == "rev_conflict" for i in duty_snapshot(desk, 30)["issues"]))


    def test_sample_period_alias_counts_as_sample_s_field(self):
        desk, _, _ = make_scene_desk()
        ingest_event(desk, {
            "seq": 29, "device": "P2", "kind": "propose", "at": 400,
            "targets": {"P2": "water-60"}, "order": "RALIAS",
        })
        ingest_event(desk, {
            "seq": 30, "device": "P2", "kind": "staged", "at": 403,
            "order": "RALIAS", "fields": ["threshold", "sample_period", "mode", "count"],
        })
        migration = next(m for m in duty_snapshot(desk, 403)["migrations"] if m["id"] == "RALIAS")
        device = migration["devices"][0]
        self.assertNotIn("sample_s", device["missing_fields"])
        self.assertEqual(device["state"], "staged_awaiting_report")


class AlertDerivationTests(unittest.TestCase):
    def _desk(self):
        policy = {
            "areas": {"x": {"max_gap": 10_000, "equivalents": ["PX"]}},
            "profiles": {
                "c3": {"code": 1, "sample_s": 90, "threshold": 50, "mode": "consecutive", "count": 3},
                "cont": {"code": 2, "sample_s": 30, "threshold": 40, "mode": "continuous", "duration_s": 600},
            },
        }
        return new_desk({"PX": {"area": ["x"], "short_code": False}}, policy)

    def test_consecutive_three_then_below_recovers(self):
        desk = self._desk()
        ingest_event(desk, {"seq": 1, "device": "PX", "kind": "reported", "at": 0,
                            "rev": "c3", "segment": "s", "after_sample": 0})
        for i, value in enumerate([51, 52, 53], start=1):
            ingest_event(desk, {"seq": i + 1, "device": "PX", "kind": "sample", "at": 90 * i,
                                "segment": "s", "sample_id": i, "rev": "c3", "water_mm": value})
        alert = next(a for a in duty_snapshot(desk, 270)["alerts"] if a.get("derived"))
        self.assertEqual(alert["type"], "consecutive")
        self.assertEqual(alert["state"], "active")

        ingest_event(desk, {"seq": 5, "device": "PX", "kind": "sample", "at": 360,
                            "segment": "s", "sample_id": 4, "rev": "c3", "water_mm": 10})
        alert = next(a for a in duty_snapshot(desk, 360)["alerts"] if a["id"] == alert["id"])
        self.assertEqual(alert["state"], "recovered")

    def test_missing_sample_chain_breaks_continuous_run(self):
        desk = self._desk()
        ingest_event(desk, {"seq": 1, "device": "PX", "kind": "reported", "at": 0,
                            "rev": "cont", "segment": "s", "after_sample": 0})
        seq = 2
        # IDs 1 and 3 jump over missing ID 2; the run after the gap is kept
        # shorter than 600s, so no continuous alert may bridge the hole.
        for sid, at in [(1, 30), (3, 90), (4, 120), (5, 150)]:
            ingest_event(desk, {"seq": seq, "device": "PX", "kind": "sample", "at": at,
                                "segment": "s", "sample_id": sid, "rev": "cont", "water_mm": 99})
            seq += 1
        derived = [a for a in duty_snapshot(desk, 150)["alerts"] if a.get("derived") and a["type"] == "continuous"]
        self.assertEqual(derived, [])

        # A fresh complete 600s chain after the gap is allowed to form a new
        # episode, but it must start after the gap rather than at sample ID 1.
        for sid in range(6, 26):
            at = 150 + (sid - 5) * 30
            ingest_event(desk, {"seq": seq, "device": "PX", "kind": "sample", "at": at,
                                "segment": "s", "sample_id": sid, "rev": "cont", "water_mm": 99})
            seq += 1
        derived = [a for a in duty_snapshot(desk, 780)["alerts"] if a.get("derived") and a["type"] == "continuous"]
        self.assertEqual(len(derived), 1)
        self.assertGreaterEqual(derived[0]["started_at"], 90)


class MigrationAndSimulatorTests(unittest.TestCase):
    def setUp(self):
        self.service = StationService.from_files(ROOT)

    def test_batch_is_staggered_and_simulated_evidence_releases_next(self):
        plan = self.service.create_migration({
            "at": 250,
            "area": "west",
            "profile": "water-50",
            "order": "R8",
            "auto_stagger": False,
            "windows": {"P1": 400, "P2": 410},
        })
        self.assertEqual(plan["decision"], "conditionally_approved")
        decisions = {d["device"]: d["decision"] for d in plan["devices"]}
        self.assertEqual(decisions, {"P1": "go", "P2": "conditional"})

        self.service.advance_simulation({"to": 406})
        release = self.service.release("R8", 406)
        self.assertIn(next(cid for cid in release["released"] if self.service.desk["commands"][cid]["device"] == "P2"), release["released"])

        self.service.advance_simulation({"to": 416})
        migration = next(m for m in self.service.snapshot(416)["migrations"] if m["id"] == "R8")
        states = {d["device"]: d["state"] for d in migration["devices"]}
        self.assertEqual(states["P1"], "complete")
        self.assertEqual(states["P2"], "complete")

    def test_unprotected_area_is_held_for_patrol(self):
        plan = self.service.create_migration({
            "area": "west", "profile": "water-50", "order": "R9",
            "windows": {"P1": 400, "P2": 410},
        })
        self.assertEqual(plan["decision"], "held")
        self.assertTrue(all(d["decision"] == "hold" for d in plan["devices"]))

    def test_third_partial_probe_cannot_be_approved_as_west_equivalent(self):
        with self.assertRaises(Exception):
            self.service.create_migration({
                "at": 250, "area": "west", "targets": {"P3": "water-50"}, "wake_at": 400,
            })

    def test_lost_ack_can_be_redeemed_by_reported_summary(self):
        self.service.fleet.set_behavior("P4", ack_lost=True)
        command = self.service.create_command({
            "id": "ack-loss", "device": "P4", "action": "configure",
            "profile": "water-60", "config": self.service.policy["profiles"]["water-60"],
            "window": [400, 406],
        })
        self.service.advance_simulation({"to": 406})
        self.assertEqual(command["ack"], "lost")
        self.assertEqual(command["status"], "effective_reported")
        report = next(e for e in self.service.desk["events"] if e.get("kind") == "reported" and e.get("command_id") == "ack-loss")
        self.assertEqual(report["rev"], "water-60")

    def test_completed_patrol_releases_area_hold(self):
        plan = self.service.create_migration({
            "area": "west", "profile": "water-50", "order": "RP",
            "windows": {"P1": 500, "P2": 510},
        })
        self.assertEqual(plan["decision"], "held")
        released = self.service.release("RP", {
            "at": 370,
            "patrol": {"area": "west", "valid_for_s": 1000, "result": "no standing water"},
        })
        p1_command = next(
            cid for cid in released["released"]
            if self.service.desk["commands"][cid]["device"] == "P1"
        )
        self.assertTrue(self.service.desk["commands"][p1_command]["dispatch_allowed"])

    def test_rejoin_flushes_old_buffer_before_new_evidence(self):
        self.service.link({"device": "P2", "up": False, "at": 370})
        self.service.advance_simulation({"to": 400})
        self.assertGreaterEqual(len(self.service.fleet.probes["P2"]["buffer"]), 1)
        events = self.service.rejoin({"device": "P2", "at": 410, "new_segment": "s9"})
        kinds = [(e["kind"], e.get("buffered"), e.get("arrived")) for e in events]
        self.assertEqual(kinds[0][0], "link")
        buffered = [e for e in events if e.get("buffered")]
        self.assertTrue(buffered)
        self.assertTrue(all(e["arrived"] >= 410 for e in buffered))
        self.assertTrue(all(e["seq"] > events[0]["seq"] for e in buffered))

    def test_partial_staging_does_not_prove_profile(self):
        self.service.fleet.set_behavior("P2", partial_fields=["threshold"])
        command = self.service.create_command({
            "id": "partial", "device": "P2", "action": "configure",
            "profile": "water-60", "config": self.service.policy["profiles"]["water-60"],
            "window": [400, 406],
        })
        self.service.advance_simulation({"to": 406})
        self.assertEqual(command["status"], "partially_staged")
        migration_like = duty_snapshot(self.service.desk, 406)
        self.assertTrue(any(i["kind"] in {"complete_config_fields", "reported_summary"} for i in migration_like["issues"]))


class ReplayClientTests(unittest.TestCase):
    def test_sync_from_original_bench_server(self):
        from bench import load_scene as bench_scene, make_server, read
        from watchdesk.client import ReplayClient

        rows = bench_scene(ROOT / "observations.ndjson")
        server = make_server(rows, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            service = StationService(read(ROOT / "devices.json"), read(ROOT / "policy.json"), [])
            result = ReplayClient(base).sync_into(service)
            self.assertEqual(result["imported"], 28)
            west = next(a for a in duty_snapshot(service.desk, 362)["areas"] if a["area"] == "west")
            self.assertFalse(west["protected"])
            receipt = ReplayClient(base).post_command("P1", "probe", "client-loop")
            self.assertEqual(receipt["receipt"], "transport-only")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


class HttpTests(unittest.TestCase):
    def test_snapshot_and_migration_http_roundtrip(self):
        service = StationService.from_files(ROOT)
        server = create_server(service, 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(base + "/api/health", timeout=4) as reply:
                self.assertEqual(json.load(reply)["ok"], True)
            with urlopen(base + "/api/snapshot?at=362", timeout=4) as reply:
                snap = json.load(reply)
                self.assertEqual(snap["at"], 362)
                self.assertTrue(any(a["area"] == "west" for a in snap["areas"]))

            body = json.dumps({
                "at": 250, "area": "east", "profile": "water-60",
                "wake_at": 400, "order": "R-HTTP",
            }).encode()
            request = Request(base + "/api/migrations", data=body,
                              headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=4) as reply:
                result = json.load(reply)
                self.assertEqual(reply.status, 201)
                self.assertIn(result["decision"], {"approved", "conditionally_approved"})

            tick = json.dumps({"to": 406}).encode()
            request = Request(base + "/api/sim/advance", data=tick,
                               headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=4) as reply:
                self.assertEqual(reply.status, 200)
                self.assertGreater(json.load(reply)["created"], 0)

            with urlopen(base + "/events", timeout=4) as reply:
                legacy = json.load(reply)
                self.assertEqual(len(legacy["events"]), 16)
                self.assertEqual(legacy["cursor"], 16)
            with self.assertRaises(HTTPError) as error:
                urlopen(base + "/events?limit=0", timeout=4)
            self.assertEqual(error.exception.code, 400)

            rejected_body = json.dumps({
                "at": 250, "area": "west", "targets": {"P3": "water-50"}, "wake_at": 400,
            }).encode()
            request = Request(base + "/api/migrations", data=rejected_body,
                              headers={"Content-Type": "application/json"}, method="POST")
            with urlopen(request, timeout=4) as reply:
                rejected = json.load(reply)
                self.assertEqual(reply.status, 200)
                self.assertEqual(rejected["decision"], "rejected")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
