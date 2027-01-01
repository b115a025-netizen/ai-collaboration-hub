"""Synthetic tests: P1 supervisor rev2 + P3 validator v5 rev2."""
import hashlib
import math
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone

from supervisor_p1_rev2 import Permit, Scope, Supervisor
from validator_v5_rev2 import fingerprint, parse_event_json, validate_event

HEAD = "f" * 40
INCIDENT = "a" * 64
INCIDENT2 = "d" * 64
SCOPE = Scope("b115a025-netizen/ai-collaboration-hub", "refs/heads/sandbox-v07",
              "pilot/ai-sync-004/supervisor_p1_rev2.py", "create_new_file")


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class ReplayStore:
    """Durable-store stand-in: shared across 'restarts' in tests."""

    def __init__(self):
        self.claimed = set()
        self.lock = threading.Lock()

    def claim_nonce(self, nonce):
        with self.lock:
            if nonce in self.claimed:
                return False
            self.claimed.add(nonce)
            return True


def make_supervisor(clock=None, verifier=None, store=None):
    clock = clock or Clock()
    store = store if store is not None else ReplayStore()
    if verifier is None:
        verifier = lambda claim: True
    return Supervisor(verifier=verifier, replay_store=store,
                      clock=clock), clock, store


_nonce = [0]


def attest_claim(sup, clock, incident=INCIDENT, covered=None, **over):
    _nonce[0] += 1
    claim = {"kind": "fresh_attestation", "session_id": sup.session_id,
             "head": HEAD, "scope": SCOPE.as_dict(),
             "incident_fingerprint": incident,
             "reconciled_incidents": covered or [incident],
             "monitor_status": "healthy",
             "nonce": f"nonce-{_nonce[0]:020d}",
             "expires_at": clock.now + 60}
    claim.update(over)
    return claim


def attested_supervisor(clock=None, store=None, verifier=None):
    sup, clock, store = make_supervisor(clock, verifier, store)
    assert sup.attest(attest_claim(sup, clock))
    return sup, clock, store


def issue(sup):
    return sup.issue_permit(HEAD, SCOPE, INCIDENT, "healthy")


class SupervisorRev2Tests(unittest.TestCase):
    def test_restart_denies_until_fresh_attestation_no_rereport(self):
        # Double persistence failure, restart, failure never re-reported:
        # the fresh instance still issues nothing until attestation.
        sup, clock, store = attested_supervisor()
        old_permit = issue(sup)
        self.assertTrue(sup.consume_permit(old_permit, HEAD, SCOPE, "healthy"))
        restarted, _, _ = make_supervisor(clock=clock, store=store)
        self.assertIsNone(issue(restarted))  # no re-report needed to deny
        self.assertFalse(
            restarted.consume_permit(old_permit, HEAD, SCOPE, "healthy"))
        self.assertTrue(restarted.attest(attest_claim(restarted, clock)))
        permit = issue(restarted)
        self.assertIsNotNone(permit)
        self.assertTrue(
            restarted.consume_permit(permit, HEAD, SCOPE, "healthy"))
        self.assertFalse(  # replay
            restarted.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_forged_claims_denied_verifier_bound_to_all_fields(self):
        clock = Clock()
        seen = []

        def verifier(claim):
            seen.append(claim)
            return claim.get("head") == HEAD  # rejects other heads

        sup, _, _ = make_supervisor(clock=clock, verifier=verifier)
        bad = attest_claim(sup, clock, head="e" * 40)
        self.assertFalse(sup.attest(bad))  # verifier saw and rejected head
        self.assertEqual(seen[-1]["scope"], SCOPE.as_dict())
        self.assertEqual(seen[-1]["incident_fingerprint"], INCIDENT)
        self.assertTrue(sup.attest(attest_claim(sup, clock)))
        # Permit only for exactly the attested tuple.
        self.assertIsNone(sup.issue_permit("e" * 40, SCOPE, INCIDENT,
                                           "healthy"))
        other_scope = replace(SCOPE, path="pilot/ai-sync-004/other.py")
        self.assertIsNone(sup.issue_permit(HEAD, other_scope, INCIDENT,
                                           "healthy"))
        self.assertIsNone(sup.issue_permit(HEAD, SCOPE, INCIDENT2, "healthy"))
        # Forged permit / wrong session claim.
        permit = issue(sup)
        forged = replace(permit, permit_id="0" * 32)
        self.assertFalse(sup.consume_permit(forged, HEAD, SCOPE, "healthy"))
        # Verifier returning non-True / raising denies.
        for v in (lambda c: 1, lambda c: "yes",
                  lambda c: (_ for _ in ()).throw(RuntimeError())):
            s2, _, _ = make_supervisor(clock=clock, verifier=v)
            self.assertFalse(s2.attest(attest_claim(s2, clock)))

    def test_stale_permits_invalidated_by_failure_and_recovery(self):
        sup, clock, _ = attested_supervisor()
        permit = issue(sup)
        self.assertTrue(sup.report_failure("persistence_failure", INCIDENT,
                                           all_storage_failed=True))
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))
        claim = attest_claim(sup, clock, kind="reconciliation")
        self.assertTrue(sup.attest(claim))
        # Recovery does not resurrect the pre-failure permit.
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))
        self.assertIsNotNone(issue(sup))

    def test_malformed_failure_report_latches_and_preserves_incident(self):
        sup, clock, _ = attested_supervisor()
        permit = issue(sup)
        self.assertTrue(sup.report_failure("monitor_crash", INCIDENT))
        # Malformed reports latch too and cannot erase the known incident.
        self.assertFalse(sup.report_failure("bogus_kind", "not-hex"))
        self.assertFalse(sup.report_failure(None, None))
        self.assertIsNone(issue(sup))
        # Attestation covering a different incident only: denied.
        wrong = attest_claim(sup, clock, incident=INCIDENT2,
                             covered=[INCIDENT2])
        self.assertFalse(sup.attest(wrong))
        # Covering both the known incident and the unknown state: allowed.
        ok = attest_claim(sup, clock, covered=sorted([INCIDENT, INCIDENT2]))
        self.assertTrue(sup.attest(ok))
        self.assertFalse(sup.consume_permit(permit, HEAD, SCOPE, "healthy"))

    def test_unavailable_and_unhealthy_invalidate_all_permits(self):
        sup, clock, _ = attested_supervisor()
        p1, p2 = issue(sup), issue(sup)
        sup.set_available(False)
        self.assertFalse(sup.consume_permit(p1, HEAD, SCOPE, "healthy"))
        sup.set_available(True)  # recovery alone does not clear latch
        self.assertIsNone(issue(sup))
        self.assertTrue(sup.attest(attest_claim(sup, clock)))
        self.assertFalse(sup.consume_permit(p2, HEAD, SCOPE, "healthy"))
        p3 = issue(sup)
        self.assertFalse(sup.consume_permit(p3, HEAD, SCOPE, "unknown"))
        self.assertIsNone(issue(sup))  # latched by unhealthy observation
        self.assertTrue(sup.attest(attest_claim(sup, clock)))
        self.assertFalse(sup.consume_permit(p3, HEAD, SCOPE, "healthy"))

    def test_replay_across_restarts_needs_external_store(self):
        clock, store = Clock(), ReplayStore()
        sup, _, _ = make_supervisor(clock=clock, store=store)
        claim = attest_claim(sup, clock)
        self.assertTrue(sup.attest(claim))
        # Same nonce after restart (new session in claim): external store
        # still rejects it.
        restarted, _, _ = make_supervisor(clock=clock, store=store)
        replay = dict(claim, session_id=restarted.session_id)
        self.assertFalse(restarted.attest(replay))
        # No external store: attestation denied (fail closed).
        nostore = Supervisor(verifier=lambda c: True, clock=clock)
        self.assertFalse(nostore.attest(attest_claim(nostore, clock)))

    def test_nonfinite_expiry_and_ttl_rejected(self):
        sup, clock, _ = make_supervisor()
        for exp in (math.inf, math.nan, -math.inf, True, "soon"):
            self.assertFalse(sup.attest(
                attest_claim(sup, clock, expires_at=exp)), exp)
        self.assertTrue(sup.attest(attest_claim(sup, clock)))
        for ttl in (math.inf, math.nan, 0, -1, 301, True):
            self.assertIsNone(sup.issue_permit(HEAD, SCOPE, INCIDENT,
                                               "healthy", ttl=ttl), ttl)

    def test_concurrent_consumption_exactly_one_wins(self):
        sup, _, _ = attested_supervisor()
        permit = issue(sup)
        results = []
        threads = [threading.Thread(target=lambda: results.append(
            sup.consume_permit(permit, HEAD, SCOPE, "healthy")))
            for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count(True), 1)

    def test_verifier_mutating_claim_cannot_change_scope(self):
        clock = Clock()

        def evil_verifier(claim):
            if isinstance(claim.get("scope"), dict):
                claim["scope"]["path"] = "pilot/ai-sync-004/evil.py"
            return True

        sup, _, _ = make_supervisor(clock=clock, verifier=evil_verifier)
        self.assertTrue(sup.attest(attest_claim(sup, clock)))
        permit = issue(sup)  # original attested scope, not the mutated one
        self.assertIsNotNone(permit)
        self.assertEqual(permit.scope, SCOPE)

    def test_wildcard_and_malformed_scope_rejected(self):
        sup, clock, _ = make_supervisor()
        for scope in (replace(SCOPE, path="pilot/*"),
                      replace(SCOPE, ref="refs/heads/*"),
                      replace(SCOPE, repository="*/ai-collaboration-hub"),
                      replace(SCOPE, path="../evil.py"),
                      replace(SCOPE, operation="delete_file")):
            claim = attest_claim(sup, clock, scope=scope.as_dict())
            self.assertFalse(sup.attest(claim), scope)


# ---- validator -----------------------------------------------------------

NOW = datetime(2026, 12, 30, 10, 30, tzinfo=timezone.utc)
FILES = {"pilot/ai-sync-004/a.py": b"abc", "pilot/ai-sync-004/b.md": b""}
MANIFEST = [{"path": p, "length": len(FILES[p]),
             "sha256": hashlib.sha256(FILES[p]).hexdigest()}
            for p in sorted(FILES)]


def ctx(actor, parent=None, submitted_by=None, files=None, permitted=None,
        seen_ids=(), seen_keys=(), now=NOW):
    return {"authenticated_actor": actor, "parent": parent, "now": now,
            "seen_event_ids": set(seen_ids),
            "seen_idempotency_keys": set(seen_keys),
            "submitted_by": submitted_by, "artifact_files": files,
            "permitted_paths": permitted}


def root_event(**over):
    e = {"event_id": "ev-1", "parent_event_id": None,
         "parent_fingerprint": None, "task_id": "task-1",
         "actor": "chatgpt", "recipient": "muse", "owner": "muse",
         "reviewer": None, "artifact_sha256": "b" * 64,
         "base_commit": HEAD, "timestamp": "2026-12-30T10:00:00+00:00",
         "schema_version": 5, "idempotency_key": "k-1",
         "state": "requested", "repair_round": 0, "manifest": None,
         "expires_at": None}
    e.update(over)
    return e


def child(parent, **over):
    e = root_event(event_id="ev-2", parent_event_id=parent["event_id"],
                   parent_fingerprint=fingerprint(parent),
                   timestamp="2026-12-30T10:05:00+00:00",
                   idempotency_key="k-2")
    e.update(over)
    return e


def claimed_event(root=None):
    root = root or root_event()
    return child(root, actor="muse", recipient="chatgpt", state="claimed",
                 expires_at="2026-12-30T11:00:00+00:00")


def submitted_event(claimed=None, **over):
    claimed = claimed or claimed_event()
    e = child(claimed, event_id="ev-3", actor="muse", recipient="chatgpt",
              state="submitted", idempotency_key="k-3", manifest=MANIFEST,
              artifact_sha256=fingerprint(MANIFEST),
              timestamp="2026-12-30T10:10:00+00:00")
    e.update(over)
    return e


def submit_ctx(claimed, actor="muse", files=None, permitted=None):
    return ctx(actor, parent=claimed,
               files=FILES if files is None else files,
               permitted=set(FILES) if permitted is None else permitted)


class ValidatorRev2Tests(unittest.TestCase):
    def test_happy_chain_no_alternation_owner_submits(self):
        root = root_event()
        self.assertEqual(validate_event(root, ctx("chatgpt")), [])
        claimed = claimed_event(root)
        self.assertEqual(validate_event(claimed, ctx("muse", root)), [])
        submitted = submitted_event(claimed)
        self.assertEqual(
            validate_event(submitted, submit_ctx(claimed)), [])
        reviewing = child(submitted, event_id="ev-4", actor="chatgpt",
                          recipient="muse", reviewer="chatgpt",
                          state="reviewing", idempotency_key="k-4",
                          artifact_sha256=fingerprint(MANIFEST),
                          timestamp="2026-12-30T10:15:00+00:00")
        self.assertEqual(validate_event(
            reviewing, ctx("chatgpt", submitted, submitted_by="muse")), [])
        pending = child(reviewing, event_id="ev-5", actor="chatgpt",
                        recipient="muse", reviewer="chatgpt",
                        state="human_approval_pending", idempotency_key="k-5",
                        artifact_sha256=fingerprint(MANIFEST),
                        timestamp="2026-12-30T10:20:00+00:00")
        self.assertEqual(validate_event(
            pending, ctx("chatgpt", reviewing, submitted_by="muse")), [])

    def test_missing_context_fails_closed(self):
        root = root_event()
        self.assertIn("trusted_context_required", validate_event(root))
        self.assertIn("trusted_context_required",
                      validate_event(root, {"authenticated_actor": "chatgpt"}))
        bad = ctx("chatgpt")
        bad["now"] = None
        self.assertIn("trusted_clock_context_required",
                      validate_event(root, bad))
        bad = ctx("chatgpt")
        bad["seen_event_ids"] = ["ev-9"]  # list, not a trusted set
        self.assertIn("trusted_seen_event_ids_context_required",
                      validate_event(root, bad))
        claimed = claimed_event(root)
        self.assertIn("trusted_parent_record_required",
                      validate_event(claimed, ctx("muse", parent=None)))
        submitted = submitted_event(claimed)
        no_bytes = ctx("muse", claimed, files=None, permitted=set(FILES))
        self.assertIn("artifact_bytes_context_required",
                      validate_event(submitted, no_bytes))

    def test_wrong_submitter_and_impersonation(self):
        claimed = claimed_event()
        wrong = submitted_event(claimed, actor="chatgpt")
        errs = validate_event(wrong, submit_ctx(claimed, actor="chatgpt"))
        self.assertIn("wrong_submitter_must_be_claim_owner", errs)
        # Actor label matches owner but authenticated actor differs.
        submitted = submitted_event(claimed)
        errs = validate_event(submitted, submit_ctx(claimed, actor="chatgpt"))
        self.assertIn("actor_not_authenticated_actor", errs)
        # Claim by non-owner.
        root = root_event()
        bad_claim = child(root, actor="chatgpt", recipient="chatgpt",
                          state="claimed",
                          expires_at="2026-12-30T11:00:00+00:00")
        self.assertIn("claim_actor_must_be_assigned_owner",
                      validate_event(bad_claim, ctx("chatgpt", root)))

    def test_self_review_rejected(self):
        claimed = claimed_event()
        submitted = submitted_event(claimed)
        reviewing = child(submitted, event_id="ev-4", actor="muse",
                          recipient="muse", reviewer="muse",
                          state="reviewing", idempotency_key="k-4",
                          artifact_sha256=fingerprint(MANIFEST),
                          timestamp="2026-12-30T10:15:00+00:00")
        errs = validate_event(
            reviewing, ctx("muse", submitted, submitted_by="muse"))
        self.assertIn("self_review_forbidden", errs)

    def test_expired_claim_at_submission(self):
        claimed = claimed_event()
        late = submitted_event(claimed,
                               timestamp="2026-12-30T11:00:00+00:00")
        late_ctx = submit_ctx(claimed)
        late_ctx["now"] = datetime(2026, 12, 30, 11, 0,
                                   tzinfo=timezone.utc)
        self.assertIn("submission_after_claim_expiry",
                      validate_event(late, late_ctx))
        # Timestamp before expiry but received after: also rejected.
        on_time = submitted_event(claimed)
        self.assertIn("submission_received_after_claim_expiry",
                      validate_event(on_time, late_ctx))

    def test_duplicate_ids_and_keys(self):
        root = root_event()
        self.assertIn("duplicate_event_id", validate_event(
            root, ctx("chatgpt", seen_ids={"ev-1"})))
        self.assertIn("duplicate_idempotency_key", validate_event(
            root, ctx("chatgpt", seen_keys={"k-1"})))
        claimed = claimed_event(root)
        dup = dict(claimed, idempotency_key="k-1")
        self.assertIn("duplicate_idempotency_key",
                      validate_event(dup, ctx("muse", root)))

    def test_mismatched_bytes_and_path_scope(self):
        claimed = claimed_event()
        submitted = submitted_event(claimed)
        tampered = dict(FILES, **{"pilot/ai-sync-004/a.py": b"xyz"})
        self.assertIn("manifest_bytes_mismatch", validate_event(
            submitted, submit_ctx(claimed, files=tampered)))
        extra = dict(FILES, **{"pilot/ai-sync-004/c.py": b"!"})
        self.assertIn("manifest_bytes_file_set_mismatch", validate_event(
            submitted, submit_ctx(claimed, files=extra)))
        self.assertIn("manifest_path_not_permitted", validate_event(
            submitted, submit_ctx(claimed,
                                  permitted={"pilot/ai-sync-004/a.py"})))
        evil = [dict(MANIFEST[0], path="../evil.py")]
        e = submitted_event(claimed, manifest=evil,
                            artifact_sha256=fingerprint(evil))
        self.assertIn("bad_manifest_path",
                      validate_event(e, submit_ctx(claimed)))

    def test_root_round_zero_and_state_specific_fields(self):
        self.assertIn("root_repair_round_must_be_zero", validate_event(
            root_event(repair_round=1), ctx("chatgpt")))
        self.assertIn("expires_at_only_on_claim", validate_event(
            root_event(expires_at="2026-12-30T11:00:00+00:00"),
            ctx("chatgpt")))
        self.assertIn("reviewer_only_from_reviewing", validate_event(
            root_event(reviewer="chatgpt"), ctx("chatgpt")))
        self.assertIn("requester_must_not_assign_self_as_owner",
                      validate_event(root_event(recipient="chatgpt",
                                                owner="chatgpt"),
                                     ctx("chatgpt")))

    def test_no_downgrade_and_same_task_base(self):
        self.assertIn("bad_schema_version_no_downgrade", validate_event(
            root_event(schema_version=1), ctx("chatgpt")))
        root = root_event()
        rev1_parent = {k: v for k, v in root.items()
                       if k not in ("owner", "reviewer")}
        claimed = child(rev1_parent, actor="muse", recipient="chatgpt",
                        state="claimed",
                        expires_at="2026-12-30T11:00:00+00:00")
        self.assertIn("parent_not_v5_rev2_no_downgrade",
                      validate_event(claimed, ctx("muse", rev1_parent)))
        claimed = claimed_event(root)
        self.assertIn("task_mismatch", validate_event(
            dict(claimed, task_id="task-2"), ctx("muse", root)))
        self.assertIn("base_commit_changed", validate_event(
            dict(claimed, base_commit="e" * 40), ctx("muse", root)))

    def test_changes_requested_round_trip_and_terminal_pending(self):
        claimed = claimed_event()
        submitted = submitted_event(claimed)
        reviewing = child(submitted, event_id="ev-4", actor="chatgpt",
                          recipient="muse", reviewer="chatgpt",
                          state="reviewing", idempotency_key="k-4",
                          artifact_sha256=fingerprint(MANIFEST),
                          timestamp="2026-12-30T10:15:00+00:00")
        changes = child(reviewing, event_id="ev-5", actor="chatgpt",
                        recipient="muse", reviewer="chatgpt",
                        state="changes_requested", idempotency_key="k-5",
                        repair_round=1,
                        artifact_sha256=fingerprint(MANIFEST),
                        timestamp="2026-12-30T10:20:00+00:00")
        self.assertEqual(validate_event(
            changes, ctx("chatgpt", reviewing, submitted_by="muse")), [])
        reclaim = child(changes, event_id="ev-6", actor="muse",
                        recipient="chatgpt", state="claimed",
                        idempotency_key="k-6", repair_round=1,
                        artifact_sha256=fingerprint(MANIFEST),
                        expires_at="2026-12-30T12:00:00+00:00",
                        timestamp="2026-12-30T10:25:00+00:00")
        self.assertEqual(validate_event(reclaim, ctx("muse", changes)), [])
        pending = child(reviewing, event_id="ev-7", actor="chatgpt",
                        recipient="muse", reviewer="chatgpt",
                        state="human_approval_pending", idempotency_key="k-7",
                        artifact_sha256=fingerprint(MANIFEST),
                        timestamp="2026-12-30T10:20:00+00:00")
        after = child(pending, event_id="ev-8", actor="muse",
                      recipient="chatgpt", state="claimed",
                      idempotency_key="k-8",
                      artifact_sha256=fingerprint(MANIFEST),
                      expires_at="2026-12-30T12:00:00+00:00",
                      timestamp="2026-12-30T10:25:00+00:00")
        self.assertIn("invalid_transition",
                      validate_event(after, ctx("muse", pending)))

    def test_never_raises_and_parse_guards(self):
        for bad in (None, [], "x", 5, {"state": ["claimed"]},
                    root_event(schema_version=True)):
            self.assertIsInstance(validate_event(bad, ctx("chatgpt")), list)
            self.assertIsInstance(validate_event(bad, None), list)
        self.assertIsNone(parse_event_json('{"a": 1, "a": 2}'))
        self.assertIsNone(parse_event_json('{"a": 1e999}'))
        self.assertEqual(parse_event_json('{"a": 1}'), {"a": 1})


if __name__ == "__main__":
    unittest.main()
