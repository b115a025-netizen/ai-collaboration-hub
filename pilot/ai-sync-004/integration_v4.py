"""ai-sync-004 integration prototype v4 (local, synthetic, stdlib only).

Thin layer over unmodified components:
  monitor_reliability_rev4.Monitor       (detection)
  validator_v5_rev2.validate_event       (event-chain validation)
  supervisor_p1_rev2.Supervisor          (permit gate)

Pipeline: detect -> validate chain -> issue+consume permit -> record.
Any abnormal stage denies and stops; no record is created and, except
for a record-sink failure after consumption (permit spent, by design),
no permit is consumed on a denied run. This module performs NO real
GitHub write: the "submission record" is a ledger record (caller sink is
only notified afterwards) stating the submission awaits independent review and, after
that, human final approval. It never fabricates a review or approval.

v3/v4: pending retry, attempt counts (absolute cap), processed set,
seen ids/keys, and records are persisted in an append-only
hash-chained ledger (ledger_v4.Ledger, atomic temp+rename writes,
flock-serialized transactions, reload under lock). A restart (new
pipeline instance, same ledger path) therefore cannot duplicate a
record or reset the attempt cap. Ledger corruption or write failure
denies fail-closed and never claims a record was made. See
ledger_v4.py / anchor_v4.py for the residual limits (anchor must be
stored where the ledger's attacker/accident cannot also rewrite it;
rolling back or deleting ledger AND anchor together is undetectable;
advisory local flock; hash chain / anchor checksum without a key is
not attacker-proof).
v4: anchor_path is REQUIRED. Every ledger append atomically updates
the external anchor (seq, head); every load requires exact equality,
so ledger deletion, prefix rollback, anchor deletion/tampering, and
ledger-ahead-of-anchor all deny fail-closed until human reconciliation.

v2 fixes retained (from v1 self-attack limits):
- A changed snapshot denied at validate/permit stage is remembered as a
  bounded pending retry (same marker + snapshot fingerprint), so after
  re-attestation the SAME head can be reprocessed even though the
  monitor now reports "unchanged". Attempts are cumulative per marker
  across snapshot changes and capped (max_retry_attempts); success,
  duplicate/processed, exhaustion, or a snapshot mismatch clears it.
  Every retry re-runs binding, validation, and a fresh permit.
- Detection errors are peeked (without consuming the snapshot) before
  the duplicate gate, so a fetch/parse/integrity failure surfaces as
  denied(detect) even for an already-processed submission, while a
  valid duplicate returns "duplicate" without consuming the snapshot.
- status() and every Result expose supervisor/monitor latch state, so
  an "unchanged" no_work tick no longer hides a latch.

Binding choices (fail-closed, v4 scope):
- Exactly one artifact file, and its path must equal the supervisor
  scope path; permitted_paths must be exactly {scope.path}.
- observation expected_commit == pipeline head == submitted.base_commit.
- Only monitor statuses "baseline_initialized"/"changed" proceed;
  "unchanged" is no-work, errors latch the supervisor and deny.
- Authenticated actors are trusted caller context, never derived from
  the event's own actor label.
- Whole run is serialized by a lock; a successfully recorded (or
  permit-spent) submission id/idempotency key can never run again.
"""
import copy
import re
import threading
from dataclasses import dataclass, field

from monitor_reliability_rev4 import (ConcurrentUpdate, PersistenceFailure,
                                      canonical_snapshot, fingerprint,
                                      strict_json_loads, validate_snapshot)
from ledger_v4 import Ledger, LedgerCorrupt, LedgerWriteFailure
from validator_v5_rev2 import validate_event

HEAD_RE = re.compile(r"[0-9a-f]{40}")
FP_RE = re.compile(r"[0-9a-f]{64}")


@dataclass
class Result:
    status: str            # "recorded" | "denied" | "duplicate" | "no_work"
    stage: str             # stage that decided the outcome
    reason: str = ""
    record: dict = None
    permit_spent: bool = False
    human_interventions_during_run: int = 0
    supervisor_latched: object = None   # bool, or None if not observable
    pending_retry: bool = False
    retry_attempts: int = 0
    ledger_ok: bool = True
    ledger_entries: int = 0


@dataclass
class IntegrationPipeline:
    monitor: object
    supervisor: object
    scope: object          # supervisor_p1_rev2.Scope (trusted config)
    head: str              # pinned head commit (40 hex)
    incident_fingerprint: str
    ledger_path: str = None      # required: persistent ledger file
    ledger_key: object = None    # bytes -> HMAC chain; None -> SHA-256
    ledger_expected_head: object = None   # legacy pinning (optional)
    ledger_expected_min_seq: int = 0      # legacy pinning (optional)
    anchor_path: str = None      # required in v4: external anchor file,
    # stored separately from the ledger (see anchor_v4 trust premise)
    anchor_key: object = None    # bytes -> HMAC anchor; None -> checksum
    record_sink: object = None   # callable(record) notified AFTER the
    # record is durably in the ledger; the ledger is the record of truth
    max_retry_attempts: int = 3  # total validate/permit-denied attempts
    records: list = field(default_factory=list)  # mirror of ledger
    _seen_ids: set = field(default_factory=set)
    _seen_keys: set = field(default_factory=set)
    _processed: set = field(default_factory=set)  # (event_id, key) spent/done
    _pending: dict = field(default_factory=dict)  # marker -> retry state
    _attempt_counts: dict = field(default_factory=dict)  # never reset,
    # persisted in the ledger; cap is absolute per marker
    _lock: object = field(default_factory=threading.Lock)
    _ledger: object = None
    _ledger_broken: bool = False  # instance latch after write failure
    _permit_spent_this_run: bool = False

    def __post_init__(self):
        if not (isinstance(self.head, str) and HEAD_RE.fullmatch(self.head)):
            raise ValueError("head must be 40 lowercase hex")
        if not (isinstance(self.incident_fingerprint, str)
                and FP_RE.fullmatch(self.incident_fingerprint)):
            raise ValueError("incident_fingerprint must be 64 lowercase hex")
        if getattr(self.scope, "operation", None) != "create_new_file":
            raise ValueError("v4 scope operation must be create_new_file")
        if isinstance(self.max_retry_attempts, bool) or not isinstance(
                self.max_retry_attempts, int) \
                or not 1 <= self.max_retry_attempts <= 10:
            raise ValueError("max_retry_attempts must be int in 1..10")
        if not isinstance(self.ledger_path, str) or not self.ledger_path:
            raise ValueError("ledger_path is required in v4")
        if not isinstance(self.anchor_path, str) or not self.anchor_path:
            raise ValueError("anchor_path is required in v4")
        self._ledger = Ledger(self.ledger_path, key=self.ledger_key,
                              expected_head=self.ledger_expected_head,
                              expected_min_seq=self.ledger_expected_min_seq,
                              anchor_path=self.anchor_path,
                              anchor_key=self.anchor_key)
        try:
            self._apply_entries(self._ledger.verify_only())
        except LedgerCorrupt:
            self._ledger_broken = True  # deny every run; never repair

    def attest(self, claim):
        """Delegate fresh attestation/reconciliation to the supervisor."""
        return self.supervisor.attest(copy.deepcopy(claim))

    # -- ledger state ---------------------------------------------------
    @staticmethod
    def _marker_of(data):
        m = data.get("marker")
        if not (isinstance(m, list) and len(m) == 2
                and all(isinstance(x, str) for x in m)):
            raise LedgerCorrupt("ledger entry marker malformed")
        return (m[0], m[1])

    def _apply_entries(self, entries):
        """Derive all pipeline state by replaying verified entries.
        Semantically malformed entries are corruption: deny."""
        processed, pending, attempts = set(), {}, {}
        seen_ids, seen_keys, records = set(), set(), []
        for e in entries:
            d = e["data"]
            marker = self._marker_of(d)
            if e["type"] == "pending_registered":
                att = d.get("attempts")
                if isinstance(att, bool) or not isinstance(att, int) \
                        or att < 1 or not isinstance(d.get("pending"), bool) \
                        or not (isinstance(d.get("snapshot_fp"), str)
                                and FP_RE.fullmatch(d["snapshot_fp"])) \
                        or d.get("stage") not in ("validate", "permit"):
                    raise LedgerCorrupt("pending_registered malformed")
                if att < attempts.get(marker, 0):
                    raise LedgerCorrupt("attempt count went backwards")
                attempts[marker] = att
                if d["pending"]:
                    pending[marker] = {"snapshot_fp": d["snapshot_fp"],
                                       "attempts": att,
                                       "stage": d["stage"]}
                else:
                    pending.pop(marker, None)
            elif e["type"] == "pending_cleared":
                pending.pop(marker, None)
            elif e["type"] == "processed":
                if marker in processed:
                    raise LedgerCorrupt("duplicate processed entry")
                rec = d.get("record")
                if not isinstance(rec, dict) \
                        or rec.get("event_id") != marker[0] \
                        or rec.get("idempotency_key") != marker[1]:
                    raise LedgerCorrupt("processed record malformed")
                for key, acc in (("seen_ids", seen_ids),
                                 ("seen_keys", seen_keys)):
                    v = d.get(key)
                    if not (isinstance(v, list)
                            and all(isinstance(x, str) for x in v)):
                        raise LedgerCorrupt("processed seen set malformed")
                    acc.update(v)
                processed.add(marker)
                pending.pop(marker, None)
                records.append(copy.deepcopy(rec))
        self._processed, self._pending = processed, pending
        self._attempt_counts = attempts
        self._seen_ids, self._seen_keys = seen_ids, seen_keys
        self.records = records
        self._ledger_entry_count = len(entries)

    def _clear_pending(self, marker, reason):
        if marker is not None and marker in self._pending:
            self._ledger.append("pending_cleared",
                                {"marker": list(marker), "reason": reason})
            self._ledger_entry_count += 1
            self._pending.pop(marker, None)

    def _supervisor_latched(self):
        v = getattr(self.supervisor, "_latched", None)
        return v if isinstance(v, bool) else None

    def _result(self, status, stage, reason="", **kw):
        kw.setdefault("supervisor_latched", self._supervisor_latched())
        return Result(status, stage, str(reason), **kw)

    def _deny(self, stage, reason, permit_spent=False, **kw):
        return self._result("denied", stage, reason,
                            permit_spent=permit_spent, **kw)

    def status(self):
        """Observable latch/pending/ledger state; never clears anything.
        Reloads and verifies the ledger; corruption is reported, and
        the ledger is never repaired or overwritten here."""
        with self._lock:
            ledger_ok = not self._ledger_broken
            ledger_head = None
            if ledger_ok:
                try:
                    entries = self._ledger.verify_only()
                    self._apply_entries(entries)
                    ledger_head = self._ledger.head()
                except LedgerCorrupt:
                    ledger_ok = False
            return self._status_locked(ledger_ok, ledger_head)

    def _status_locked(self, ledger_ok, ledger_head):
        rs = {}
        state = getattr(self.monitor, "state", None)
        if isinstance(state, dict):
            rs = (state.get("refs") or {}).get(self.scope.ref) or {}
        try:
            write_ok = self.monitor.write_permitted(self.scope.ref)
        except Exception:
            write_ok = False
        return {
            "supervisor_latched": self._supervisor_latched(),
            "supervisor_available": getattr(
                self.supervisor, "_available", None),
            "supervisor_attested": getattr(
                self.supervisor, "_attested", None) is not None,
            "incident_unknown": getattr(
                self.supervisor, "_incident_unknown", None),
            "latched_incident_count": len(getattr(
                self.supervisor, "_latched_incidents", ()) or ()),
            "monitor_latched": bool(rs.get("latched")) if rs else None,
            "monitor_write_permitted": write_ok,
            "monitor_last_good_present": bool(
                rs.get("last_good")) if rs else None,
            "monitor_last_failure_present": bool(
                rs.get("last_failure")) if rs else None,
            "ledger_ok": ledger_ok,
            "ledger_entries": getattr(self, "_ledger_entry_count", 0),
            "ledger_head": ledger_head,
            "anchor_state": (list(self._ledger.anchor_state())
                             if self._ledger.anchor_state() else None),
            "pending_retries": [
                {"event_id": m[0], "idempotency_key": m[1],
                 "attempts": v["attempts"], "stage": v["stage"],
                 "snapshot_fingerprint": v["snapshot_fp"]}
                for m, v in sorted(self._pending.items())],
            "records": len(self.records),
            "processed": len(self._processed),
        }

    def _peek_detection(self, observation):
        """Classify observation WITHOUT consuming the snapshot.

        Returns (is_error, snapshot_fingerprint_or_None). Mirrors
        Monitor.process error branches using the component's own
        parsers/validators; process() remains the authority and is
        still called on the error path and the normal path.
        """
        monitor = self.monitor
        if getattr(monitor, "_durable_missing", False):
            return True, None
        store = getattr(monitor, "store", None)
        if store is not None:
            try:
                if store.disk_version() != store.version:
                    return True, None
            except Exception:
                return True, None
        state = getattr(monitor, "state", None)
        if isinstance(state, dict):
            rs = (state.get("refs") or {}).get(observation.get("ref"))
            if isinstance(rs, dict) and rs.get("latched"):
                return True, None
        code = observation.get("status_code")
        if code is None or isinstance(code, bool) \
                or not isinstance(code, int) or code != 200:
            return True, None
        body = observation.get("body")
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8", "strict")
            except Exception:
                return True, None
        if not isinstance(body, str) or body.lstrip().startswith("#"):
            return True, None
        try:
            parsed = strict_json_loads(body)
        except Exception:
            return True, None
        if validate_snapshot(parsed, observation.get("expected_commit"),
                             observation.get("expected_tree")):
            return True, None
        return False, fingerprint(canonical_snapshot(parsed))

    def _register_pending(self, marker, snapshot_fp, stage):
        """Bounded retry registration, persisted BEFORE it counts.
        Returns (pending, attempts). LedgerWriteFailure propagates:
        the run denies and this instance latches broken, so a failed
        write cannot be used to reset the attempt cap in-process."""
        if marker is None or snapshot_fp is None:
            return False, 0
        attempts = self._attempt_counts.get(marker, 0) + 1
        pending = attempts < self.max_retry_attempts
        self._ledger.append("pending_registered", {
            "marker": list(marker), "snapshot_fp": snapshot_fp,
            "stage": stage, "attempts": attempts, "pending": pending})
        self._attempt_counts[marker] = attempts
        self._ledger_entry_count += 1
        if pending:
            self._pending[marker] = {"snapshot_fp": snapshot_fp,
                                     "attempts": attempts, "stage": stage}
        else:
            self._pending.pop(marker, None)
        return pending, attempts

    def run(self, *, observation, root, claimed, submitted,
            artifact_files, permitted_paths, authenticated_actors, now):
        with self._lock:
            if self._ledger_broken:
                return self._deny(
                    "ledger", "ledger broken/corrupt in this instance; "
                    "deny until externally reconciled", ledger_ok=False)
            self._permit_spent_this_run = False
            try:
                with self._ledger.transaction():
                    # Reload authoritative state under the file lock:
                    # another process/instance may have committed.
                    self._apply_entries(self._ledger.entries())
                    result = self._run_locked(
                        copy.deepcopy(observation), copy.deepcopy(root),
                        copy.deepcopy(claimed), copy.deepcopy(submitted),
                        copy.deepcopy(artifact_files),
                        copy.deepcopy(permitted_paths),
                        copy.deepcopy(authenticated_actors), now)
                    result.ledger_entries = self._ledger_entry_count
                    return result
            except LedgerCorrupt as exc:
                self._ledger_broken = True
                self.supervisor.report_failure(
                    "persistence_failure", self.incident_fingerprint)
                return self._deny("ledger", f"ledger corrupt: {exc}",
                                  ledger_ok=False)
            except LedgerWriteFailure as exc:
                self._ledger_broken = True
                self.supervisor.report_failure(
                    "persistence_failure", self.incident_fingerprint)
                return self._deny(
                    "ledger", f"ledger write failed, nothing recorded: "
                    f"{exc}", permit_spent=self._permit_spent_this_run,
                    ledger_ok=False)

    def _run_locked(self, observation, root, claimed, submitted,
                    artifact_files, permitted_paths, authenticated, now):
        if isinstance(submitted, dict) and isinstance(
                submitted.get("event_id"), str) and isinstance(
                submitted.get("idempotency_key"), str):
            marker = (submitted["event_id"], submitted["idempotency_key"])
        else:
            marker = None

        # -- static binding checks (before any permit) ------------------
        if not isinstance(observation, dict) \
                or observation.get("expected_commit") != self.head \
                or observation.get("ref") != self.scope.ref:
            return self._deny("binding", "expected_commit != pinned head")
        if not isinstance(artifact_files, dict) \
                or set(artifact_files) != {self.scope.path} \
                or not isinstance(artifact_files.get(self.scope.path),
                                  (bytes, bytearray)):
            return self._deny("binding",
                              "exactly one artifact file == scope.path")
        artifact_files = {self.scope.path:
                          bytes(artifact_files[self.scope.path])}
        if permitted_paths != {self.scope.path}:
            return self._deny("binding",
                              "permitted_paths must be exactly {scope.path}")
        if not isinstance(authenticated, dict) or set(authenticated) != {
                "requested", "claimed", "submitted"}:
            return self._deny("binding", "authenticated_actors required")

        # -- detection-error peek before duplicate gate ------------------
        # A fetch/parse/integrity failure must surface even for an
        # already-processed submission; a valid duplicate must not
        # consume the snapshot.
        peek_error, peek_fp = self._peek_detection(observation)
        if not peek_error and marker is not None \
                and marker in self._processed:
            return self._result("duplicate", "duplicate",
                                "submission already processed")

        # -- 1. detection ------------------------------------------------
        try:
            obs = self.monitor.process(
                observation.get("status_code"), observation.get("body"),
                observation.get("timestamp"), observation.get("ref"),
                observation.get("expected_commit"),
                observation.get("expected_tree"))
        except (PersistenceFailure, ConcurrentUpdate) as exc:
            self.supervisor.report_failure(
                "persistence_failure", self.incident_fingerprint)
            return self._deny("detect", f"monitor exception: {exc}")
        except Exception as exc:  # never let detection crash into a write
            self.supervisor.report_failure(
                "unknown_state", self.incident_fingerprint)
            return self._deny("detect", f"monitor exception: {exc!r}")
        status = obs.get("status") if isinstance(obs, dict) else None
        snapshot_fp = peek_fp
        if status == "unchanged":
            pending = self._pending.get(marker) if marker else None
            if pending is not None and pending["snapshot_fp"] == peek_fp:
                status = "unchanged_retry"  # reprocess same head
            else:
                if pending is not None:
                    # Snapshot moved on; stale pending must not
                    # resurrect if the snapshot later reverts.
                    self._clear_pending(marker, "snapshot_mismatch")
                return self._result(
                    "no_work", "detect", "snapshot unchanged")
        if status not in ("baseline_initialized", "changed",
                          "unchanged_retry"):
            incident = obs.get("incident_fingerprint") \
                if isinstance(obs, dict) else None
            if not (isinstance(incident, str) and FP_RE.fullmatch(incident)):
                incident = self.incident_fingerprint
            self.supervisor.report_failure("unknown_state", incident)
            return self._deny("detect", f"monitor status {status!r} "
                              f"cause {obs.get('cause')!r}")
        if not self.monitor.write_permitted(observation.get("ref")):
            self.supervisor.report_failure(
                "unknown_state", self.incident_fingerprint)
            return self._deny("detect", "monitor write gate closed")
        snap = obs.get("snapshot") or {}
        entry_paths = [e.get("path") for e in snap.get("entries") or []
                       if isinstance(e, dict)]
        if self.scope.path in entry_paths:
            return self._deny("detect", "artifact path already exists "
                              "at pinned head (create_new_file)")
        if snap.get("commit") != self.head:
            self.supervisor.report_failure(
                "unknown_state", self.incident_fingerprint)
            return self._deny("detect", "snapshot commit != pinned head")

        # Retry cap is absolute per marker: snapshot movement after
        # exhaustion does not resurrect the submission. A genuinely
        # new attempt needs a new submission id/idempotency key.
        if marker is not None and self._attempt_counts.get(
                marker, 0) >= self.max_retry_attempts:
            return self._deny(
                "retry", "retry attempts exhausted for this submission",
                retry_attempts=self._attempt_counts[marker])

        # -- 2. event-chain validation -----------------------------------
        seen_ids, seen_keys = set(self._seen_ids), set(self._seen_keys)

        def ctx(actor_key, parent, **extra):
            c = {"authenticated_actor": authenticated[actor_key],
                 "parent": parent, "now": now,
                 "seen_event_ids": set(seen_ids),
                 "seen_idempotency_keys": set(seen_keys),
                 "submitted_by": None, "artifact_files": None,
                 "permitted_paths": None}
            c.update(extra)
            return c

        chain = [(root, ctx("requested", None)),
                 (claimed, ctx("claimed", root)),
                 (submitted, ctx("submitted", claimed,
                                 artifact_files=artifact_files,
                                 permitted_paths=set(permitted_paths)))]
        for event, context in chain:
            errors = validate_event(event, context)
            if errors:
                pend, att = self._register_pending(
                    marker, snapshot_fp, "validate")
                return self._deny("validate", ",".join(errors),
                                  pending_retry=pend, retry_attempts=att)
            seen_ids.add(event["event_id"])
            seen_keys.add(event["idempotency_key"])
        if submitted.get("base_commit") != self.head:
            pend, att = self._register_pending(marker, snapshot_fp,
                                               "validate")
            return self._deny("validate", "base_commit != pinned head",
                              pending_retry=pend, retry_attempts=att)
        manifest_paths = [m.get("path") for m in submitted.get("manifest")
                          or [] if isinstance(m, dict)]
        if manifest_paths != [self.scope.path]:
            pend, att = self._register_pending(marker, snapshot_fp,
                                               "validate")
            return self._deny("validate", "manifest != [scope.path]",
                              pending_retry=pend, retry_attempts=att)

        # -- 3. supervisor permit -----------------------------------------
        permit = self.supervisor.issue_permit(
            self.head, self.scope, self.incident_fingerprint, "healthy")
        if permit is None:
            pend, att = self._register_pending(marker, snapshot_fp,
                                               "permit")
            return self._deny("permit", "permit issue denied "
                              "(attestation required or tuple mismatch)",
                              pending_retry=pend, retry_attempts=att)
        if not self.supervisor.consume_permit(
                permit, self.head, self.scope, "healthy"):
            pend, att = self._register_pending(marker, snapshot_fp,
                                               "permit")
            return self._deny("permit", "permit consumption denied",
                              pending_retry=pend, retry_attempts=att)

        # Permit is spent from here.
        self._permit_spent_this_run = True
        record = {
            "status": "submitted_awaiting_review",
            "task_id": submitted["task_id"],
            "event_id": submitted["event_id"],
            "idempotency_key": submitted["idempotency_key"],
            "artifact_sha256": submitted["artifact_sha256"],
            "manifest": copy.deepcopy(submitted["manifest"]),
            "head": self.head,
            "scope": self.scope.as_dict(),
            "monitor_status": status,
            "human_final_approval": "pending_after_independent_review",
        }
        # Persist processed+record+seen BEFORE notifying the sink, so
        # a crash/restart after this point can never duplicate the
        # record. If this append fails, LedgerWriteFailure propagates
        # to run(): deny, no sink call, nothing claimed recorded.
        self._ledger.append("processed", {
            "marker": list(marker), "record": copy.deepcopy(record),
            "seen_ids": sorted(seen_ids), "seen_keys": sorted(seen_keys)})
        self._ledger_entry_count += 1
        self._processed.add(marker)
        self._pending.pop(marker, None)
        self._seen_ids, self._seen_keys = seen_ids, seen_keys
        self.records.append(copy.deepcopy(record))
        try:
            if self.record_sink is not None:
                self.record_sink(copy.deepcopy(record))
        except Exception as exc:
            # The record IS durable in the ledger; only the sink
            # notification failed. Deny (not "recorded") and latch the
            # supervisor, but a retry is a duplicate, never a 2nd record.
            self.supervisor.report_failure(
                "persistence_failure", self.incident_fingerprint)
            return self._deny("record", f"record durable in ledger but "
                              f"sink failed: {exc!r}", permit_spent=True)
        return self._result("recorded", "record", "", record=record,
                            permit_spent=True)
