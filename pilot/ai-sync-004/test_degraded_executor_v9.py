"""Tests for degraded_executor_v9 (simulated transport only)."""
import hashlib
import os
import random
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from conditional_write_v5 import build_write_plan
from degraded_executor_v9 import (DegradedExecutor,
                                  SimulatedDegradedRepo,
                                  assess_cas_readiness)

NOW = datetime(2027, 1, 2, 20, 0, tzinfo=timezone.utc)
HEAD = "a" * 40
FILES = {"pilot/ai-sync-004/new_a.py": b"print('a')\n",
         "pilot/ai-sync-004/new_b.md": b"# b\n"}
EXISTING = {"pilot/ai-sync-004/existing.md": b"keep me\n"}


def make_plan(files=None, head=HEAD, key="degraded-key-1", now=NOW):
    files = FILES if files is None else files
    plan, errors = build_write_plan(
        repo="b115a025-netizen/ai-collaboration-hub",
        ref="refs/heads/sandbox-v07", expected_head=head, files=files,
        permitted_paths=set(files), idempotency_key=key, now=now)
    assert not errors, errors
    return plan


def make_token(plan, token_id="token-1", approver="human",
               issued=NOW, ttl=timedelta(hours=2)):
    return {"token_id": token_id,
            "plan_fingerprint": plan["plan_fingerprint"],
            "expected_head": plan["expected_head"],
            "manifest_fingerprint": plan["manifest_fingerprint"],
            "repo": plan["repo"], "ref": plan["ref"],
            "approver": approver,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + ttl).isoformat()
            .replace("+00:00", "Z")}


def make_attestation(latch_id, content_fp, att_id="att-1",
                     human="human", decision="resume_degraded",
                     issued=NOW, ttl=timedelta(hours=1)):
    return {"attestation_id": att_id, "latch_id": latch_id,
            "content_fingerprint": content_fp, "human": human,
            "decision": decision,
            "issued_at": issued.isoformat().replace("+00:00", "Z"),
            "expires_at": (issued + ttl).isoformat()
            .replace("+00:00", "Z")}


class Base:
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.journal = os.path.join(self.dir, "degraded-ledger.jsonl")
        self.anchor = os.path.join(self.dir, "degraded-anchor.json")
        self.executor = DegradedExecutor(self.journal, self.anchor)
        self.repo = SimulatedDegradedRepo(
            HEAD, files=dict(EXISTING), clock=NOW)
        self.plan = make_plan()
        self.token = make_token(self.plan)

    def execute(self, plan=None, files=None, token=None, repo=None,
                executor=None, submitter="muse", now=NOW,
                verifier=lambda t: True, clock=None):
        return (executor or self.executor).execute(
            plan or self.plan, FILES if files is None else files,
            transport=repo or self.repo,
            approval_token=self.token if token is None else token,
            approval_verifier=verifier, submitter=submitter,
            now=now, clock=clock)

    def latch_via_race(self):
        self.repo.race_hook = lambda repo: repo.external_commit(
            "pilot/ai-sync-004/other.md", b"racer\n")
        result = self.execute()
        assert result.status == "latched", result
        return result


class DegradedTest(Base, unittest.TestCase):
    def test_happy_path_commits_degraded_and_verifies(self):
        r = self.execute()
        self.assertEqual(r.status, "committed_degraded")
        self.assertEqual(r.mode, "degraded_no_cas")
        self.assertEqual(r.commits_performed, 1)
        self.assertEqual(self.repo.commit_count, 1)
        snap = self.repo.snapshot()
        self.assertEqual(snap["head_parent"], HEAD)
        self.assertEqual(snap["files"]["pilot/ai-sync-004/existing.md"]
                         ["sha256"],
                         hashlib.sha256(b"keep me\n").hexdigest())

    def test_residual_window_measured_and_recorded(self):
        ticks = iter([NOW, NOW + timedelta(milliseconds=250)])
        r = self.execute(clock=lambda: next(ticks))
        self.assertEqual(r.status, "committed_degraded")
        self.assertEqual(r.residual_window_ms, 250)

    def test_duplicate_after_commit_no_second_write(self):
        first = self.execute()
        second = self.execute()
        self.assertEqual(second.status, "already_committed")
        self.assertEqual(second.new_head, first.new_head)
        self.assertEqual(self.repo.create_calls, 1)

    def test_duplicate_after_restart_no_second_write(self):
        self.execute()
        fresh = DegradedExecutor(self.journal, self.anchor)
        r = self.execute(executor=fresh)
        self.assertEqual(r.status, "already_committed")
        self.assertEqual(self.repo.create_calls, 1)

    def test_head_moved_before_reobservation_zero_writes(self):
        # Gate snapshot is taken inside execute; move head first so
        # the gate itself denies. Zero writes, nothing recorded, so
        # a corrected plan can still be presented.
        self.repo.external_commit("pilot/ai-sync-004/x.md", b"x\n")
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.create_calls, 0)
        self.assertFalse(r.recorded)

    def test_head_moves_between_gate_and_reobservation(self):
        # Snapshot wrapper: first snapshot (gate) is clean, second
        # (re-observation) shows the moved head.
        repo = self.repo
        original = repo.snapshot
        calls = {"n": 0}

        def snapshot():
            calls["n"] += 1
            if calls["n"] == 2:
                repo.external_commit("pilot/ai-sync-004/x.md", b"x\n")
            return original()
        repo.snapshot = snapshot
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertIn("pre_write_head_moved_new_plan_required",
                      r.reasons)
        self.assertEqual(repo.create_calls, 0)
        self.assertEqual(r.commits_performed, 0)
        # Terminal: same plan cannot be retried.
        self.assertEqual(self.execute().status, "denied")
        self.assertEqual(repo.create_calls, 0)

    def test_state_change_without_head_move_caught_at_reobserve(self):
        repo = self.repo
        original = repo.snapshot
        calls = {"n": 0}

        def snapshot():
            calls["n"] += 1
            snap = original()
            if calls["n"] == 2:
                snap = dict(snap)
                snap["files"] = dict(snap["files"])
                snap["files"]["pilot/ai-sync-004/sneaky.md"] = {
                    "size": 1,
                    "sha256": hashlib.sha256(b"s").hexdigest()}
            return snap
        repo.snapshot = snapshot
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertEqual(repo.create_calls, 0)

    def test_race_in_residual_window_latches_no_rollback(self):
        r = self.latch_via_race()
        self.assertIsNone(r.commits_performed)
        self.assertIsNotNone(r.latch_id)
        self.assertIn("post_parent_mismatch", r.reasons)
        # No rollback: both the racer file and our files remain.
        snap = self.repo.snapshot()
        self.assertIn("pilot/ai-sync-004/other.md", snap["files"])
        self.assertIn("pilot/ai-sync-004/new_a.py", snap["files"])
        # No auto-retry of the latched plan.
        self.assertEqual(self.execute().status, "denied")
        self.assertEqual(self.repo.create_calls, 1)

    def test_latch_blocks_other_content_until_human_clears(self):
        latched = self.latch_via_race()
        other_files = {"pilot/ai-sync-004/other2.py": b"y\n"}
        plan2 = make_plan(other_files,
                          head=self.repo.snapshot()["head"],
                          key="degraded-key-2")
        token2 = make_token(plan2, token_id="token-2")
        blocked = self.execute(plan=plan2, files=other_files,
                               token=token2)
        self.assertEqual(blocked.status, "denied")
        self.assertIn("latched_human_decision_required",
                      blocked.reasons)
        att = make_attestation(latched.latch_id,
                               self.plan["content_fingerprint"])
        cleared = self.executor.clear_latch(
            latched.latch_id, att, verifier=lambda a: True,
            submitter="muse", now=NOW)
        self.assertEqual(cleared.status, "latch_cleared")
        # Future writes re-enabled; latched plan stays terminal.
        self.assertEqual(self.execute().status, "denied")
        r = self.execute(plan=plan2, files=other_files, token=token2)
        self.assertEqual(r.status, "committed_degraded")

    def test_latch_survives_restart(self):
        self.latch_via_race()
        fresh = DegradedExecutor(self.journal, self.anchor)
        other_files = {"pilot/ai-sync-004/other2.py": b"y\n"}
        plan2 = make_plan(other_files,
                          head=self.repo.snapshot()["head"],
                          key="degraded-key-2")
        r = self.execute(plan=plan2, files=other_files,
                         token=make_token(plan2, token_id="token-2"),
                         executor=fresh)
        self.assertEqual(r.status, "denied")
        self.assertIn("latched_human_decision_required", r.reasons)
        self.assertEqual(self.repo.create_calls, 1)

    def test_extra_file_in_write_latches(self):
        self.repo.fail_mode = "extra_file"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("whole_map_mismatch", r.reasons)

    def test_deleted_other_file_latches(self):
        self.repo.fail_mode = "delete_other"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("whole_map_mismatch", r.reasons)

    def test_modified_other_file_latches(self):
        self.repo.fail_mode = "modify_other"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("whole_map_mismatch", r.reasons)

    def test_missing_file_latches(self):
        self.repo.fail_mode = "missing_file"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertTrue(any(x.startswith("manifest_state:")
                            for x in r.reasons))

    def test_lie_success_latches(self):
        self.repo.fail_mode = "lie_success"
        r = self.execute()
        self.assertEqual(r.status, "latched")

    def test_no_attribution_latches(self):
        self.repo.fail_mode = "no_attribution"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("post_attribution_mismatch", r.reasons)

    def test_wrong_parent_latches(self):
        self.repo.fail_mode = "wrong_parent"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("post_parent_mismatch", r.reasons)

    def test_transport_raise_before_commit_latches(self):
        self.repo.fail_mode = "before_commit_raise"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIsNone(r.commits_performed)

    def test_transport_raise_after_commit_latches(self):
        self.repo.fail_mode = "after_commit_raise"
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIsNone(r.commits_performed)

    def test_partial_then_raise_latches(self):
        self.repo.fail_mode = "partial_then_raise"
        r = self.execute()
        self.assertEqual(r.status, "latched")

    def test_stale_post_snapshot_latches(self):
        repo = self.repo
        original = repo.snapshot
        calls = {"n": 0}

        def snapshot():
            calls["n"] += 1
            snap = original()
            if calls["n"] >= 3:
                snap = dict(snap)
                snap["observed_at"] = NOW - timedelta(hours=1)
            return snap
        repo.snapshot = snapshot
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("post_snapshot_bad_or_stale", r.reasons)

    def test_cas_capable_transport_refused(self):
        self.repo.supports_cas = True
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertIn("cas_available_use_v6_executor", r.reasons)
        self.assertEqual(self.repo.create_calls, 0)

    def test_cas_claim_truthy_nonbool_refused(self):
        self.repo.supports_cas = "yes"
        r = self.execute()
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.create_calls, 0)

    def test_token_reuse_on_different_content_denied(self):
        self.execute()
        other_files = {"pilot/ai-sync-004/other.py": b"x\n"}
        plan2 = make_plan(other_files,
                          head=self.repo.snapshot()["head"],
                          key="degraded-key-2")
        token2 = make_token(plan2, token_id="token-1")
        r = self.execute(plan=plan2, files=other_files, token=token2)
        self.assertEqual(r.status, "denied")
        self.assertIn("approval_token_reuse", r.reasons)
        self.assertEqual(self.repo.create_calls, 1)

    def test_concurrent_executors_one_write(self):
        results = []

        def run():
            executor = DegradedExecutor(self.journal, self.anchor)
            results.append(self.execute(executor=executor).status)
        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.repo.create_calls, 1)
        self.assertEqual(results.count("committed_degraded"), 1)


class LatchClearAttackTest(Base, unittest.TestCase):
    def clear(self, latch_id, att, verifier=lambda a: True,
              submitter="muse", now=NOW):
        return self.executor.clear_latch(
            latch_id, att, verifier=verifier, submitter=submitter,
            now=now)

    def test_verifier_truthy_non_true_rejected(self):
        latched = self.latch_via_race()
        att = make_attestation(latched.latch_id,
                               self.plan["content_fingerprint"])
        for bad in (1, "yes", [True]):
            r = self.clear(latched.latch_id, att,
                           verifier=lambda a, b=bad: b)
            self.assertEqual(r.status, "denied")

    def test_wrong_latch_id_or_content_rejected(self):
        latched = self.latch_via_race()
        att = make_attestation("degraded-nope-outcome-1",
                               self.plan["content_fingerprint"])
        self.assertEqual(
            self.clear("degraded-nope-outcome-1", att).status,
            "denied")
        att2 = make_attestation(latched.latch_id, "0" * 64,
                                att_id="att-2")
        self.assertEqual(self.clear(latched.latch_id, att2).status,
                         "denied")

    def test_submitter_cannot_clear_own_latch(self):
        latched = self.latch_via_race()
        att = make_attestation(latched.latch_id,
                               self.plan["content_fingerprint"],
                               human="muse")
        r = self.clear(latched.latch_id, att, submitter="other")
        self.assertEqual(r.status, "denied")

    def test_expired_or_wrong_decision_rejected(self):
        latched = self.latch_via_race()
        expired = make_attestation(
            latched.latch_id, self.plan["content_fingerprint"],
            issued=NOW - timedelta(hours=3),
            ttl=timedelta(hours=1))
        self.assertEqual(self.clear(latched.latch_id, expired).status,
                         "denied")
        stop = make_attestation(
            latched.latch_id, self.plan["content_fingerprint"],
            att_id="att-2", decision="stop_degraded")
        self.assertEqual(self.clear(latched.latch_id, stop).status,
                         "denied")

    def test_attestation_replay_rejected(self):
        latched = self.latch_via_race()
        att = make_attestation(latched.latch_id,
                               self.plan["content_fingerprint"])
        self.assertEqual(self.clear(latched.latch_id, att).status,
                         "latch_cleared")
        # Same attestation again: latch no longer open.
        self.assertEqual(self.clear(latched.latch_id, att).status,
                         "denied")
        # Same attestation id against a NEW latch: id reuse.
        other_files = {"pilot/ai-sync-004/other2.py": b"y\n"}
        plan2 = make_plan(other_files,
                          head=self.repo.snapshot()["head"],
                          key="degraded-key-2")
        self.repo.race_hook = lambda repo: repo.external_commit(
            "pilot/ai-sync-004/racer2.md", b"r\n")
        latched2 = self.execute(plan=plan2, files=other_files,
                                token=make_token(plan2,
                                                 token_id="token-2"))
        self.assertEqual(latched2.status, "latched")
        att2 = make_attestation(latched2.latch_id,
                                plan2["content_fingerprint"],
                                att_id="att-1")
        self.assertEqual(self.clear(latched2.latch_id, att2).status,
                         "denied")


class ReconcileTest(Base, unittest.TestCase):
    def open_intent(self):
        # Simulate crash after intent: write a journal intent by
        # executing against a transport whose re-observation raises
        # SystemExit-like BaseException is not caught... instead
        # directly use a transport that kills via KeyboardInterrupt
        # in unconditional_create (BaseException, not Exception).
        class CrashRepo(SimulatedDegradedRepo):
            def unconditional_create(self, files, fp):
                raise KeyboardInterrupt
        repo = CrashRepo(HEAD, files=dict(EXISTING), clock=NOW)
        with self.assertRaises(KeyboardInterrupt):
            self.execute(repo=repo)
        return repo

    def reconcile(self, repo, token=None, now=NOW):
        return self.executor.reconcile(
            self.plan, FILES, transport=repo,
            approval_token=self.token if token is None else token,
            submitter="muse", now=now)

    def test_reconcile_not_committed_then_retry(self):
        repo = self.open_intent()
        r = self.reconcile(repo)
        self.assertEqual(r.status, "not_committed")
        retry = self.execute(repo=SimulatedDegradedRepo(
            HEAD, files=dict(EXISTING), clock=NOW))
        # Retry uses a fresh sim repo at the same head; the point is
        # the journal permits a second attempt.
        self.assertEqual(retry.status, "committed_degraded")

    def test_reconcile_wrong_token_denied(self):
        repo = self.open_intent()
        bad = make_token(self.plan, token_id="token-9")
        self.assertEqual(self.reconcile(repo, token=bad).status,
                         "denied")

    def test_reconcile_partial_latches(self):
        repo = self.open_intent()
        repo._files["pilot/ai-sync-004/new_a.py"] = FILES[
            "pilot/ai-sync-004/new_a.py"]
        r = self.reconcile(repo)
        self.assertEqual(r.status, "latched")
        self.assertIsNotNone(r.latch_id)

    def test_reconcile_stale_snapshot_no_classification(self):
        repo = self.open_intent()
        repo.clock = NOW - timedelta(hours=1)
        r = self.reconcile(repo)
        self.assertEqual(r.status, "unknown_requires_reconciliation")


class SelfAttackRegressionTest(Base, unittest.TestCase):
    def test_same_content_race_in_window_latches(self):
        def race_same(repo):
            for path, content in FILES.items():
                repo._files[path] = content
            repo._parent = repo._head
            repo._head = "d" * 40
            repo._head_plan_fp = None
            repo.commit_count += 1
        self.repo.race_hook = race_same
        r = self.execute()
        self.assertEqual(r.status, "latched")
        self.assertIn("post_parent_mismatch", r.reasons)

    def test_attestation_extra_keys_rejected(self):
        latched = self.latch_via_race()
        att = make_attestation(latched.latch_id,
                               self.plan["content_fingerprint"])
        att["admin"] = True
        r = self.executor.clear_latch(
            latched.latch_id, att, verifier=lambda a: True,
            submitter="muse", now=NOW)
        self.assertEqual(r.status, "denied")

    def test_forged_latch_clear_in_journal_denies(self):
        from ledger_v4 import Ledger
        self.latch_via_race()
        ledger = Ledger(self.journal, anchor_path=self.anchor)
        with ledger.transaction():
            entries = ledger.entries()
        forged = dict(entries[-1]["data"]["record"])
        forged.update({
            "event_id": "degraded-clear-att-x",
            "phase": "latch_clear",
            "status": "latch_cleared_by_human",
            "approval_token_id": "att-x", "approver": "human",
            "commits_performed": 0, "new_head": None,
            "detail": "decision:resume_degraded",
            "content_fingerprint": "0" * 64})
        with ledger.transaction():
            ledger.append("processed", {
                "marker": [forged["event_id"],
                           forged["idempotency_key"]],
                "record": forged,
                "seen_ids": [forged["event_id"]], "seen_keys": []})
        fresh = DegradedExecutor(self.journal, self.anchor)
        other_files = {"pilot/ai-sync-004/other2.py": b"y\n"}
        plan2 = make_plan(other_files,
                          head=self.repo.snapshot()["head"],
                          key="degraded-key-2")
        r = self.execute(plan=plan2, files=other_files,
                         token=make_token(plan2, token_id="token-2"),
                         executor=fresh)
        self.assertEqual(r.status, "denied")
        self.assertEqual(self.repo.create_calls, 1)


class CasReadinessTest(unittest.TestCase):
    def full(self):
        return {"supports_expected_head_oid": True,
                "atomic_reject_on_head_mismatch_proven": True,
                "multi_file_single_commit_proven": True,
                "attribution_trailer_supported": True,
                "human_reviewed_switch": True,
                "competition_test_evidence_head": "c" * 40}

    def test_full_proof_switches_to_v6(self):
        decision, missing = assess_cas_readiness(self.full())
        self.assertEqual(decision, "use_v6_cas_executor")
        self.assertEqual(missing, ())

    def test_current_mcp_route_stays_degraded(self):
        caps = self.full()
        caps["supports_expected_head_oid"] = False
        caps["atomic_reject_on_head_mismatch_proven"] = False
        decision, missing = assess_cas_readiness(caps)
        self.assertEqual(decision, "stay_degraded_or_stop")
        self.assertIn("supports_expected_head_oid", missing)

    def test_truthy_forgery_stays_degraded(self):
        for bad in ("true", 1, [True]):
            caps = self.full()
            caps["atomic_reject_on_head_mismatch_proven"] = bad
            decision, _ = assess_cas_readiness(caps)
            self.assertEqual(decision, "stay_degraded_or_stop")

    def test_missing_evidence_stays_degraded(self):
        caps = self.full()
        del caps["competition_test_evidence_head"]
        decision, missing = assess_cas_readiness(caps)
        self.assertEqual(decision, "stay_degraded_or_stop")
        self.assertIn("competition_test_evidence_head", missing)


class FuzzTest(Base, unittest.TestCase):
    def test_fuzz_2000_no_exception_no_write(self):
        rng = random.Random(20270102)
        junk = [None, True, 1, 1.5, "x", "", b"bytes", [], {},
                {"a": 1}, ["a"], float("nan"), object()]
        writes = 0
        for i in range(2000):
            plan = rng.choice(junk + [self.plan])
            if type(plan) is dict and plan is self.plan:
                plan = dict(plan)
                plan[rng.choice(list(plan))] = rng.choice(junk)
            files = rng.choice(junk + [FILES, {"a": "not-bytes"},
                                       {1: b"x"}])
            token = rng.choice(junk + [self.token])
            if type(token) is dict and token is self.token:
                token = dict(token)
                token[rng.choice(list(token))] = rng.choice(junk)
            caps = rng.choice(junk + [{"supports_expected_head_oid":
                                       rng.choice(junk)}])
            decision, _ = assess_cas_readiness(caps)
            self.assertIn(decision, ("use_v6_cas_executor",
                                     "stay_degraded_or_stop"))
            att = rng.choice(junk + [make_attestation(
                "latch-x", "0" * 64)])
            r = self.executor.clear_latch(
                rng.choice(junk + ["latch-x"]), att,
                verifier=lambda a: rng.choice(junk + [True]),
                submitter=rng.choice(junk + ["muse"]), now=NOW)
            self.assertEqual(r.status, "denied")
            r = self.execute(plan=plan, files=files, token=token,
                             verifier=lambda t: rng.choice(
                                 junk + [True]))
            self.assertIn(r.status, ("denied", "already_committed",
                                     "unknown_requires_reconciliation",
                                     "latched", "committed_degraded"))
            writes = self.repo.create_calls
            self.assertLessEqual(writes, 1)
        # At most the one legitimate combination may have written;
        # in practice mutations above keep it at zero or one.
        self.assertLessEqual(self.repo.commit_count, 1)


if __name__ == "__main__":
    unittest.main()
