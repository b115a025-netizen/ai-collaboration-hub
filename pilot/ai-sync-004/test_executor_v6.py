"""Tests for executor_v6 (simulated transport only, no real writes)."""
import hashlib
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from conditional_write_v5 import build_write_plan
from executor_v6 import (CasRejected, ConditionalExecutor,
                         SimulatedRepo)
from ledger_v4 import Ledger

NOW = datetime(2027, 1, 2, 14, 0, tzinfo=timezone.utc)
HEAD = "a" * 40
FILES = {"pilot/ai-sync-004/new_a.py": b"print('a')\n",
         "pilot/ai-sync-004/new_b.md": b"# b\n"}


def make_plan(files=None, head=HEAD, key="exec-key-1", now=NOW):
    files = FILES if files is None else files
    plan, errors = build_write_plan(
        repo="b115a025-netizen/ai-collaboration-hub",
        ref="refs/heads/sandbox-v07", expected_head=head, files=files,
        permitted_paths=set(files), idempotency_key=key, now=now)
    assert not errors, errors
    return plan


def make_token(plan, token_id="token-1", approver="human",
               issued=NOW, ttl=timedelta(hours=2)):
    return {"token_id": token_id, "plan_fingerprint":
            plan["plan_fingerprint"],
            "expected_head": plan["expected_head"],
            "manifest_fingerprint": plan["manifest_fingerprint"],
            "repo": plan["repo"], "ref": plan["ref"],
            "approver": approver,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + ttl).isoformat()
            .replace("+00:00", "Z")}


class ExecutorBase:
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.journal = os.path.join(self.dir, "exec-ledger.jsonl")
        self.anchor = os.path.join(self.dir, "exec-anchor.json")
        self.executor = ConditionalExecutor(self.journal, self.anchor)
        self.repo = SimulatedRepo(HEAD, clock=NOW)
        self.plan = make_plan()
        self.token = make_token(self.plan)

    def execute(self, plan=None, files=None, token=None, repo=None,
                executor=None, submitter="muse", now=NOW,
                verifier=lambda t: True):
        return (executor or self.executor).execute(
            plan or self.plan, FILES if files is None else files,
            transport=repo or self.repo,
            approval_token=token or self.token,
            approval_verifier=verifier, submitter=submitter, now=now)

    def reconcile(self, plan=None, files=None, token=None, repo=None,
                  executor=None, now=NOW):
        return (executor or self.executor).reconcile(
            plan or self.plan, FILES if files is None else files,
            transport=repo or self.repo,
            approval_token=token or self.token,
            submitter="muse", now=now)

class ExecutorTest(ExecutorBase, unittest.TestCase):
    # -- happy path / idempotency --------------------------------------
    def test_happy_path_commits_once_and_verifies(self):
        r = self.execute()
        self.assertEqual(r.status, "committed")
        self.assertEqual(r.commits_performed, 1)
        self.assertEqual(self.repo.commit_count, 1)
        snap = self.repo.snapshot()
        self.assertEqual(snap["head"], r.new_head)
        self.assertEqual(snap["head_parent"], HEAD)
        for path, content in FILES.items():
            self.assertEqual(snap["files"][path]["sha256"],
                             hashlib.sha256(content).hexdigest())

    def test_duplicate_after_commit_no_second_write(self):
        first = self.execute()
        second = self.execute()
        self.assertEqual(second.status, "already_committed")
        self.assertEqual(second.new_head, first.new_head)
        self.assertEqual(second.commits_performed, 0)
        self.assertEqual(self.repo.commit_count, 1)

    def test_duplicate_after_restart_no_second_write(self):
        self.execute()
        fresh = ConditionalExecutor(self.journal, self.anchor)
        r = self.execute(executor=fresh)
        self.assertEqual(r.status, "already_committed")
        self.assertEqual(self.repo.commit_count, 1)

    def test_token_reuse_on_different_content_denied(self):
        self.execute()
        other_files = {"pilot/ai-sync-004/other.py": b"x\n"}
        # New plan against the moved head, reusing the spent token id.
        plan2 = make_plan(other_files, head=self.repo.snapshot()["head"],
                          key="exec-key-2")
        token2 = make_token(plan2, token_id="token-1")
        r = self.execute(plan=plan2, files=other_files, token=token2)
        self.assertEqual(r.status, "denied")
        self.assertIn("approval_token_reuse", r.reasons)
        self.assertEqual(self.repo.commit_count, 1)

    # -- gate / plan integrity ------------------------------------------
    def test_gate_denial_records_nothing_and_can_retry(self):
        r = self.execute(verifier=lambda t: False)
        self.assertEqual(r.status, "denied")
        self.assertFalse(os.path.exists(self.journal))
        self.assertEqual(self.execute().status, "committed")

    def test_self_approval_denied_by_gate(self):
        r = self.execute(submitter="human")
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)

    def test_tampered_plan_denied(self):
        plan = dict(self.plan)
        plan["expected_head"] = "b" * 40
        r = self.execute(plan=plan)
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)

    def test_changed_bytes_denied(self):
        files = dict(FILES)
        files["pilot/ai-sync-004/new_a.py"] = b"tampered\n"
        r = self.execute(files=files)
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)

    def test_existing_path_denied_by_gate(self):
        repo = SimulatedRepo(HEAD, files={
            "PILOT/AI-SYNC-004/NEW_A.PY": b"old"}, clock=NOW)
        r = self.execute(repo=repo)
        self.assertEqual(r.status, "denied")
        self.assertEqual(repo.commit_count, 0)

    # -- TOCTOU: head moves between gate and CAS -------------------------
    def test_head_moves_after_gate_cas_rejects_zero_writes(self):
        outer = self

        class RacingRepo(SimulatedRepo):
            def conditional_create(self, expected, files, pfp):
                # Another actor lands first, after our gate passed.
                self.external_commit("pilot/ai-sync-004/racer.py",
                                     b"r\n")
                return super().conditional_create(expected, files, pfp)

        repo = RacingRepo(HEAD, clock=NOW)
        r = outer.execute(repo=repo)
        self.assertEqual(r.status, "denied")
        self.assertIn("cas_rejected_head_or_path", r.reasons)
        self.assertEqual(r.commits_performed, 0)
        snap = repo.snapshot()
        for path in FILES:
            self.assertNotIn(path, snap["files"])
        # Terminal: same plan cannot be retried against the new head.
        r2 = outer.execute(repo=repo)
        self.assertEqual(r2.status, "denied")
        self.assertTrue(any(x.startswith("terminal_outcome")
                            for x in r2.reasons))

    def test_path_created_after_gate_cas_rejects(self):
        class RacingRepo(SimulatedRepo):
            def conditional_create(self, expected, files, pfp):
                # Path appears without head check catching it first:
                # simulate by injecting then calling CAS with the
                # (still current) expected head.
                with self._lock:
                    self._files["pilot/ai-sync-004/NEW_B.MD"] = b"x"
                return super().conditional_create(expected, files, pfp)

        repo = RacingRepo(HEAD, clock=NOW)
        r = self.execute(repo=repo)
        self.assertEqual(r.status, "denied")
        self.assertEqual(repo.commit_count, 0)

    # -- ambiguity + reconciliation --------------------------------------
    def test_ambiguous_after_commit_reconciles_committed(self):
        self.repo.fail_mode = "after_commit"
        r = self.execute()
        self.assertEqual(r.status, "unknown_requires_reconciliation")
        self.assertIsNone(r.commits_performed)
        # Blind retry is refused while the intent is open.
        self.repo.fail_mode = None
        self.assertEqual(self.execute().status,
                         "unknown_requires_reconciliation")
        rec = self.reconcile()
        self.assertEqual(rec.status, "committed_reconciled")
        self.assertEqual(rec.commits_performed, 1)
        self.assertEqual(self.repo.commit_count, 1)
        self.assertEqual(self.execute().status, "already_committed")

    def test_ambiguous_before_commit_reconciles_and_retry_works(self):
        self.repo.fail_mode = "before_commit"
        self.assertEqual(self.execute().status,
                         "unknown_requires_reconciliation")
        rec = self.reconcile()
        self.assertEqual(rec.status, "not_committed")
        self.assertEqual(rec.commits_performed, 0)
        self.repo.fail_mode = None
        r = self.execute()
        self.assertEqual(r.status, "committed")
        self.assertEqual(self.repo.commit_count, 1)

    def test_head_moved_while_unknown_plan_is_dead(self):
        self.repo.fail_mode = "before_commit"
        self.execute()
        self.repo.external_commit("pilot/ai-sync-004/other.py", b"o")
        rec = self.reconcile()
        self.assertEqual(rec.status, "not_committed_head_moved")
        self.repo.fail_mode = None
        r = self.execute()
        self.assertEqual(r.status, "denied")  # terminal, new plan req.

    def test_partial_write_escalates_terminally(self):
        self.repo.fail_mode = "partial_then_fail"
        self.assertEqual(self.execute().status,
                         "unknown_requires_reconciliation")
        rec = self.reconcile()
        self.assertEqual(rec.status, "unknown_escalated")
        self.assertIsNone(rec.commits_performed)
        self.repo.fail_mode = None
        self.assertEqual(self.execute().status, "denied")

    def test_identical_files_without_attribution_escalate(self):
        # Transport "fails" before commit, but another actor then
        # creates byte-identical files in their own commit. Content
        # matches, attribution does not: must not claim the commit.
        self.repo.fail_mode = "before_commit"
        self.execute()
        for path, content in FILES.items():
            self.repo.external_commit(path, content)
        rec = self.reconcile()
        self.assertEqual(rec.status, "unknown_escalated")

    def test_lying_transport_success_is_unknown_then_not_committed(self):
        self.repo.fail_mode = "lie_success"
        r = self.execute()
        self.assertEqual(r.status, "unknown_requires_reconciliation")
        rec = self.reconcile()
        self.assertEqual(rec.status, "not_committed")
        self.assertEqual(self.repo.commit_count, 0)

    def test_reconcile_without_open_intent_denied(self):
        self.assertEqual(self.reconcile().status, "denied")
        self.execute()
        self.assertEqual(self.reconcile().status,
                         "already_committed")

    def test_attempt_cap_after_repeated_not_committed(self):
        self.repo.fail_mode = "before_commit"
        for _ in range(3):
            self.assertEqual(self.execute().status,
                             "unknown_requires_reconciliation")
            self.assertEqual(self.reconcile().status, "not_committed")
        self.repo.fail_mode = None
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertIn("attempts_exhausted", r.reasons)
        self.assertEqual(self.repo.commit_count, 0)

    # -- concurrency ------------------------------------------------------
    def test_concurrent_executors_exactly_one_commit(self):
        slow = SimulatedRepo(HEAD, clock=NOW)
        original = slow.conditional_create

        def delayed(expected, files, pfp):
            threading.Event().wait(0.2)
            return original(expected, files, pfp)

        slow.conditional_create = delayed
        results = []

        def run():
            ex = ConditionalExecutor(self.journal, self.anchor)
            results.append(self.execute(repo=slow, executor=ex))

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        statuses = sorted(r.status for r in results)
        self.assertEqual(slow.commit_count, 1)
        self.assertEqual(statuses.count("committed"), 1)
        for s in statuses:
            self.assertIn(s, ("committed", "already_committed",
                              "unknown_requires_reconciliation"))

    # -- journal integrity --------------------------------------------------
    def test_semantically_corrupt_journal_denies(self):
        # Valid hash chain, nonsense record: must fail closed.
        ledger = Ledger(self.journal, anchor_path=self.anchor)
        with ledger.transaction():
            ledger.append("processed", {
                "marker": ["x", "y"], "record": {"kind": "junk"},
                "seen_ids": ["x"], "seen_keys": []})
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)

    def test_malformed_inputs_never_raise(self):
        junk = [None, 42, "x", [], {}, {"a": 1}, b"bytes", True, 1.5]
        for plan in junk:
            for files in junk:
                r = self.executor.execute(
                    plan, files, transport=self.repo,
                    approval_token=None, approval_verifier=None,
                    submitter=None, now=NOW)
                self.assertEqual(r.status, "denied")
        r = self.executor.execute(
            self.plan, FILES, transport=None,
            approval_token=self.token, approval_verifier=lambda t: True,
            submitter="muse", now=NOW)
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)

    def test_bad_snapshot_denied_no_intent(self):
        class BadRepo(SimulatedRepo):
            def snapshot(self):
                return {"head": "not-a-head"}

        r = self.execute(repo=BadRepo(HEAD, clock=NOW))
        self.assertEqual(r.status, "denied")
        self.assertFalse(os.path.exists(self.journal))


if __name__ == "__main__":
    unittest.main()


class SelfAttackRegressionTest(ExecutorBase, unittest.TestCase):
    """Holes found by attacking v6 after its first green run."""

    def test_reconcile_with_wrong_token_denied(self):
        self.repo.fail_mode = "after_commit"
        self.execute()
        wrong = make_token(self.plan, token_id="token-999",
                           approver="mallory")
        r = self.reconcile(token=wrong)
        self.assertEqual(r.status, "denied")
        self.assertIn("reconcile_token_mismatch", r.reasons)
        # The right token can still close it afterwards.
        self.assertEqual(self.reconcile().status,
                         "committed_reconciled")

    def test_transport_deleting_other_file_not_claimed(self):
        class DeletingRepo(SimulatedRepo):
            def conditional_create(self, expected, files, pfp):
                with self._lock:
                    self._files.pop("keep.txt", None)
                return super().conditional_create(expected, files, pfp)

        repo = DeletingRepo(HEAD, files={"keep.txt": b"keep"},
                            clock=NOW)
        r = self.execute(repo=repo)
        self.assertEqual(r.status, "unknown_requires_reconciliation")
        rec = self.reconcile(repo=repo)
        self.assertEqual(rec.status, "unknown_escalated")

    def test_stale_snapshot_cannot_reconcile(self):
        self.repo.fail_mode = "before_commit"
        self.execute()
        self.repo.clock = NOW - timedelta(hours=1)
        r = self.reconcile()
        self.assertEqual(r.status, "unknown_requires_reconciliation")
        self.repo.clock = NOW
        self.assertEqual(self.reconcile().status, "not_committed")

    def test_journal_sequence_corruption_denies(self):
        import json as _json
        self.repo.fail_mode = "before_commit"
        self.execute()  # intent 1, no outcome
        with open(self.journal, "rb") as fh:
            entry = _json.loads(fh.readline())
        record = dict(entry["data"]["record"])
        record["attempt"] = 2
        record["event_id"] = record["event_id"].replace(
            "intent-1", "intent-2")
        ledger = Ledger(self.journal, anchor_path=self.anchor)
        with ledger.transaction():
            ledger.append("processed", {
                "marker": [record["event_id"],
                           record["idempotency_key"]],
                "record": record,
                "seen_ids": [record["event_id"]], "seen_keys": []})
        self.repo.fail_mode = None
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.commit_count, 0)
