"""Tests for conditional_write_v5 (plan, dry-run gate, recorder)."""
import copy
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone

from conditional_write_v5 import PlanRecorder, build_write_plan, \
    evaluate_gate, plan_from_v4_record

HEAD = "a" * 40
OTHER_HEAD = "b" * 40
NOW = datetime(2027, 1, 2, 0, 0, tzinfo=timezone.utc)
FILES = {"pilot/ai-sync-004/new_a.py": b"a = 1\n",
         "pilot/ai-sync-004/new_b.md": b"# b\n"}


def make_plan(files=None, key="submit-001", head=HEAD, now=NOW):
    files = FILES if files is None else files
    plan, errors = build_write_plan(
        repo="b115a025-netizen/ai-collaboration-hub",
        ref="refs/heads/sandbox-v07", expected_head=head, files=files,
        permitted_paths=set(files), idempotency_key=key, now=now)
    assert not errors, errors
    return plan


def make_token(plan, **over):
    token = {
        "token_id": "approval-001",
        "plan_fingerprint": plan["plan_fingerprint"],
        "expected_head": plan["expected_head"],
        "manifest_fingerprint": plan["manifest_fingerprint"],
        "repo": plan["repo"],
        "ref": plan["ref"],
        "approver": "human-keita",
        "issued_at": "2027-01-02T00:00:00Z",
        "expires_at": "2027-01-02T01:00:00Z",
    }
    token.update(over)
    return token


def gate(plan, files=None, token=None, **over):
    kw = dict(observed_head=HEAD, observed_at=NOW,
              existing_paths={"pilot/ai-sync-004/old.py"},
              approval_token=make_token(plan) if token is None else token,
              approval_verifier=lambda t: True,
              submitter="anko", now=NOW)
    kw.update(over)
    return evaluate_gate(plan, FILES if files is None else files, **kw)


class PlanTests(unittest.TestCase):
    def test_plan_shape_and_fingerprints(self):
        plan = make_plan()
        self.assertEqual(plan["file_count"], 2)
        self.assertEqual(plan["total_bytes"],
                         sum(len(v) for v in FILES.values()))
        self.assertEqual(len(plan["plan_fingerprint"]), 64)
        self.assertNotEqual(plan["plan_fingerprint"],
                            plan["content_fingerprint"])

    def test_permitted_must_equal_manifest(self):
        for permitted in (set(FILES) | {"pilot/x/extra.py"},
                          {"pilot/ai-sync-004/new_a.py"},
                          list(FILES)):
            plan, errors = build_write_plan(
                repo="o/r", ref="refs/heads/main", expected_head=HEAD,
                files=FILES, permitted_paths=permitted,
                idempotency_key="k1", now=NOW)
            self.assertIsNone(plan)
            self.assertTrue(errors)

    def test_bad_targets_deny(self):
        base = dict(repo="o/r", ref="refs/heads/main",
                    expected_head=HEAD, files=FILES,
                    permitted_paths=set(FILES),
                    idempotency_key="k1", now=NOW)
        for over in (dict(repo="no-slash"), dict(repo="../x"),
                     dict(repo="o/r.git"), dict(ref="main"),
                     dict(ref="refs/heads/../main"),
                     dict(ref="refs/heads/a//b"),
                     dict(expected_head="A" * 40),
                     dict(expected_head="a" * 39),
                     dict(idempotency_key=""),
                     dict(idempotency_key=True),
                     dict(now=datetime(2027, 1, 2))):
            plan, errors = build_write_plan(**{**base, **over})
            self.assertIsNone(plan, over)
            self.assertTrue(errors, over)


class GateTests(unittest.TestCase):
    def test_executable_dry_run(self):
        result = gate(make_plan())
        self.assertTrue(result.executable)
        self.assertEqual(result.status, "executable_dry_run")
        self.assertEqual(result.writes_performed, 0)
        self.assertFalse(result.recorded)

    def test_head_mismatch_and_stale_observation_deny(self):
        plan = make_plan()
        self.assertEqual(gate(plan, observed_head=OTHER_HEAD).reasons,
                         ("head_mismatch",))
        self.assertEqual(
            gate(plan, observed_at=NOW - timedelta(seconds=301)).reasons,
            ("observation_stale",))
        self.assertEqual(
            gate(plan, observed_at=NOW + timedelta(seconds=61)).reasons,
            ("observation_from_future",))

    def test_existing_path_denies_create_new(self):
        plan = make_plan()
        result = gate(plan, existing_paths=set(FILES))
        self.assertEqual(result.reasons,
                         ("artifact_path_already_exists",))
        self.assertEqual(gate(plan, existing_paths=None).reasons,
                         ("bad_existing_paths",))

    def test_tampered_plan_or_bytes_deny(self):
        plan = make_plan()
        for mutate in (
                lambda p: p.update(expected_head=OTHER_HEAD),
                lambda p: p.update(total_bytes=1),
                lambda p: p.update(file_count=True),
                lambda p: p.update(extra="x"),
                lambda p: p["manifest"][0].update(size=999),
                lambda p: p.update(repo="evil/repo")):
            tampered = copy.deepcopy(plan)
            mutate(tampered)
            self.assertFalse(gate(tampered).executable)
        swapped = dict(FILES)
        swapped["pilot/ai-sync-004/new_a.py"] = b"a = 2\n"
        self.assertFalse(gate(plan, files=swapped).executable)

    def test_approval_failures_deny(self):
        plan = make_plan()
        cases = [
            (None, {}),
            (make_token(plan, expires_at="2027-01-02T00:00:00Z"), {}),
            (make_token(plan, issued_at="2027-01-02T00:02:00Z",
                        expires_at="2027-01-02T02:00:00Z"), {}),
            (make_token(plan, plan_fingerprint="0" * 64), {}),
            (make_token(plan, expected_head=OTHER_HEAD), {}),
            (make_token(plan, approver="anko"), {}),
            (make_token(plan, approver="system"), {}),
            (make_token(plan, extra=1), {}),
            (make_token(plan), dict(approval_verifier=None)),
            (make_token(plan), dict(approval_verifier=lambda t: 1)),
            (make_token(plan), dict(approval_verifier=lambda t: "yes")),
            (make_token(plan), dict(approval_verifier=lambda t: False)),
        ]
        for token, over in cases:
            result = gate(plan, token=token, **over) \
                if token is not None else gate(
                    plan, token={}, **over)
            self.assertFalse(result.executable, (token, over))
            self.assertEqual(result.writes_performed, 0)

    def test_expired_token_and_stale_plan_deny(self):
        plan = make_plan()
        later = NOW + timedelta(hours=2)
        result = gate(plan, observed_at=later, now=later)
        self.assertFalse(result.executable)
        self.assertIn(result.reasons[0],
                      ("plan_stale", "approval_token_expired"))


class RecorderTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.ledger = os.path.join(self.dir.name, "ledger.jsonl")
        self.anchor = os.path.join(self.dir.name, "anchor.json")

    def tearDown(self):
        self.dir.cleanup()

    def record(self, recorder, plan, token=None):
        return recorder.record_if_executable(
            plan, FILES, observed_head=HEAD, observed_at=NOW,
            existing_paths=set(),
            approval_token=make_token(plan) if token is None else token,
            approval_verifier=lambda t: True, submitter="anko", now=NOW)

    def test_record_once_duplicate_after_restart(self):
        plan = make_plan()
        first = self.record(PlanRecorder(self.ledger, self.anchor), plan)
        self.assertTrue(first.executable)
        self.assertTrue(first.recorded)
        self.assertEqual(first.writes_performed, 0)
        second = self.record(PlanRecorder(self.ledger, self.anchor), plan)
        self.assertEqual(second.status, "duplicate")
        self.assertFalse(second.recorded)
        with open(self.ledger, "rb") as fh:
            self.assertEqual(len(fh.read().strip().split(b"\n")), 1)

    def test_new_key_same_content_still_duplicate(self):
        plan = make_plan()
        self.record(PlanRecorder(self.ledger, self.anchor), plan)
        plan2 = make_plan(key="submit-002")
        token2 = make_token(plan2, token_id="approval-002")
        result = self.record(PlanRecorder(self.ledger, self.anchor),
                             plan2, token=token2)
        self.assertEqual(result.status, "duplicate")
        self.assertEqual(result.reasons,
                         ("plan_content_already_recorded",))

    def test_token_reuse_for_other_plan_denies(self):
        plan = make_plan()
        self.record(PlanRecorder(self.ledger, self.anchor), plan)
        other_files = {"pilot/ai-sync-004/other.py": b"x\n"}
        plan2 = make_plan(files=other_files, key="submit-003")
        token2 = make_token(plan2)  # same token_id approval-001
        recorder = PlanRecorder(self.ledger, self.anchor)
        result = recorder.record_if_executable(
            plan2, other_files, observed_head=HEAD, observed_at=NOW,
            existing_paths=set(), approval_token=token2,
            approval_verifier=lambda t: True, submitter="anko", now=NOW)
        self.assertEqual(result.status, "denied")
        self.assertEqual(result.reasons, ("approval_token_reuse",))

    def test_denied_gate_records_nothing(self):
        plan = make_plan()
        recorder = PlanRecorder(self.ledger, self.anchor)
        result = recorder.record_if_executable(
            plan, FILES, observed_head=OTHER_HEAD, observed_at=NOW,
            existing_paths=set(), approval_token=make_token(plan),
            approval_verifier=lambda t: True, submitter="anko", now=NOW)
        self.assertFalse(result.executable)
        self.assertFalse(os.path.exists(self.ledger))

    def test_concurrent_recorders_record_once(self):
        plan = make_plan()
        results = []

        def run():
            results.append(self.record(
                PlanRecorder(self.ledger, self.anchor), plan))

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r.recorded), 1)
        self.assertEqual(
            sum(1 for r in results if r.status == "duplicate"), 3)

    def test_corrupt_ledger_denies(self):
        plan = make_plan()
        self.record(PlanRecorder(self.ledger, self.anchor), plan)
        with open(self.ledger, "ab") as fh:
            fh.write(b"garbage\n")
        plan2 = make_plan(files={"pilot/ai-sync-004/z.py": b"z\n"},
                          key="submit-009")
        recorder = PlanRecorder(self.ledger, self.anchor)
        result = recorder.record_if_executable(
            plan2, {"pilot/ai-sync-004/z.py": b"z\n"},
            observed_head=HEAD, observed_at=NOW, existing_paths=set(),
            approval_token=make_token(plan2, token_id="approval-009"),
            approval_verifier=lambda t: True, submitter="anko", now=NOW)
        self.assertEqual(result.status, "denied")
        self.assertTrue(result.reasons[0].startswith("ledger_failure"))


class AdapterTests(unittest.TestCase):
    def test_v4_record_adapter_reverifies(self):
        import hashlib
        record = {
            "status": "submitted_awaiting_review",
            "head": HEAD,
            "manifest": [
                {"path": p, "length": len(FILES[p]),
                 "sha256": hashlib.sha256(FILES[p]).hexdigest()}
                for p in sorted(FILES)],
        }
        plan, errors = plan_from_v4_record(
            record, FILES, repo="o/r", ref="refs/heads/main",
            permitted_paths=set(FILES), idempotency_key="k1", now=NOW)
        self.assertEqual(errors, [])
        self.assertEqual(plan["expected_head"], HEAD)
        bad = copy.deepcopy(record)
        bad["manifest"][0]["length"] = 999
        plan2, errors2 = plan_from_v4_record(
            bad, FILES, repo="o/r", ref="refs/heads/main",
            permitted_paths=set(FILES), idempotency_key="k1", now=NOW)
        self.assertIsNone(plan2)
        self.assertTrue(errors2)


if __name__ == "__main__":
    unittest.main()


class SelfAttackRegressionTests(unittest.TestCase):
    """Holes found by self-attack after first implementation."""

    def test_case_insensitive_existing_path_denies(self):
        files = {"pilot/X/New.py": b"x\n"}
        plan = make_plan(files=files, key="k-case")
        result = evaluate_gate(
            plan, files, observed_head=HEAD, observed_at=NOW,
            existing_paths={"pilot/x/new.py"},
            approval_token=make_token(plan),
            approval_verifier=lambda t: True, submitter="anko", now=NOW)
        self.assertEqual(result.reasons,
                         ("artifact_path_already_exists",))

    def test_token_predating_plan_denies(self):
        plan = make_plan()
        token = make_token(plan,
                           issued_at="2027-01-01T01:00:00Z",
                           expires_at="2027-01-02T01:00:00Z")
        self.assertEqual(gate(plan, token=token).reasons,
                         ("approval_token_predates_plan",))

    def test_invalid_ref_segments_deny(self):
        for ref in ("refs/heads/a.lock/b", "refs/heads/x.",
                    "refs/heads/.hidden"):
            plan, errors = build_write_plan(
                repo="o/r", ref=ref, expected_head=HEAD, files=FILES,
                permitted_paths=set(FILES), idempotency_key="k1",
                now=NOW)
            self.assertIsNone(plan, ref)
            self.assertTrue(errors, ref)

    def test_malformed_prior_v5_record_denies_recording(self):
        from ledger_v4 import Ledger
        with tempfile.TemporaryDirectory() as d:
            lp = os.path.join(d, "l.jsonl")
            ap = os.path.join(d, "a.json")
            led = Ledger(lp, anchor_path=ap)
            with led.transaction():
                led.append("processed", {
                    "marker": ["x", "y"],
                    "record": {"event_id": "x", "idempotency_key": "y",
                               "kind": "conditional_write_plan_dry_run"},
                    "seen_ids": ["x"], "seen_keys": ["y"]})
            plan = make_plan()
            result = PlanRecorder(lp, ap).record_if_executable(
                plan, FILES, observed_head=HEAD, observed_at=NOW,
                existing_paths=set(), approval_token=make_token(plan),
                approval_verifier=lambda t: True, submitter="anko",
                now=NOW)
            self.assertEqual(result.status, "denied")
            self.assertEqual(result.reasons,
                             ("ledger_semantic_corrupt",))
            self.assertFalse(result.recorded)

    def test_gate_never_raises_on_garbage(self):
        import random
        rng = random.Random(20270102)
        garbage = [None, True, 1, 1.5, "x", b"x", [], {}, [None],
                   {"a": [1, {"b": None}]}, float("nan")]
        for _ in range(500):
            plan = rng.choice(garbage)
            result = evaluate_gate(
                plan, rng.choice(garbage),
                observed_head=rng.choice(garbage),
                observed_at=rng.choice(garbage),
                existing_paths=rng.choice(garbage),
                approval_token=rng.choice(garbage),
                approval_verifier=rng.choice(garbage),
                submitter=rng.choice(garbage),
                now=rng.choice(garbage))
            self.assertFalse(result.executable)
            self.assertEqual(result.writes_performed, 0)
