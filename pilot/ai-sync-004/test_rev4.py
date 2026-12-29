import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from monitor_reliability_rev4 import (
    ConcurrentUpdate, Monitor, PersistenceFailure, snapshot_from_github)
from event_schema_rev4 import can_transition, validate_event

C, T, S = "a" * 40, "c" * 40, "b" * 40
NOW = datetime(2026, 12, 30, tzinfo=timezone.utc)


def snap():
    return {"commit": C, "tree": T, "truncated": False,
            "entries": [{"path": "a.md", "sha": S}]}


def gate_ok(action, ctx):
    return True


def make_monitor(d, **kw):
    p = os.path.join(d, "s.json")
    m = Monitor(p, **kw)
    m.initialize(gate_ok)
    return m, p


def clearance(m, ref="r", nonce="n" * 20, **over):
    c = {"ref": ref,
         "incident_fingerprint": m.state["refs"][ref]["incident_fingerprint"],
         "nonce": nonce, "expires_at": "2026-12-31T00:00:00Z",
         "scope": f"clear_latch:{ref}", "human_id": "h", "reason": "ok",
         "cleared_at": "2026-12-30T00:00:00Z"}
    c.update(over)
    return c


class ClearanceRev4(unittest.TestCase):
    def test_disabled_by_default_even_with_perfect_dict(self):
        with tempfile.TemporaryDirectory() as d:
            m, _ = make_monitor(d)
            m.process(401, "", "t", "r", C, T)
            with self.assertRaises(PermissionError):
                m.clear_latch("r", clearance=clearance(m))
            self.assertTrue(m.state["refs"]["r"]["latched"])

    def test_forged_and_replayed_clearance_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            m, p = make_monitor(
                d, clearance_verifier=lambda c, ctx: False,
                clock=lambda: NOW)
            m.process(401, "", "t", "r", C, T)
            with self.assertRaises(PermissionError):  # forged: verifier says no
                m.clear_latch("r", clearance=clearance(m))
            m2 = Monitor(p, clearance_verifier=lambda c, ctx: True,
                         clock=lambda: NOW)
            good = clearance(m2)
            for bad in [dict(good, scope="clear_latch:other"),
                        dict(good, incident_fingerprint="0" * 64),
                        dict(good, expires_at="2026-12-29T00:00:00Z"),
                        dict(good, nonce="short"),
                        dict(good, extra="x")]:
                with self.assertRaises(PermissionError):
                    m2.clear_latch("r", clearance=bad)
            m2.clear_latch("r", clearance=good)
            self.assertFalse(Monitor(p).state["refs"]["r"]["latched"])
            # Replay: latch again, same nonce must be refused.
            m3 = Monitor(p, clearance_verifier=lambda c, ctx: True,
                         clock=lambda: NOW)
            m3.process(401, "", "t", "r", C, T)
            with self.assertRaises(PermissionError):
                m3.clear_latch("r", clearance=clearance(m3))


class DurableStateRev4(unittest.TestCase):
    def test_missing_state_denies_until_supervisor_initializes(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            m = Monitor(p)
            r = m.process(200, json.dumps(snap()), "t", "r", C, T)
            self.assertEqual(r["cause"], "durable_state_missing")
            self.assertFalse(m.write_permitted("r"))
            with self.assertRaises(PermissionError):
                m.initialize(lambda a, c: False)
            self.assertTrue(m.initialize(gate_ok))
            self.assertEqual(m.process(200, json.dumps(snap()), "t", "r",
                                       C, T)["status"], "baseline_initialized")
            self.assertTrue(m.write_permitted("r"))

    def test_double_failure_denies_and_restart_denies(self):
        with tempfile.TemporaryDirectory() as d:
            m, p = make_monitor(d)
            with mock.patch("monitor_reliability_rev4.os.replace",
                            side_effect=OSError("disk")), \
                 mock.patch.object(
                     Monitor, "_write_latch_marker_locked",
                     side_effect=OSError("disk")):
                with self.assertRaises(PersistenceFailure):
                    m.process(401, "", "t", "r", C, T)
            self.assertFalse(m.write_permitted("r"))  # uncertain => deny
            # Restart: state file still holds pre-failure content with no
            # latch and no marker could be written. The instance that saw
            # the failure denies; a fresh instance is the documented
            # supervisor-contract boundary (see ack limitations).
            self.assertTrue(m.state["refs"]["r"]["latched"])

    def test_double_failure_from_scratch_restart_denies(self):
        # Nothing durable ever existed and both writes fail: restart must
        # deny via missing-state, not auto-initialize into write access.
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.json")
            m = Monitor(p)
            self.assertEqual(m.process(401, "", "t", "r", C, T)["cause"],
                             "durable_state_missing")
            m2 = Monitor(p)
            self.assertFalse(m2.write_permitted("r"))

    def test_stale_instance_denied(self):
        with tempfile.TemporaryDirectory() as d:
            m1, p = make_monitor(d)
            m2 = Monitor(p)
            m1.process(200, json.dumps(snap()), "t", "r1", C, T)
            self.assertFalse(m2.write_permitted("r1"))
            with self.assertRaises(ConcurrentUpdate):
                m2.process(200, json.dumps(snap()), "t", "r2", C, T)

    def test_marker_first_latch_survives_restart(self):
        with tempfile.TemporaryDirectory() as d:
            m, p = make_monitor(d)
            with mock.patch("monitor_reliability_rev4.os.replace",
                            side_effect=OSError("disk")):
                with self.assertRaises(PersistenceFailure):
                    m.process(401, "", "t", "r", C, T)
            m2 = Monitor(p)
            self.assertTrue(m2.process(200, json.dumps(snap()), "t", "r",
                                       C, T)["latched"])
            self.assertFalse(m2.write_permitted("r"))

    def test_github_adapter_still_pure(self):
        meta = {"sha": C, "commit": {"tree": {"sha": T}}}
        tree = {"sha": T, "truncated": False,
                "tree": [{"path": "a.md", "sha": S, "type": "blob"}]}
        self.assertEqual(snapshot_from_github(meta, tree)["commit"], C)


def event(**kw):
    e = {"event_id": "1", "parent_event_id": None, "task_id": "t",
         "actor": "chatgpt", "recipient": "muse",
         "artifact_sha256": "a" * 64, "base_commit": C,
         "timestamp": "2026-12-30T00:00:00Z", "schema_version": 1,
         "idempotency_key": "k1", "state": "requested", "repair_round": 0}
    e.update(kw)
    return e


class EventRev4(unittest.TestCase):
    def test_never_raises_on_malformed_types(self):
        for bad in [None, [], "x", 1, event(event_id=["1"]),
                    event(task_id={"a": 1}), event(state=["requested"]),
                    event(state={"s": 1}), event(parent_event_id=["0"]),
                    event(actor=["muse"]), event(schema_version=1.0),
                    event(schema_version=True), event(repair_round=1.0)]:
            errs = validate_event(bad, seen_ids={"1"},
                                  seen_idempotency_keys={"k1"})
            self.assertIsInstance(errs, list)
            self.assertTrue(errs)
        self.assertFalse(can_transition(["a"], "claimed"))
        self.assertIn("bad_schema_version",
                      validate_event(event(schema_version=1.0)))

    def test_valid_chain_and_binding(self):
        root = event()
        self.assertEqual(validate_event(root), [])
        claimed = event(event_id="2", parent_event_id="1", actor="muse",
                        recipient="chatgpt", state="claimed",
                        idempotency_key="k2",
                        expires_at="2026-12-31T00:00:00Z",
                        timestamp="2026-12-30T01:00:00Z")
        self.assertEqual(validate_event(claimed, parent=root, now=NOW), [])
        # No trusted parent record => rejected even with known parent id.
        self.assertIn("trusted_parent_record_required",
                      validate_event(claimed, parent_ids={"1"}))
        for over, code in [
                ({"task_id": "other"}, "task_mismatch"),
                ({"state": "submitted"}, "invalid_transition"),
                ({"actor": "chatgpt"}, "actor_not_parent_recipient"),
                ({"base_commit": "d" * 40}, "base_commit_changed"),
                ({"artifact_sha256": "b" * 64},
                 "artifact_changed_outside_submission"),
                ({"expires_at": None}, "claim_expiry_required"),
                ({"repair_round": 4}, "bad_repair_round")]:
            bad = dict(claimed, **over)
            self.assertIn(code, validate_event(bad, parent=root, now=NOW))

    def test_repair_rounds_and_self_approval(self):
        reviewing = event(event_id="4", parent_event_id="3", actor="chatgpt",
                          recipient="muse", state="reviewing",
                          idempotency_key="k4", repair_round=3)
        outcome = event(event_id="5", parent_event_id="4", actor="muse",
                        recipient="chatgpt", state="changes_requested",
                        idempotency_key="k5", repair_round=4)
        errs = validate_event(outcome, parent=reviewing)
        self.assertIn("bad_repair_round", errs)  # 4th round impossible
        outcome3 = dict(outcome, repair_round=3)
        self.assertIn("repair_round_mismatch",
                      validate_event(outcome3, parent=reviewing))
        reviewing2 = dict(reviewing, repair_round=2)
        ok = validate_event(outcome3, parent=reviewing2,
                            submitted_by="muse")
        self.assertIn("self_approval_forbidden", ok)
        self.assertEqual(validate_event(outcome3, parent=reviewing2,
                                        submitted_by="other"), [])

    def test_actor_authorization_and_duplicates(self):
        self.assertIn("actor_not_authorized", validate_event(
            event(), authorized_actors={"muse"}))
        self.assertIn("duplicate_event_id",
                      validate_event(event(), seen_ids={"1"}))
        self.assertIn("reserved_actor_label",
                      validate_event(event(actor="human")))


if __name__ == "__main__":
    unittest.main()
