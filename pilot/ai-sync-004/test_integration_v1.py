"""Synthetic end-to-end tests for integration_v1 (no network, no writes
outside temp dirs)."""
import hashlib
import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timezone

from integration_v1 import IntegrationPipeline
from monitor_reliability_rev4 import Monitor
from supervisor_p1_rev2 import Scope, Supervisor
from validator_v5_rev2 import fingerprint

HEAD, TREE, BLOB = "f" * 40, "c" * 40, "b" * 40
INCIDENT = "a" * 64
REF = "refs/heads/sandbox-v07"
PATH = "pilot/ai-sync-004/integration_v1.py"
SCOPE = Scope("b115a025-netizen/ai-collaboration-hub", REF, PATH,
              "create_new_file")
FILES = {PATH: b"synthetic artifact\n"}
MANIFEST = [{"path": PATH, "length": len(FILES[PATH]),
             "sha256": hashlib.sha256(FILES[PATH]).hexdigest()}]
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
AUTH = {"requested": "chatgpt", "claimed": "muse", "submitted": "muse"}


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class ReplayStore:
    def __init__(self):
        self.claimed, self.lock = set(), threading.Lock()

    def claim_nonce(self, nonce):
        with self.lock:
            if nonce in self.claimed:
                return False
            self.claimed.add(nonce)
            return True


def events(**sub_over):
    root = {"event_id": "ev-1", "parent_event_id": None,
            "parent_fingerprint": None, "task_id": "task-1",
            "actor": "chatgpt", "recipient": "muse", "owner": "muse",
            "reviewer": None, "artifact_sha256": "b" * 64,
            "base_commit": HEAD, "timestamp": "2027-01-01T11:00:00+00:00",
            "schema_version": 5, "idempotency_key": "k-1",
            "state": "requested", "repair_round": 0, "manifest": None,
            "expires_at": None}
    claimed = dict(root, event_id="ev-2", parent_event_id="ev-1",
                   parent_fingerprint=fingerprint(root), actor="muse",
                   recipient="chatgpt", state="claimed",
                   idempotency_key="k-2",
                   timestamp="2027-01-01T11:05:00+00:00",
                   expires_at="2027-01-01T13:00:00+00:00")
    submitted = dict(claimed, event_id="ev-3", parent_event_id="ev-2",
                     parent_fingerprint=fingerprint(claimed),
                     state="submitted", idempotency_key="k-3",
                     manifest=MANIFEST,
                     artifact_sha256=fingerprint(MANIFEST),
                     timestamp="2027-01-01T11:10:00+00:00",
                     expires_at=None)
    submitted.update(sub_over)
    return root, claimed, submitted


def observation(status=200, body=None):
    if body is None:
        body = json.dumps({"commit": HEAD, "tree": TREE,
                           "truncated": False,
                           "entries": [{"path": "pilot/ai-sync-004/request.md", "sha": BLOB}]})
    return {"status_code": status, "body": body, "timestamp": "t",
            "ref": REF, "expected_commit": HEAD, "expected_tree": TREE}


class Harness:
    def __init__(self, test, attest=True, sink=None):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        monitor = Monitor(os.path.join(self.dir.name, "s.json"))
        monitor.initialize(lambda a, c: True)
        self.clock = Clock()
        self.supervisor = Supervisor(verifier=lambda c: True,
                                     replay_store=ReplayStore(),
                                     clock=self.clock)
        self.pipe = IntegrationPipeline(monitor, self.supervisor, SCOPE,
                                        HEAD, INCIDENT, record_sink=sink)
        self._nonce = 0
        if attest:
            assert self.attest()

    def attest(self):
        self._nonce += 1
        return self.pipe.attest({
            "kind": "fresh_attestation",
            "session_id": self.supervisor.session_id, "head": HEAD,
            "scope": SCOPE.as_dict(), "incident_fingerprint": INCIDENT,
            "reconciled_incidents": [INCIDENT],
            "monitor_status": "healthy",
            "nonce": f"nonce-{self._nonce:020d}",
            "expires_at": self.clock.now + 60})

    def run(self, obs=None, ev=None, files=None, auth=None):
        root, claimed, submitted = ev or events()
        return self.pipe.run(
            observation=obs or observation(), root=root, claimed=claimed,
            submitted=submitted,
            artifact_files=FILES if files is None else files,
            permitted_paths={PATH},
            authenticated_actors=AUTH if auth is None else auth, now=NOW)


class IntegrationV1Tests(unittest.TestCase):
    def test_happy_path_recorded_awaiting_review(self):
        h = Harness(self)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("recorded", "record"))
        self.assertEqual(r.record["status"], "submitted_awaiting_review")
        self.assertEqual(r.record["human_final_approval"],
                         "pending_after_independent_review")
        self.assertEqual(r.human_interventions_during_run, 0)
        self.assertEqual(len(h.pipe.records), 1)

    def test_fetch_failure_denies_and_latches_supervisor(self):
        h = Harness(self)
        r = h.run(obs=observation(status=429, body=""))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))
        self.assertEqual(h.pipe.records, [])
        # Supervisor latched: even a later good run needs re-attestation.
        r2 = h.run()
        self.assertEqual((r2.status, r2.stage), ("denied", "permit"))

    def test_validation_failure_denies_without_permit(self):
        h = Harness(self)
        r = h.run(files={PATH: b"tampered"})
        self.assertEqual((r.status, r.stage), ("denied", "validate"))
        self.assertIn("manifest_bytes_mismatch", r.reason)
        self.assertFalse(r.permit_spent)
        self.assertEqual(h.pipe.records, [])
        # Permit not consumed/latched: corrected run still succeeds.
        # (Snapshot now unchanged would be no_work, so use fresh harness
        # semantics check via supervisor directly.)
        self.assertIsNotNone(h.supervisor.issue_permit(
            HEAD, SCOPE, INCIDENT, "healthy"))

    def test_no_attestation_no_permit(self):
        h = Harness(self, attest=False)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "permit"))
        self.assertEqual(h.pipe.records, [])

    def test_duplicate_submission_processed_once(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        r = h.run()
        self.assertEqual(r.status, "duplicate")
        self.assertEqual(len(h.pipe.records), 1)

    def test_concurrent_duplicate_exactly_one_record(self):
        h = Harness(self)
        results = []
        threads = [threading.Thread(
            target=lambda: results.append(h.run().status))
            for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("recorded"), 1)
        self.assertEqual(len(h.pipe.records), 1)

    def test_unchanged_snapshot_is_no_work(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        root, claimed, submitted = events()
        submitted = dict(submitted, event_id="ev-9",
                         idempotency_key="k-9")
        r = h.run(ev=(root, claimed, submitted))
        self.assertEqual(r.status, "no_work")
        self.assertEqual(len(h.pipe.records), 1)

    def test_wrong_authenticated_actor_denied(self):
        h = Harness(self)
        r = h.run(auth=dict(AUTH, submitted="chatgpt"))
        self.assertEqual((r.status, r.stage), ("denied", "validate"))
        self.assertEqual(h.pipe.records, [])

    def test_scope_path_binding_denied_before_permit(self):
        h = Harness(self)
        r = h.run(files={"pilot/ai-sync-004/other.py": b"x"})
        self.assertEqual((r.status, r.stage), ("denied", "binding"))
        self.assertFalse(r.permit_spent)

    def test_malformed_submitted_denies_not_crashes(self):
        h = Harness(self)
        root, claimed, submitted = events()
        r = h.run(ev=(root, claimed, dict(submitted, event_id=["x"])))
        self.assertEqual(r.status, "denied")
        self.assertEqual(h.pipe.records, [])

    def test_ref_mismatch_denied(self):
        h = Harness(self)
        obs = observation(); obs["ref"] = "refs/heads/main"
        r = h.run(obs=obs)
        self.assertEqual((r.status, r.stage), ("denied", "binding"))

    def test_existing_artifact_path_denied(self):
        h = Harness(self)
        body = json.dumps({"commit": HEAD, "tree": TREE,
                           "truncated": False,
                           "entries": [{"path": PATH, "sha": BLOB}]})
        r = h.run(obs=observation(body=body))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))
        self.assertFalse(r.permit_spent)

    def test_record_sink_failure_spends_permit_no_retry(self):
        def bad_sink(record):
            raise OSError("disk full")
        h = Harness(self, sink=bad_sink)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "record"))
        self.assertTrue(r.permit_spent)
        self.assertEqual(h.pipe.records, [])
        self.assertEqual(h.run().status, "duplicate")  # no second permit


if __name__ == "__main__":
    unittest.main()
