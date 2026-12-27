import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from monitor_reliability_rev3_fixed import (
    ConcurrentUpdate, Monitor, snapshot_from_github, strict_json_loads)
from event_schema_fixed import can_transition, validate_event

C, T, S = "a" * 40, "c" * 40, "b" * 40


def snap(entries=None):
    return {"commit": C, "tree": T, "truncated": False,
            "entries": entries or [{"path": "a.md", "sha": S}]}


def event(**kw):
    e = {"event_id": "1", "parent_event_id": None, "task_id": "t",
         "actor": "muse", "recipient": "chatgpt",
         "artifact_sha256": "a" * 64, "base_commit": C,
         "timestamp": "2026-12-27T00:00:00Z", "schema_version": 1,
         "idempotency_key": "k", "state": "requested"}
    e.update(kw)
    return e


class MonitorFixed(unittest.TestCase):
    def test_401_latch_and_backslash(self):
        m = Monitor()
        m.process(401, "", "t", "r", C, T)
        self.assertTrue(m.process(200, json.dumps(snap()), "t", "r", C, T)["latched"])
        s = snap([{"path": "a\\b.md", "sha": S}])
        self.assertEqual(Monitor().process(
            200, json.dumps(s), "t", "r", C, T)["status"], "integrity_error")

    def test_duplicate_keys_and_non_finite_rejected(self):
        body = ('{"commit":"%s","commit":"%s","tree":"%s",'
                '"truncated":false,"entries":[{"path":"a.md","sha":"%s"}]}'
                % (C, C, T, S))
        self.assertEqual(Monitor().process(
            200, body, "t", "r", C, T)["status"], "parse_error")
        body2 = json.dumps(snap())[:-1] + ',"x":NaN}'
        self.assertEqual(Monitor().process(
            200, body2, "t", "r", C, T)["status"], "parse_error")
        with self.assertRaises(ValueError):
            strict_json_loads('{"a":1,"a":2}')

    def test_entry_reorder_is_unchanged(self):
        e1 = [{"path": "a.md", "sha": S}, {"path": "b.md", "sha": S}]
        m = Monitor()
        self.assertEqual(m.process(200, json.dumps(snap(e1)), "t", "r", C, T)["status"],
                         "baseline_initialized")
        self.assertEqual(m.process(200, json.dumps(snap(e1[::-1])), "t", "r", C, T)["status"],
                         "unchanged")

    def test_trusted_ids_required(self):
        for args in [(None, T), (C, None), (None, None)]:
            r = Monitor().process(200, json.dumps(snap()), "t", "r", *args)
            self.assertEqual(r["status"], "integrity_error")

    def test_nested_state_corruption_rejected(self):
        for refs in [{"r": "oops"}, {"r": {"last_good": None, "latched": 1,
                                           "last_failure": None}},
                     {"r": {"last_good": {"x": 1}, "latched": False,
                            "last_failure": None}}]:
            with tempfile.TemporaryDirectory() as d:
                p = os.path.join(d, "s.json")
                with open(p, "w") as f:
                    json.dump({"schema": 1, "refs": refs}, f)
                with self.assertRaises(ValueError):
                    Monitor(p)

    def test_cas_prevents_lost_update(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            m1, m2 = Monitor(p), Monitor(p)
            m1.process(200, json.dumps(snap()), "t", "r1", C, T)
            with self.assertRaises(ConcurrentUpdate):
                m2.process(200, json.dumps(snap()), "t", "r2", C, T)
            # the first writer's state is intact on disk
            self.assertIn("r1", Monitor(p).state["refs"])

    def test_persistence_failure_latches_across_restart(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            m = Monitor(p)
            with mock.patch("monitor_reliability_rev3_fixed.os.replace",
                            side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    m.process(401, "", "t", "r", C, T)
            m2 = Monitor(p)  # restart: sidecar marker keeps the latch
            self.assertTrue(m2.process(
                200, json.dumps(snap()), "t", "r", C, T)["latched"])

    def test_boolean_clearance_rejected_structured_accepted(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            m = Monitor(p)
            m.process(401, "", "t", "r", C, T)
            with self.assertRaises(PermissionError):
                m.clear_latch("r", clearance=True)
            with self.assertRaises(PermissionError):
                m.clear_latch("r", clearance={"ref": "other",
                                              "human_id": "h", "reason": "ok",
                                              "cleared_at": "2026-12-27T00:00:00Z"})
            m.clear_latch("r", clearance={"ref": "r", "human_id": "h",
                                          "reason": "reviewed",
                                          "cleared_at": "2026-12-27T00:00:00Z"})
            self.assertEqual(m.process(200, json.dumps(snap()), "t", "r", C, T)["status"],
                             "baseline_initialized")
            self.assertFalse(Monitor(p).state["refs"]["r"]["latched"])

    def test_github_adapter_pure(self):
        meta = {"sha": C, "commit": {"tree": {"sha": T}}}
        tree = {"sha": T, "truncated": False,
                "tree": [{"path": "b.md", "sha": S, "type": "blob"},
                         {"path": "a.md", "sha": S, "type": "blob"}]}
        out = snapshot_from_github(meta, tree)
        self.assertEqual([e["path"] for e in out["entries"]], ["a.md", "b.md"])
        for bad in [dict(tree, truncated=True), dict(tree, sha="d" * 40),
                    dict(tree, tree=[{"path": "../x", "sha": S, "type": "blob"}])]:
            with self.assertRaises(ValueError):
                snapshot_from_github(meta, bad)


class EventFixed(unittest.TestCase):
    def test_valid_and_transitions(self):
        self.assertEqual(validate_event(event()), [])
        self.assertTrue(can_transition("requested", "claimed"))
        self.assertFalse(can_transition("requested", "submitted"))

    def test_spoof_and_format_holes_closed(self):
        errs = validate_event(event(actor="human", recipient="human",
                                    base_commit="zzz", timestamp="nope",
                                    schema_version="x"))
        for k in ("reserved_actor_label", "actor_equals_recipient",
                  "bad_base_commit", "bad_timestamp", "bad_schema_version"):
            self.assertIn(k, errs)

    def test_duplicates_parent_expiry(self):
        self.assertIn("duplicate_event_id",
                      validate_event(event(), seen_ids={"1"}))
        self.assertIn("duplicate_idempotency_key",
                      validate_event(event(), seen_idempotency_keys={"k"}))
        self.assertIn("unknown_parent",
                      validate_event(event(parent_event_id="9"),
                                     parent_ids={"1"}))
        self.assertIn("self_parent",
                      validate_event(event(parent_event_id="1")))
        now = datetime(2026, 12, 28, tzinfo=timezone.utc)
        self.assertIn("expired", validate_event(
            event(expires_at="2026-12-27T12:00:00Z"), now=now))


if __name__ == "__main__":
    unittest.main()
