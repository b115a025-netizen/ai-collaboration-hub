"""Synthetic tests for integration_v4: v2-equivalent 24 + v4 ledger regressions.
No network, no writes outside temp dirs."""
import hashlib, json, os, random, tempfile, threading, unittest
from datetime import datetime, timezone

from integration_v4 import IntegrationPipeline
from monitor_reliability_rev4 import Monitor
from supervisor_p1_rev2 import Scope, Supervisor
from validator_v5_rev2 import fingerprint

HEAD, TREE, BLOB = "f"*40, "c"*40, "b"*40
INCIDENT, REF = "a"*64, "refs/heads/sandbox-v07"
PATH = "pilot/ai-sync-004/integration_v4.py"
SCOPE = Scope("b115a025-netizen/ai-collaboration-hub", REF, PATH,
              "create_new_file")
FILES = {PATH: b"synthetic artifact\n"}
MANIFEST = [{"path": PATH, "length": len(FILES[PATH]),
             "sha256": hashlib.sha256(FILES[PATH]).hexdigest()}]
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
AUTH = {"requested": "chatgpt", "claimed": "muse", "submitted": "muse"}


class Clock:
    def __init__(self): self.now = 1_000_000.0
    def __call__(self): return self.now


class ReplayStore:
    def __init__(self): self.claimed, self.lock = set(), threading.Lock()
    def claim_nonce(self, nonce):
        with self.lock:
            if nonce in self.claimed: return False
            self.claimed.add(nonce); return True


def events(prefix="ev", task="task-1", **sub_over):
    root = {"event_id": f"{prefix}-1", "parent_event_id": None,
            "parent_fingerprint": None, "task_id": task,
            "actor": "chatgpt", "recipient": "muse", "owner": "muse",
            "reviewer": None, "artifact_sha256": "b"*64,
            "base_commit": HEAD, "timestamp": "2027-01-01T11:00:00+00:00",
            "schema_version": 5, "idempotency_key": f"{prefix}-k1",
            "state": "requested", "repair_round": 0, "manifest": None,
            "expires_at": None}
    claimed = dict(root, event_id=f"{prefix}-2",
                   parent_event_id=f"{prefix}-1",
                   parent_fingerprint=fingerprint(root), actor="muse",
                   recipient="chatgpt", state="claimed",
                   idempotency_key=f"{prefix}-k2",
                   timestamp="2027-01-01T11:05:00+00:00",
                   expires_at="2027-01-01T13:00:00+00:00")
    submitted = dict(claimed, event_id=f"{prefix}-3",
                     parent_event_id=f"{prefix}-2",
                     parent_fingerprint=fingerprint(claimed),
                     state="submitted", idempotency_key=f"{prefix}-k3",
                     manifest=MANIFEST,
                     artifact_sha256=fingerprint(MANIFEST),
                     timestamp="2027-01-01T11:10:00+00:00",
                     expires_at=None)
    submitted.update(sub_over)
    return root, claimed, submitted


def observation(status=200, body=None, entries=None):
    if body is None:
        entries = entries or ["pilot/ai-sync-004/request.md"]
        body = json.dumps({"commit": HEAD, "tree": TREE,
                           "truncated": False,
                           "entries": [{"path": p, "sha": BLOB}
                                       for p in entries]})
    return {"status_code": status, "body": body, "timestamp": "t",
            "ref": REF, "expected_commit": HEAD, "expected_tree": TREE}


class Harness:
    def __init__(self, test, attest=True, sink=None):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        monitor = Monitor(os.path.join(self.dir.name, "s.json"))
        monitor.initialize(lambda a, c: True)
        self.clock = Clock()
        self.replay = ReplayStore()
        self.supervisor = Supervisor(verifier=lambda c: True,
                                     replay_store=self.replay,
                                     clock=self.clock)
        self.ledger_path = os.path.join(self.dir.name, "ledger.jsonl")
        self.anchor_path = os.path.join(self.dir.name, "anchor.json")
        self.monitor_path = os.path.join(self.dir.name, "s.json")
        self.pipe = IntegrationPipeline(monitor, self.supervisor, SCOPE,
                                        HEAD, INCIDENT, record_sink=sink,
                                        ledger_path=self.ledger_path,
                                        anchor_path=self.anchor_path)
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

    def restart(self, attest=True, sink=None, **ledger_kw):
        # New monitor/supervisor/pipeline instances, same files:
        # simulates a process restart. Supervisor needs fresh
        # attestation by design; ledger state must carry over.
        monitor = Monitor(self.monitor_path)
        self.supervisor = Supervisor(verifier=lambda c: True,
                                     replay_store=self.replay,
                                     clock=self.clock)
        self.pipe = IntegrationPipeline(
            monitor, self.supervisor, SCOPE, HEAD, INCIDENT,
            record_sink=sink, ledger_path=self.ledger_path,
            anchor_path=self.anchor_path, **ledger_kw)
        if attest:
            assert self.attest()
        return self.pipe

    def run(self, obs=None, ev=None, files=None, auth=None):
        root, claimed, submitted = ev or events()
        return self.pipe.run(
            observation=obs or observation(), root=root, claimed=claimed,
            submitted=submitted,
            artifact_files=FILES if files is None else files,
            permitted_paths={PATH},
            authenticated_actors=AUTH if auth is None else auth, now=NOW)


class V2EquivalentTests(unittest.TestCase):
    def test_happy_path(self):
        h = Harness(self); r = h.run()
        self.assertEqual((r.status, r.stage), ("recorded", "record"))
        self.assertEqual(r.record["human_final_approval"],
                         "pending_after_independent_review")
        self.assertEqual(len(h.pipe.records), 1)
        self.assertFalse(r.supervisor_latched)

    def test_fetch_failure_denies_and_latches(self):
        h = Harness(self)
        r = h.run(obs=observation(status=429, body=""))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))
        self.assertTrue(r.supervisor_latched)
        r2 = h.run()
        self.assertEqual((r2.status, r2.stage), ("denied", "permit"))
        self.assertTrue(r2.pending_retry)

    def test_validation_failure_then_corrected_same_head(self):
        h = Harness(self)
        r = h.run(files={PATH: b"tampered"})
        self.assertEqual((r.status, r.stage), ("denied", "validate"))
        self.assertFalse(r.permit_spent)
        self.assertTrue(r.pending_retry)
        # v2: corrected retry at SAME head (monitor unchanged) succeeds.
        r2 = h.run()
        self.assertEqual(r2.status, "recorded")
        self.assertEqual(r2.record["monitor_status"], "unchanged_retry")

    def test_no_attestation_no_permit(self):
        h = Harness(self, attest=False)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "permit"))
        self.assertEqual(h.pipe.records, [])

    def test_duplicate_once(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        self.assertEqual(h.run().status, "duplicate")
        self.assertEqual(len(h.pipe.records), 1)

    def test_concurrent_duplicate_one_record(self):
        h = Harness(self); results = []
        ts = [threading.Thread(target=lambda: results.append(h.run().status))
              for _ in range(8)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(results.count("recorded"), 1)
        self.assertEqual(len(h.pipe.records), 1)

    def test_unchanged_no_work(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        ev = events("eu", "task-u")
        self.assertEqual(h.run(ev=ev).status, "no_work")

    def test_wrong_actor_denied(self):
        h = Harness(self)
        r = h.run(auth=dict(AUTH, submitted="chatgpt"))
        self.assertEqual((r.status, r.stage), ("denied", "validate"))

    def test_scope_binding_denied(self):
        h = Harness(self)
        r = h.run(files={"pilot/ai-sync-004/other.py": b"x"})
        self.assertEqual((r.status, r.stage), ("denied", "binding"))
        self.assertFalse(r.permit_spent)

    def test_malformed_submitted_denies(self):
        h = Harness(self)
        root, claimed, submitted = events()
        r = h.run(ev=(root, claimed, dict(submitted, event_id=["x"])))
        self.assertEqual(r.status, "denied")

    def test_ref_mismatch_denied(self):
        h = Harness(self)
        obs = observation(); obs["ref"] = "refs/heads/main"
        self.assertEqual(h.run(obs=obs).stage, "binding")

    def test_existing_path_denied(self):
        h = Harness(self)
        r = h.run(obs=observation(entries=[PATH]))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))
        self.assertFalse(r.permit_spent)

    def test_record_sink_failure_no_retry(self):
        def bad(record): raise OSError("disk full")
        h = Harness(self, sink=bad)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "record"))
        self.assertTrue(r.permit_spent)
        self.assertEqual(h.run().status, "duplicate")


class V2RegressionRetainedTests(unittest.TestCase):
    def test_permit_denied_same_head_recovery(self):
        # Fix 1: latched/no-attestation changed, re-attest, SAME head.
        h = Harness(self, attest=False)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "permit"))
        self.assertTrue(r.pending_retry)
        self.assertEqual(len(h.pipe.status()["pending_retries"]), 1)
        assert h.attest()
        r2 = h.run()  # identical observation; monitor says unchanged
        self.assertEqual(r2.status, "recorded")
        self.assertEqual(r2.record["monitor_status"], "unchanged_retry")
        self.assertEqual(h.pipe.status()["pending_retries"], [])
        self.assertEqual(h.run().status, "duplicate")
        self.assertEqual(len(h.pipe.records), 1)

    def test_retry_bounded_exhaustion(self):
        h = Harness(self, attest=False)
        for i in range(3):
            r = h.run()
            self.assertEqual((r.status, r.stage), ("denied", "permit"))
            self.assertEqual(r.retry_attempts, i + 1)
        self.assertFalse(r.pending_retry)  # exhausted at cap
        self.assertEqual(h.run().status, "no_work")  # no infinite retry
        assert h.attest()
        self.assertEqual(h.run().status, "no_work")
        self.assertEqual(h.pipe.records, [])

    def test_attempts_cumulative_across_snapshot_changes(self):
        h = Harness(self, attest=False)
        a = ["pilot/ai-sync-004/request.md"]
        b = a + ["pilot/ai-sync-004/other.md"]
        self.assertEqual(h.run(obs=observation(entries=a)).retry_attempts, 1)
        self.assertEqual(h.run(obs=observation(entries=b)).retry_attempts, 2)
        r = h.run(obs=observation(entries=a))  # revert does not reset
        self.assertEqual(r.retry_attempts, 3)
        self.assertFalse(r.pending_retry)
        assert h.attest()
        self.assertEqual(h.run(obs=observation(entries=b)).status, "denied")
        self.assertEqual(h.pipe.records, [])

    def test_duplicate_fetch_failure_surfaces(self):
        # Fix 2: processed ID + 429 -> denied(detect), not duplicate.
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        r = h.run(obs=observation(status=429, body=""))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))
        self.assertTrue(r.supervisor_latched)
        self.assertEqual(len(h.pipe.records), 1)

    def test_duplicate_malformed_body_surfaces(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        r = h.run(obs=observation(body="# not json"))
        self.assertEqual((r.status, r.stage), ("denied", "detect"))

    def test_valid_duplicate_does_not_consume_snapshot(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        entries = ["pilot/ai-sync-004/request.md",
                   "pilot/ai-sync-004/other.md"]
        self.assertEqual(
            h.run(obs=observation(entries=entries)).status, "duplicate")
        # Snapshot not consumed: a new chain at same entries is changed.
        r = h.run(obs=observation(entries=entries),
                  ev=events("e2", "task-2"))
        self.assertEqual(r.status, "recorded")
        self.assertEqual(len(h.pipe.records), 2)

    def test_unchanged_tick_latch_visible(self):
        # Fix 3: no_work result + status() expose the latch.
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        r = h.run(obs=observation(status=429, body=""),
                  ev=events("ef", "task-f"))
        self.assertEqual(r.status, "denied")
        r2 = h.run(ev=events("eu", "task-u"))  # unchanged snapshot
        self.assertEqual(r2.status, "no_work")
        self.assertTrue(r2.supervisor_latched)
        st = h.pipe.status()
        self.assertTrue(st["supervisor_latched"])
        self.assertFalse(st["supervisor_attested"])
        self.assertEqual(st["records"], 1)

    def test_pending_cleared_on_snapshot_mismatch(self):
        h = Harness(self, attest=False)
        self.assertTrue(h.run().pending_retry)
        # Another chain moves the snapshot and records after attestation.
        assert h.attest()
        entries = ["pilot/ai-sync-004/request.md",
                   "pilot/ai-sync-004/other.md"]
        r = h.run(obs=observation(entries=entries),
                  ev=events("e2", "task-2"))
        self.assertEqual(r.status, "recorded")
        # Original marker at new snapshot: no stale pending bypass.
        r2 = h.run(obs=observation(entries=entries))
        self.assertEqual(r2.status, "no_work")
        self.assertEqual(h.pipe.status()["pending_retries"], [])

    def test_fuzz_malformed_no_exception_no_record(self):
        h = Harness(self)
        rng = random.Random(20270101)
        junk = [None, 0, True, [], {}, ["x"], {"a": 1}, "x", 1.5, b"\xff"]
        for _ in range(500):
            root, claimed, submitted = events()
            submitted = dict(submitted)
            submitted[rng.choice(list(submitted))] = rng.choice(junk)
            obs = observation()
            obs[rng.choice(list(obs))] = rng.choice(junk)
            r = h.pipe.run(observation=obs, root=root, claimed=claimed,
                           submitted=submitted, artifact_files=FILES,
                           permitted_paths={PATH},
                           authenticated_actors=AUTH, now=NOW)
            self.assertIn(r.status,
                          ("recorded", "denied", "duplicate", "no_work"))
        # Fuzz may latch the supervisor but must never fabricate records
        # beyond at most the one valid-shaped submission.
        self.assertLessEqual(len(h.pipe.records), 1)

    def test_concurrent_pending_retry_one_record(self):
        h = Harness(self, attest=False)
        self.assertTrue(h.run().pending_retry)
        assert h.attest()
        results = []
        ts = [threading.Thread(target=lambda: results.append(h.run().status))
              for _ in range(8)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(results.count("recorded"), 1)
        self.assertEqual(len(h.pipe.records), 1)

    def test_tampered_artifact_on_retry_denied(self):
        h = Harness(self, attest=False)
        h.run(); assert h.attest()
        r = h.run(files={PATH: b"tampered"})
        self.assertEqual((r.status, r.stage), ("denied", "validate"))
        self.assertEqual(h.pipe.records, [])
        self.assertEqual(h.run().status, "recorded")


class V4LedgerTests(unittest.TestCase):
    def test_restart_no_duplicate_record(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        h.restart()
        self.assertEqual(len(h.pipe.records), 1)  # loaded from ledger
        self.assertEqual(h.run().status, "duplicate")
        self.assertEqual(len(h.pipe.records), 1)
        st = h.pipe.status()
        self.assertTrue(st["ledger_ok"])
        self.assertEqual(st["ledger_entries"], 1)
        self.assertEqual(st["processed"], 1)

    def test_restart_pending_recovery_same_head(self):
        h = Harness(self, attest=False)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "permit"))
        self.assertTrue(r.pending_retry)
        h.restart()  # pending must survive; monitor says unchanged
        self.assertEqual(len(h.pipe.status()["pending_retries"]), 1)
        r2 = h.run()
        self.assertEqual(r2.status, "recorded")
        self.assertEqual(r2.record["monitor_status"], "unchanged_retry")
        h.restart()
        self.assertEqual(h.run().status, "duplicate")
        self.assertEqual(len(h.pipe.records), 1)

    def test_restart_attempt_cap_absolute(self):
        h = Harness(self, attest=False)
        for i in range(3):
            r = h.run()
            self.assertEqual(r.retry_attempts, i + 1)
            h.restart(attest=False)  # cap must not reset
        h.restart()  # attested now, but cap exhausted
        entries = ["pilot/ai-sync-004/request.md",
                   "pilot/ai-sync-004/other.md"]
        r = h.run(obs=observation(entries=entries))
        self.assertEqual((r.status, r.stage), ("denied", "retry"))
        self.assertEqual(h.pipe.records, [])

    def test_tampered_ledger_denies_and_not_repaired(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        with open(h.ledger_path, "rb") as fh:
            raw = fh.read()
        tampered = raw.replace(b"task-1", b"task-9")
        assert tampered != raw
        with open(h.ledger_path, "wb") as fh:
            fh.write(tampered)
        h.restart()
        r = h.run(ev=events("e2", "task-2"),
                  obs=observation(entries=[
                      "pilot/ai-sync-004/request.md",
                      "pilot/ai-sync-004/other.md"]))
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertFalse(r.ledger_ok)
        self.assertFalse(h.pipe.status()["ledger_ok"])
        with open(h.ledger_path, "rb") as fh:
            self.assertEqual(fh.read(), tampered)  # never overwritten

    def test_truncated_ledger_denies(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        with open(h.ledger_path, "r+b") as fh:
            fh.truncate(os.path.getsize(h.ledger_path) - 10)
        h.restart()
        self.assertEqual(h.run().stage, "ledger")
        self.assertEqual(h.pipe.records, [])

    def test_ledger_deletion_detected_with_anchor(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        head = h.pipe.status()["ledger_head"]
        os.unlink(h.ledger_path)
        # Without an anchor deletion looks like a fresh ledger (limit);
        # with the anchored head/min-seq it denies.
        h.restart(ledger_expected_head=head, ledger_expected_min_seq=1)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertEqual(h.pipe.records, [])

    def test_hmac_chain_recomputed_forgery_denied(self):
        # Attacker with write access recomputes a plain SHA-256 chain;
        # with a trusted HMAC key that forgery must still deny.
        import ledger_v4
        h = Harness(self)
        h.restart(ledger_key=b"trusted-test-key")
        self.assertEqual(h.run().status, "recorded")
        with open(h.ledger_path) as fh:
            entry = json.loads(fh.readline())
        entry["data"]["record"]["task_id"] = "forged"
        plain = ledger_v4.Ledger(h.ledger_path)  # no key
        entry["hash"] = plain._entry_hash(entry["prev"], entry["seq"],
                                          entry["type"], entry["data"])
        with open(h.ledger_path, "w") as fh:
            fh.write(json.dumps(entry, sort_keys=True,
                                separators=(",", ":")) + "\n")
        h.restart(ledger_key=b"trusted-test-key")
        self.assertEqual(h.run().stage, "ledger")
        self.assertEqual(h.pipe.records, [])

    def test_write_failure_fail_closed(self):
        import ledger_v4
        h = Harness(self)
        orig = ledger_v4.Ledger._atomic_write
        def boom(self_ledger, entries):
            raise ledger_v4.LedgerWriteFailure("injected")
        ledger_v4.Ledger._atomic_write = boom
        try:
            r = h.run()
        finally:
            ledger_v4.Ledger._atomic_write = orig
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertTrue(r.permit_spent)  # permit consumed, no record
        self.assertFalse(r.ledger_ok)
        self.assertEqual(h.pipe.records, [])
        self.assertFalse(os.path.exists(h.ledger_path))
        # Instance stays latched broken even after storage recovers.
        self.assertEqual(h.run().stage, "ledger")
        self.assertEqual(h.pipe.records, [])

    def test_pending_write_failure_does_not_count_attempt(self):
        import ledger_v4
        h = Harness(self, attest=False)
        orig = ledger_v4.Ledger._atomic_write
        ledger_v4.Ledger._atomic_write = lambda s_, e: (_ for _ in ()).throw(
            ledger_v4.LedgerWriteFailure("injected"))
        try:
            r = h.run()
        finally:
            ledger_v4.Ledger._atomic_write = orig
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertFalse(r.pending_retry)
        self.assertEqual(h.pipe.status()["pending_retries"], [])

    def test_concurrent_instances_one_record(self):
        # Two pipeline instances (separate monitor/supervisor objects,
        # same ledger file) racing: flock + reload-under-lock must
        # yield exactly one record.
        h = Harness(self)
        other = Harness.__new__(Harness)
        other.dir, other.clock, other.replay = h.dir, h.clock, h.replay
        other.ledger_path, other.monitor_path = h.ledger_path, h.monitor_path
        other.anchor_path = h.anchor_path
        other._nonce = 100
        other.restart()
        results = []
        def go(hh):
            results.append(hh.run().status)
        ts = [threading.Thread(target=go, args=(h if i % 2 else other,))
              for i in range(8)]
        for t in ts: t.start()
        for t in ts: t.join()
        self.assertEqual(results.count("recorded"), 1)
        h.restart()
        self.assertEqual(len(h.pipe.records), 1)
        self.assertTrue(h.pipe.status()["ledger_ok"])

    def test_sink_failure_record_durable_after_restart(self):
        def bad(record): raise OSError("disk full")
        h = Harness(self, sink=bad)
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "record"))
        h.restart()
        self.assertEqual(len(h.pipe.records), 1)  # ledger is truth
        self.assertEqual(h.run().status, "duplicate")

    def test_missing_ledger_directory_denies_not_raises(self):
        # Self-attack regression: raw FileNotFoundError leaked from
        # lock-file creation. Must deny fail-closed instead.
        h = Harness(self)
        h.ledger_path = os.path.join(h.dir.name, "nope", "ledger.jsonl")
        h.restart()
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertEqual(h.pipe.records, [])

    def test_prefix_truncation_detected_with_min_seq_anchor(self):
        # Truncating to an earlier valid prefix is undetectable from
        # the file alone (documented limit); an anchored min seq
        # from trusted storage makes it deny.
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        entries = ["pilot/ai-sync-004/request.md",
                   "pilot/ai-sync-004/other.md"]
        self.assertEqual(h.run(ev=events("e2", "task-2"),
                               obs=observation(entries=entries)).status,
                         "recorded")
        with open(h.ledger_path) as fh:
            lines = fh.readlines()
        self.assertEqual(len(lines), 2)
        with open(h.ledger_path, "w") as fh:
            fh.writelines(lines[:1])
        h.restart(ledger_expected_min_seq=2)
        r = h.run(ev=events("e2", "task-2"),
                  obs=observation(entries=entries + [
                      "pilot/ai-sync-004/third.md"]))
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertEqual(h.pipe.records, [])

    def test_multiprocess_ledger_appends_serialized(self):
        # Real concurrent processes appending via Ledger: flock +
        # reload-under-lock must keep seq contiguous and chain valid.
        import multiprocessing as mp
        from ledger_v4 import Ledger
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "ledger.jsonl")
        def worker(n):
            led = Ledger(path)
            for i in range(5):
                with led.transaction():
                    led.append("pending_cleared",
                               {"marker": [f"ev-{n}-{i}", "k"],
                                "reason": "test"})
        procs = [mp.Process(target=worker, args=(n,)) for n in range(4)]
        for pr in procs: pr.start()
        for pr in procs:
            pr.join(30)
            self.assertEqual(pr.exitcode, 0)
        entries = Ledger(path).verify_only()
        self.assertEqual(len(entries), 20)
        self.assertEqual([e["seq"] for e in entries],
                         list(range(1, 21)))


if __name__ == "__main__":
    unittest.main()


class V4AnchorTests(unittest.TestCase):
    def _recorded(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        return h

    def test_anchor_written_and_status(self):
        h = self._recorded()
        st = h.pipe.status()
        self.assertTrue(st["ledger_ok"])
        self.assertEqual(st["anchor_state"][0], st["ledger_entries"])
        self.assertEqual(st["anchor_state"][1], st["ledger_head"])

    def test_ledger_deletion_detected_by_anchor_file(self):
        h = self._recorded()
        os.unlink(h.ledger_path)  # no legacy pinning passed
        h.restart()
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertFalse(os.path.exists(h.ledger_path))  # not repaired

    def test_prefix_rollback_detected(self):
        h = self._recorded()
        with open(h.ledger_path, "rb") as fh:
            lines = fh.read().split(b"\n")
        # second entry via a denied-then-pending flow is complex; use
        # direct ledger appends for a 2-entry ledger instead.
        import ledger_v4
        d = tempfile.mkdtemp(); self.addCleanup(lambda: None)
        lp, ap = os.path.join(d, "l.jsonl"), os.path.join(d, "a.json")
        led = ledger_v4.Ledger(lp, anchor_path=ap)
        with led.transaction():
            led.append("pending_registered",
                       {"marker": ["e1", "k1"], "attempts": 1,
                        "stage": "permit", "snapshot_fp": "a" * 64})
            led.append("pending_cleared",
                       {"marker": ["e1", "k1"], "reason": "x"})
        with open(lp, "rb") as fh:
            first = fh.read().split(b"\n")[0] + b"\n"
        with open(lp, "wb") as fh:
            fh.write(first)  # valid prefix rollback
        led2 = ledger_v4.Ledger(lp, anchor_path=ap)
        with self.assertRaises(ledger_v4.LedgerCorrupt):
            led2.verify_only()

    def test_anchor_deletion_detected(self):
        h = self._recorded()
        os.unlink(h.anchor_path)
        h.restart()
        self.assertEqual((h.run().status, h.run().stage),
                         ("denied", "ledger"))

    def test_anchor_tamper_detected(self):
        h = self._recorded()
        with open(h.anchor_path) as fh:
            obj = json.load(fh)
        obj["seq"] = 0
        obj["head"] = "0" * 64  # mac now stale
        with open(h.anchor_path, "w") as fh:
            json.dump(obj, fh)
        h.restart()
        self.assertEqual(h.run().stage, "ledger")

    def test_anchor_key_forgery_detected(self):
        h = Harness(self)
        h.restart(anchor_key=b"trusted-anchor-key")
        self.assertEqual(h.run().status, "recorded")
        # Attacker without key rewrites anchor with plain checksum.
        import anchor_v4
        forged = anchor_v4.AnchorStore(h.anchor_path)  # no key
        forged.write(0, "0" * 64)
        h.restart(anchor_key=b"trusted-anchor-key")
        self.assertEqual(h.run().stage, "ledger")

    def test_anchor_write_failure_fail_closed_and_sticky(self):
        import anchor_v4
        h = Harness(self)
        orig = anchor_v4.AnchorStore.write
        anchor_v4.AnchorStore.write = lambda s_, seq, head: (
            _ for _ in ()).throw(
                anchor_v4.AnchorWriteFailure("injected"))
        try:
            r = h.run()
        finally:
            anchor_v4.AnchorStore.write = orig
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertFalse(r.ledger_ok)
        # Ledger advanced, anchor did not: restart still denies
        # (exact-match), never silently re-anchors.
        h.restart()
        self.assertEqual(h.run().stage, "ledger")
        self.assertFalse(h.pipe.status()["ledger_ok"])

    def test_anchor_path_must_differ_and_be_required(self):
        import ledger_v4
        with self.assertRaises(ValueError):
            ledger_v4.Ledger("/tmp/x.jsonl", anchor_path="/tmp/x.jsonl")
        h = Harness(self)
        with self.assertRaises(ValueError):
            IntegrationPipeline(h.pipe.monitor, h.supervisor, SCOPE,
                                HEAD, INCIDENT,
                                ledger_path=h.ledger_path)

    def test_both_deleted_is_documented_limit(self):
        # Deleting ledger AND anchor together looks like a fresh pair.
        # This is the documented separate-storage premise, asserted
        # here so the limit is explicit, not hidden.
        h = self._recorded()
        os.unlink(h.ledger_path); os.unlink(h.anchor_path)
        h.restart()
        self.assertTrue(h.pipe.status()["ledger_ok"])


class V4AnchorSelfAttackTests(unittest.TestCase):
    def test_forged_ledger_append_ahead_of_anchor_detected(self):
        # Keyless chain: attacker appends a correctly-chained entry
        # directly, bypassing the anchor update. Exact-match denies.
        import ledger_v4
        d = tempfile.mkdtemp()
        lp, ap = os.path.join(d, "l.jsonl"), os.path.join(d, "a.json")
        led = ledger_v4.Ledger(lp, anchor_path=ap)
        with led.transaction():
            led.append("pending_registered",
                       {"marker": ["e1", "k1"], "attempts": 1,
                        "stage": "permit", "snapshot_fp": "a" * 64})
        bare = ledger_v4.Ledger(lp)  # no anchor: attacker path
        with bare.transaction():
            bare.append("pending_cleared",
                        {"marker": ["e1", "k1"], "reason": "forged"})
        led2 = ledger_v4.Ledger(lp, anchor_path=ap)
        with self.assertRaises(ledger_v4.LedgerCorrupt):
            led2.verify_only()

    def test_empty_or_malformed_anchor_denies(self):
        h = Harness(self)
        self.assertEqual(h.run().status, "recorded")
        for bad in (b"", b"not json", b'{"version":1,"seq":true,'
                    b'"head":"' + b"0" * 64 + b'","mac":"x"}'):
            with open(h.anchor_path, "wb") as fh:
                fh.write(bad)
            h.restart()
            self.assertEqual(h.run().stage, "ledger", bad)

    def test_missing_anchor_directory_fail_closed(self):
        h = Harness(self)
        h.anchor_path = os.path.join(h.dir.name, "nope", "anchor.json")
        h.restart()
        r = h.run()
        self.assertEqual((r.status, r.stage), ("denied", "ledger"))
        self.assertFalse(r.ledger_ok)
