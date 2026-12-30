"""Synthetic tests: P1 supervisor + P3 validator v5. Stdlib only."""
import hashlib
import threading
import unittest
from dataclasses import replace

from supervisor_p1 import Permit, Supervisor
from validator_v5 import fingerprint, parse_event_json, validate_event

HEAD = "f" * 40
INCIDENT = "a" * 64
SCOPE = "write:pilot/ai-sync-004/new-files"


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def make_supervisor(clock=None, verifier=None):
    clock = clock or Clock()
    if verifier is None:
        verifier = lambda claim: True
    return Supervisor(verifier=verifier, clock=clock), clock


def issue(sup):
    return sup.issue_permit({"session_id": sup.session_id}, HEAD, SCOPE,
                            INCIDENT, "healthy")


class SupervisorTests(unittest.TestCase):
    def test_happy_path_single_use_then_replay_denied(self):
        sup, _ = make_supervisor()
        permit = issue(sup)
        self.assertIsNotNone(permit)
        self.assertTrue(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_restart_default_deny_old_permit(self):
        sup, clock = make_supervisor()
        permit = issue(sup)
        restarted, _ = make_supervisor(clock=clock)  # new session, no permits
        self.assertNotEqual(restarted.session_id, sup.session_id)
        self.assertFalse(
            restarted.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_stale_expired_permit_denied(self):
        sup, clock = make_supervisor()
        permit = sup.issue_permit({"session_id": sup.session_id}, HEAD,
                                  SCOPE, INCIDENT, "healthy", ttl=10)
        clock.now += 11
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_simultaneous_consumers_exactly_one_wins(self):
        sup, _ = make_supervisor()
        permit = issue(sup)
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(
                sup.consume_permit(permit, HEAD, SCOPE, "healthy")))
            for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)

    def test_double_failure_old_healthy_state_latches_until_reconciled(self):
        # Old healthy state exists, both storages fail, process restarts:
        # the new supervisor knows no permit and, once the failure is
        # reported, issues nothing until trusted reconciliation.
        sup, clock = make_supervisor()
        old_permit = issue(sup)
        restarted, _ = make_supervisor(clock=clock)
        self.assertFalse(
            restarted.consume_permit(old_permit, HEAD, SCOPE, "healthy"))
        self.assertTrue(restarted.report_failure(
            "persistence_failure", INCIDENT, all_storage_failed=True))
        self.assertIsNone(issue(restarted))
        clearance = {"incident_fingerprint": INCIDENT,
                     "scope": f"reconcile:{INCIDENT}",
                     "nonce": "n" * 20, "expires_at": clock.now + 60}
        self.assertTrue(restarted.reconcile(clearance))
        self.assertIsNotNone(issue(restarted))
        # Nonce replay after a second latch is denied.
        restarted.report_failure("persistence_failure", INCIDENT,
                                 all_storage_failed=True)
        self.assertFalse(restarted.reconcile(clearance))

    def test_forged_clearance_and_unverified_session_denied(self):
        clock = Clock()
        sup, _ = make_supervisor(clock=clock,
                                 verifier=lambda claim: False)
        self.assertIsNone(issue(sup))  # session not independently verified
        sup2, _ = make_supervisor(clock=clock)
        sup2._verifier = lambda claim: False
        sup2.report_failure("monitor_crash", INCIDENT)
        forged = {"incident_fingerprint": INCIDENT,
                  "scope": f"reconcile:{INCIDENT}",
                  "nonce": "x" * 20, "expires_at": clock.now + 60}
        self.assertFalse(sup2.reconcile(forged))
        self.assertIsNone(issue(sup2))

    def test_unavailable_supervisor_and_unhealthy_monitor_deny(self):
        sup, _ = make_supervisor()
        permit = issue(sup)
        sup.set_available(False)
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))
        self.assertIsNone(issue(sup))
        sup.set_available(True)
        for status in ("crashed", "timeout", "unknown", None):
            self.assertFalse(
                sup.consume_permit(permit, HEAD, SCOPE, status))
            self.assertIsNone(sup.issue_permit(
                {"session_id": sup.session_id}, HEAD, SCOPE, INCIDENT,
                status))
        self.assertTrue(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_head_scope_wildcard_and_forged_permit_denied(self):
        sup, _ = make_supervisor()
        permit = issue(sup)
        self.assertFalse(sup.consume_permit(permit, "e" * 40, SCOPE,
                                            "healthy"))
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE + "2",
                                            "healthy"))
        self.assertIsNone(sup.issue_permit(
            {"session_id": sup.session_id}, HEAD, "write:*", INCIDENT,
            "healthy"))
        forged = replace(permit, permit_id="0" * 32)
        self.assertFalse(sup.consume_permit(forged, HEAD, SCOPE, "healthy"))
        self.assertFalse(sup.consume_permit({"permit_id": permit.permit_id},
                                            HEAD, SCOPE, "healthy"))
        self.assertTrue(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))


def root_event(**over):
    e = {"event_id": "ev-1", "parent_event_id": None,
         "parent_fingerprint": None, "task_id": "task-1",
         "actor": "chatgpt", "recipient": "muse",
         "artifact_sha256": "b" * 64, "base_commit": HEAD,
         "timestamp": "2026-12-30T10:00:00+09:00", "schema_version": 5,
         "idempotency_key": "k-1", "state": "requested",
         "repair_round": 0, "manifest": None}
    e.update(over)
    return e


def child(parent, **over):
    e = root_event(event_id="ev-2", parent_event_id=parent["event_id"],
                   parent_fingerprint=fingerprint(parent),
                   actor=parent["recipient"], recipient="chatgpt",
                   timestamp="2026-12-30T10:05:00+09:00",
                   idempotency_key="k-2", state="claimed",
                   expires_at="2026-12-30T11:00:00+09:00")
    e.update(over)
    return e


MANIFEST = [{"path": "a.py", "length": 3,
             "sha256": hashlib.sha256(b"abc").hexdigest()},
            {"path": "b.md", "length": 0,
             "sha256": hashlib.sha256(b"").hexdigest()}]


class ValidatorV5Tests(unittest.TestCase):
    def test_valid_root_and_child(self):
        root = root_event()
        self.assertEqual(validate_event(root), [])
        self.assertEqual(validate_event(child(root), parent=root), [])

    def test_rev4_downgrade_rejected(self):
        self.assertIn("bad_schema_version_no_downgrade",
                      validate_event(root_event(schema_version=1)))
        root = root_event()
        rev4_parent = dict(root, schema_version=1)
        errs = validate_event(child(rev4_parent), parent=rev4_parent)
        self.assertIn("parent_not_v5_no_downgrade", errs)

    def test_parent_fingerprint_mandatory_and_bound(self):
        root = root_event()
        self.assertIn("parent_fingerprint_required", validate_event(
            child(root, parent_fingerprint=None), parent=root))
        swapped = dict(root, recipient="someone-else")
        self.assertIn("parent_fingerprint_mismatch", validate_event(
            child(root), parent=swapped))

    def test_submission_manifest_binding(self):
        root = root_event()
        claimed = child(root)
        submitted = child(claimed, event_id="ev-3", state="submitted",
                          actor="chatgpt", recipient="muse",
                          idempotency_key="k-3", manifest=MANIFEST,
                          artifact_sha256=fingerprint(MANIFEST))
        submitted.pop("expires_at")
        self.assertEqual(validate_event(submitted, parent=claimed), [])
        wrong = dict(submitted, artifact_sha256="c" * 64)
        self.assertIn("artifact_not_manifest_hash",
                      validate_event(wrong, parent=claimed))

    def test_manifest_duplicate_path_and_order_rejected(self):
        root = root_event()
        claimed = child(root)
        base = child(claimed, event_id="ev-3", state="submitted",
                     actor="chatgpt", recipient="muse", idempotency_key="k-3")
        base.pop("expires_at")
        for manifest, label in (
                ([MANIFEST[0], MANIFEST[0]], "duplicate_manifest_path"),
                ([dict(MANIFEST[0], path="../evil.py")],
                 "bad_manifest_path"),
                ([dict(MANIFEST[0], path="/abs.py")], "bad_manifest_path"),
                ([dict(MANIFEST[0], path="a\\b.py")], "bad_manifest_path"),
                (list(reversed(MANIFEST)),
                 "manifest_not_canonical_order"),
                ([dict(MANIFEST[0], length=True)], "bad_manifest_length")):
            e = dict(base, manifest=manifest,
                     artifact_sha256=fingerprint(manifest))
            self.assertIn(label, validate_event(e, parent=claimed), label)

    def test_duplicate_json_keys_and_nonfinite_rejected(self):
        self.assertIsNone(parse_event_json('{"a": 1, "a": 2}'))
        self.assertIsNone(parse_event_json('{"a": NaN}'))
        self.assertEqual(parse_event_json('{"a": 1}'), {"a": 1})

    def test_never_raises_and_self_approval(self):
        for bad in (None, [], "x", 5, {"state": ["claimed"]},
                    root_event(schema_version=True),
                    root_event(manifest=[{"path": 1}])):
            self.assertIsInstance(validate_event(bad), list)
        root = root_event()
        claimed = child(root)
        submitted = child(claimed, event_id="ev-3", state="submitted",
                          actor="chatgpt", recipient="muse",
                          idempotency_key="k-3", manifest=MANIFEST,
                          artifact_sha256=fingerprint(MANIFEST))
        submitted.pop("expires_at")
        reviewing = child(submitted, event_id="ev-4", state="reviewing",
                          actor="muse", recipient="chatgpt",
                          idempotency_key="k-4",
                          artifact_sha256=fingerprint(MANIFEST))
        reviewing.pop("expires_at")
        pending = child(reviewing, event_id="ev-5",
                        state="human_approval_pending", actor="chatgpt",
                        recipient="muse", idempotency_key="k-5",
                        artifact_sha256=fingerprint(MANIFEST))
        pending.pop("expires_at")
        self.assertIn("self_approval_forbidden", validate_event(
            pending, parent=reviewing, submitted_by="chatgpt"))


if __name__ == "__main__":
    unittest.main()
