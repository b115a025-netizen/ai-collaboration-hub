"""Tests for integration v12 composite post-verification.

Simulation only; no real GitHub write. Self-test passage is not
adoption or formal approval.
"""
import os
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from composite_executor_v12 import (
    CompositeExecutor, SimulatedCompositeRepo, extract_fingerprint,
    plan_fingerprint)

HEAD = "a" * 40
FILES = {"pilot/ai-sync-004/new-a.txt": b"alpha\n",
         "pilot/ai-sync-004/new-b.txt": b"beta\n"}
BASE = {"README.md": b"readme\n", "pilot/ai-sync-004/old.txt": b"old\n"}
NOW = datetime(2027, 1, 2, 21, 0, tzinfo=timezone.utc)


def make_repo():
    return SimulatedCompositeRepo(HEAD, dict(BASE))


def run(ex, repo, files=FILES, head=HEAD):
    return ex.execute(files, head, transport=repo,
                      submitter="muse", approver="human")


class HappyPath(unittest.TestCase):
    def test_commit_composite(self):
        ex, repo = CompositeExecutor(), make_repo()
        r = run(ex, repo)
        self.assertEqual(r.status, "committed_composite", r.reasons)
        self.assertEqual(r.writes_attempted, 1)
        self.assertEqual(repo.create_calls, 1)
        self.assertEqual(r.new_head, repo.head)

    def test_second_plan_on_new_head(self):
        ex, repo = CompositeExecutor(), make_repo()
        r1 = run(ex, repo)
        r2 = run(ex, repo, {"pilot/ai-sync-004/new-c.txt": b"c\n"},
                 r1.new_head)
        self.assertEqual(r2.status, "committed_composite", r2.reasons)

    def test_long_history_beyond_series_window(self):
        # Regression (self-attack): post series must be read with
        # one extra entry or the tail check always latches once
        # history exceeds SERIES_WINDOW.
        repo = make_repo()
        for i in range(10):
            repo.external_commit("hist%d.txt" % i, b"h\n")
        ex = CompositeExecutor()
        r = run(ex, repo, head=repo.head)
        self.assertEqual(r.status, "committed_composite", r.reasons)

    def test_string_content_accepted(self):
        ex, repo = CompositeExecutor(), make_repo()
        r = run(ex, repo, {"x.txt": "hello\n"})
        self.assertEqual(r.status, "committed_composite", r.reasons)


class PreWriteDeny(unittest.TestCase):
    def test_head_mismatch_zero_writes_no_latch(self):
        ex, repo = CompositeExecutor(), make_repo()
        r = run(ex, repo, head="b" * 40)
        self.assertEqual(r.status, "denied_pre_write")
        self.assertEqual(repo.create_calls, 0)
        # No latch: a corrected plan may proceed.
        self.assertEqual(run(ex, repo).status, "committed_composite")

    def test_target_exists(self):
        ex, repo = CompositeExecutor(), make_repo()
        r = run(ex, repo, {"README.md": b"x"})
        self.assertEqual(r.status, "denied_pre_write")
        self.assertEqual(repo.create_calls, 0)

    def test_head_moves_between_gate_and_reobserve(self):
        ex, repo = CompositeExecutor(), make_repo()
        orig = repo.tree_snapshot
        calls = {"n": 0}

        def moving(sha):
            calls["n"] += 1
            if calls["n"] == 2:
                repo.external_commit("other.txt", b"o\n")
            return orig(sha)
        repo.tree_snapshot = moving
        r = run(ex, repo)
        self.assertEqual(r.status, "denied_pre_write_head_moved")
        self.assertEqual(repo.create_calls, 0)

    def test_cas_transport_refused(self):
        ex, repo = CompositeExecutor(), make_repo()
        repo.supports_cas = True
        r = run(ex, repo)
        self.assertEqual(r.status, "denied_use_cas_executor")
        self.assertEqual(repo.create_calls, 0)

    def test_invalid_inputs(self):
        ex, repo = CompositeExecutor(), make_repo()
        for files, head in [({}, HEAD), ({"../x": b"a"}, HEAD),
                            ({"/abs": b"a"}, HEAD),
                            ({"a\\b": b"a"}, HEAD),
                            ({"a//b": b"a"}, HEAD),
                            ({"x": 123}, HEAD), (FILES, "A" * 40),
                            (FILES, "short"), ("nope", HEAD)]:
            r = run(ex, repo, files, head)
            self.assertEqual(r.status, "denied_invalid_input",
                             (files, head))
        r = ex.execute(FILES, HEAD, transport=repo,
                       submitter="muse", approver="muse")
        self.assertEqual(r.status, "denied_invalid_input")
        self.assertEqual(repo.create_calls, 0)


class PostVerifyLatch(unittest.TestCase):
    def assert_latches(self, repo, ex=None):
        ex = ex or CompositeExecutor()
        r = run(ex, repo)
        self.assertTrue(r.status.startswith("latched"), r)
        self.assertIsNotNone(r.latch_id)
        # Latched: further executes denied, no extra writes.
        calls = repo.create_calls
        r2 = run(ex, repo, {"z.txt": b"z"}, repo.head)
        self.assertEqual(r2.status, "denied_latched")
        self.assertEqual(repo.create_calls, calls)
        return r

    def test_competitor_in_window_unrelated_file(self):
        repo = make_repo()
        repo.race_hook = lambda r: r.external_commit("other.txt", b"o")
        r = self.assert_latches(repo)
        self.assertIn("series_adjacency_mismatch", r.reasons)

    def test_competitor_same_files_same_content(self):
        repo = make_repo()

        def race(r):
            for p, c in FILES.items():
                r.external_commit(p, c)
        repo.race_hook = race
        self.assert_latches(repo)

    def test_competitor_after_our_write(self):
        repo = make_repo()
        orig = repo.unconditional_create

        def create(files, message):
            head = orig(files, message)
            repo.external_commit("after.txt", b"a")
            return head
        repo.unconditional_create = create
        r = self.assert_latches(repo)
        self.assertIn("head_not_returned_head", r.reasons)

    def test_fail_modes_latch(self):
        for mode in ["before_commit_raise", "after_commit_raise",
                     "extra_file", "delete_other", "modify_other",
                     "missing_file", "lie_success", "no_attribution",
                     "wrong_fingerprint", "incomplete_files",
                     "modify_target_status"]:
            with self.subTest(mode=mode):
                repo = make_repo()
                repo.fail_mode = mode
                self.assert_latches(repo)

    def test_no_retry_on_ambiguous(self):
        repo = make_repo()
        repo.fail_mode = "after_commit_raise"
        ex = CompositeExecutor()
        r = run(ex, repo)
        self.assertEqual(r.status, "latched_transport_ambiguous")
        self.assertIsNone(r.writes_attempted)
        self.assertEqual(repo.create_calls, 1)


class MalformedTransport(unittest.TestCase):
    """Untrusted transport returns must latch/deny, never raise."""

    def wrap_post(self, repo, attr, fn):
        orig = getattr(repo, attr)
        state = {"wrote": False}
        orig_create = repo.unconditional_create

        def create(files, message):
            head = orig_create(files, message)
            state["wrote"] = True
            return head
        repo.unconditional_create = create

        def wrapped(*args):
            if state["wrote"]:
                return fn(orig, *args)
            return orig(*args)
        setattr(repo, attr, wrapped)
        return repo

    def test_duplicate_changed_entries(self):
        repo = make_repo()

        def dup(orig, sha):
            resp = orig(sha)
            resp["files"] = resp["files"] + resp["files"][:1]
            return resp
        self.wrap_post(repo, "get_commit_files", dup)
        r = run(CompositeExecutor(), repo)
        self.assertTrue(r.status.startswith("latched"), r)
        self.assertIn("commit_files_unverifiable", r.reasons)

    def test_commit_files_wrong_sha(self):
        repo = make_repo()
        self.wrap_post(repo, "get_commit_files",
                       lambda orig, sha: {"sha": "c" * 40, "files": [],
                                          "files_complete": True})
        r = run(CompositeExecutor(), repo)
        self.assertIn("commit_files_unverifiable", r.reasons)

    def test_tree_wrong_commit(self):
        repo = make_repo()

        def wrong(orig, sha):
            resp = orig(sha)
            resp["commit"] = "d" * 40
            return resp
        self.wrap_post(repo, "tree_snapshot", wrong)
        r = run(CompositeExecutor(), repo)
        self.assertIn("post_tree_unverifiable", r.reasons)

    def test_tree_missing_sha256_blob_only(self):
        repo = make_repo()

        def strip(orig, sha):
            resp = orig(sha)
            for meta in resp["entries"].values():
                meta["sha256"] = meta["blob"] + "0" * 24
            return resp
        self.wrap_post(repo, "tree_snapshot", strip)
        r = run(CompositeExecutor(), repo)
        self.assertTrue(r.status.startswith("latched"), r)

    def test_series_with_parents_field_rejected(self):
        # A transport suddenly offering parents changes the shape;
        # strict validation refuses rather than silently trusting it.
        repo = make_repo()

        def add_parents(orig, limit):
            series = orig(limit)
            for e in series:
                e["parents"] = [HEAD]
            return series
        self.wrap_post(repo, "list_commits", add_parents)
        r = run(CompositeExecutor(), repo)
        self.assertTrue(r.status.startswith("latched"), r)

    def test_post_read_raises(self):
        repo = make_repo()

        def boom(orig, sha):
            raise RuntimeError("read failed")
        self.wrap_post(repo, "get_commit_files", boom)
        r = run(CompositeExecutor(), repo)
        self.assertTrue(r.status.startswith("latched"), r)
        self.assertEqual(repo.create_calls, 1)

    def test_head_moves_during_verify(self):
        repo = make_repo()
        orig = repo.tree_snapshot
        state = {"moved": False}

        def moving(sha):
            resp = orig(sha)
            if sha == repo.head and sha != HEAD and not state["moved"]:
                state["moved"] = True
                repo.external_commit("during.txt", b"d")
            return resp
        repo.tree_snapshot = moving
        r = run(CompositeExecutor(), repo)
        self.assertTrue(r.status.startswith("latched"), r)


class FingerprintTrailer(unittest.TestCase):
    FP = "e" * 64

    def test_exact_trailer(self):
        self.assertEqual(
            extract_fingerprint("msg\n\nPlan-Fingerprint: " + self.FP),
            self.FP)

    def test_rejects_variants(self):
        fp = self.FP
        for msg in ["Plan-Fingerprint: " + fp + "\nmore",
                    "x Plan-Fingerprint: " + fp,
                    "Plan-Fingerprint: " + fp.upper(),
                    "Plan-Fingerprint:" + fp,
                    "plan-fingerprint: " + fp,
                    "Plan-Fingerprint: " + fp + "\n"
                    "Plan-Fingerprint: " + fp,
                    "m\r\n\r\nPlan-Fingerprint: " + fp,
                    "m\n\nPlan-Fingerprint: " + fp + " ",
                    "", None, 42, "no trailer"]:
            self.assertIsNone(extract_fingerprint(msg), repr(msg))


class LatchClear(unittest.TestCase):
    def latched(self, latch_path=None):
        repo = make_repo()
        repo.fail_mode = "extra_file"
        ex = CompositeExecutor(latch_path=latch_path,
                               clock=lambda: NOW)
        r = run(ex, repo)
        assert r.status.startswith("latched")
        return ex, repo, r

    def attestation(self, r, **over):
        att = {"attestation_id": "att-1", "latch_id": r.latch_id,
               "plan_fingerprint": r.plan_fingerprint,
               "decision": "resume_degraded", "attester": "human",
               "issued_at": NOW - timedelta(minutes=5),
               "expires_at": NOW + timedelta(hours=1)}
        att.update(over)
        return att

    def test_clear_then_new_plan(self):
        ex, repo, r = self.latched()
        out = ex.clear_latch(self.attestation(r),
                             verifier=lambda a: True)
        self.assertEqual(out.status, "latch_cleared")
        repo.fail_mode = None
        r2 = run(ex, repo, {"z.txt": b"z"}, repo.head)
        self.assertEqual(r2.status, "committed_composite", r2.reasons)

    def test_clear_rejections(self):
        cases = [
            ({"attester": "muse"}, lambda a: True),          # submitter
            ({"decision": "resume"}, lambda a: True),
            ({"latch_id": "latch-v12-99"}, lambda a: True),
            ({"plan_fingerprint": "0" * 64}, lambda a: True),
            ({"expires_at": NOW - timedelta(minutes=1)},
             lambda a: True),                                # expired
            ({"issued_at": NOW + timedelta(minutes=1),
              "expires_at": NOW + timedelta(hours=2)},
             lambda a: True),                                # future
            ({"issued_at": NOW - timedelta(days=2),
              "expires_at": NOW + timedelta(hours=1)},
             lambda a: True),                                # TTL
            ({"admin": True}, lambda a: True),               # extra key
            ({}, lambda a: 1),                               # truthy
            ({}, lambda a: "yes"),
            ({}, lambda a: (_ for _ in ()).throw(RuntimeError())),
        ]
        for over, verifier in cases:
            with self.subTest(over=over):
                ex, repo, r = self.latched()
                out = ex.clear_latch(self.attestation(r, **over),
                                     verifier=verifier)
                self.assertEqual(out.status, "denied_latch_clear")

    def test_attestation_replay(self):
        ex, repo, r = self.latched()
        att = self.attestation(r)
        self.assertEqual(
            ex.clear_latch(att, verifier=lambda a: True).status,
            "latch_cleared")
        # Latch again, then replay the same attestation id.
        repo.fail_mode = "extra_file"
        r2 = run(ex, repo, {"z.txt": b"z"}, repo.head)
        self.assertTrue(r2.status.startswith("latched"))
        att2 = self.attestation(r2)  # same attestation_id "att-1"
        out = ex.clear_latch(att2, verifier=lambda a: True)
        self.assertEqual(out.status, "denied_latch_clear")

    def test_latch_persists_across_restart(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "latch.json")
            ex, repo, r = self.latched(latch_path=path)
            ex2 = CompositeExecutor(latch_path=path, clock=lambda: NOW)
            out = run(ex2, repo, {"z.txt": b"z"}, repo.head)
            self.assertEqual(out.status, "denied_latched")
            self.assertEqual(out.latch_id, r.latch_id)

    def test_corrupt_latch_file_denies(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "latch.json")
            with open(path, "wb") as fh:
                fh.write(b"{not json")
            ex = CompositeExecutor(latch_path=path)
            repo = make_repo()
            r = run(ex, repo)
            self.assertEqual(r.status, "denied_latch_corrupt")
            self.assertEqual(repo.create_calls, 0)


class Fuzz(unittest.TestCase):
    def test_malformed_transport_fuzz_no_exception(self):
        rng = random.Random(20270102)
        junk = [None, 0, 1, True, "x", [], {}, [None], {"sha": 1},
                [{"sha": HEAD}], b"bytes", 3.5, ["a"] * 100]
        for i in range(500):
            repo = make_repo()
            attr = rng.choice(["list_commits", "get_commit_files",
                               "tree_snapshot", "unconditional_create"])
            value = rng.choice(junk)
            setattr(repo, attr, lambda *a, v=value: v)
            ex = CompositeExecutor()
            r = run(ex, repo)  # must never raise
            self.assertIn(r.status.split("_")[0],
                          ("committed", "denied", "latched"), (i, r))
            self.assertLessEqual(repo.create_calls, 1)


if __name__ == "__main__":
    unittest.main()
