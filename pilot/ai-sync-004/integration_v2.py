"""ai-sync-004 integration prototype v2 (local, synthetic, stdlib only).

Thin layer over unmodified components:
  monitor_reliability_rev4.Monitor       (detection)
  validator_v5_rev2.validate_event       (event-chain validation)
  supervisor_p1_rev2.Supervisor          (permit gate)

Pipeline: detect -> validate chain -> issue+consume permit -> record.
Any abnormal stage denies and stops; no record is created and, except
for a record-sink failure after consumption (permit spent, by design),
no permit is consumed on a denied run. This module performs NO real
GitHub write: the "submission record" is an in-memory / caller-sink
record stating the submission awaits independent review and, after
that, human final approval. It never fabricates a review or approval.

v2 fixes (from v1 self-attack limits):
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

Binding choices (fail-closed, v2 scope):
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


@dataclass
class IntegrationPipeline:
    monitor: object
    supervisor: object
    scope: object          # supervisor_p1_rev2.Scope (trusted config)
    head: str              # pinned head commit (40 hex)
    incident_fingerprint: str
    record_sink: object = None   # callable(record) or None = in-memory
    max_retry_attempts: int = 3  # total validate/permit-denied attempts
    records: list = field(default_factory=list)
    _seen_ids: set = field(default_factory=set)
    _seen_keys: set = field(default_factory=set)
    _processed: set = field(default_factory=set)  # (event_id, key) spent/done
    _pending: dict = field(default_factory=dict)  # marker -> retry state
    _attempt_counts: dict = field(default_factory=dict)  # never reset
    # by snapshot movement; cleared only when processed/recorded
    _lock: object = field(default_factory=threading.Lock)

    def __post_init__(self):
        if not (isinstance(self.head, str) and HEAD_RE.fullmatch(self.head)):
            raise ValueError("head must be 40 lowercase hex")
        if not (isinstance(self.incident_fingerprint, str)
                and FP_RE.fullmatch(self.incident_fingerprint)):
            raise ValueError("incident_fingerprint must be 64 lowercase hex")
        if getattr(self.scope, "operation", None) != "create_new_file":
            raise ValueError("v2 scope operation must be create_new_file")
        if isinstance(self.max_retry_attempts, bool) or not isinstance(
                self.max_retry_attempts, int) \
                or not 1 <= self.max_retry_attempts <= 10:
            raise ValueError("max_retry_attempts must be int in 1..10")

    def attest(self, claim):
        """Delegate fresh attestation/reconciliation to the supervisor."""
        return self.supervisor.attest(copy.deepcopy(claim))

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
        """Observable latch/pending state; never clears anything."""
        with self._lock:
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
        """Bounded retry registration. Returns (pending, attempts)."""
        if marker is None or snapshot_fp is None:
            return False, 0
        attempts = self._attempt_counts.get(marker, 0) + 1
        self._attempt_counts[marker] = attempts
        if attempts >= self.max_retry_attempts:
            self._pending.pop(marker, None)
            return False, attempts
        self._pending[marker] = {"snapshot_fp": snapshot_fp,
                                 "attempts": attempts, "stage": stage}
        return True, attempts

    def run(self, *, observation, root, claimed, submitted,
            artifact_files, permitted_paths, authenticated_actors, now):
        with self._lock:
            return self._run_locked(
                copy.deepcopy(observation), copy.deepcopy(root),
                copy.deepcopy(claimed), copy.deepcopy(submitted),
                copy.deepcopy(artifact_files), copy.deepcopy(permitted_paths),
                copy.deepcopy(authenticated_actors), now)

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
                    self._pending.pop(marker, None)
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

        # Permit is spent from here: mark processed BEFORE recording so a
        # sink failure can never be retried into a second permit/record.
        self._processed.add(marker)
        if marker is not None:
            self._pending.pop(marker, None)
            self._attempt_counts.pop(marker, None)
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
        try:
            if self.record_sink is not None:
                self.record_sink(copy.deepcopy(record))
            self.records.append(copy.deepcopy(record))
        except Exception as exc:
            self.supervisor.report_failure(
                "persistence_failure", self.incident_fingerprint)
            return self._deny("record", f"record sink failed: {exc!r}",
                              permit_spent=True)
        self._seen_ids, self._seen_keys = seen_ids, seen_keys
        return self._result("recorded", "record", "", record=record,
                            permit_spent=True)
