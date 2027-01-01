"""ai-sync-004 integration prototype v1 (local, synthetic, stdlib only).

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

Binding choices (fail-closed, v1 scope):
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

from monitor_reliability_rev4 import ConcurrentUpdate, PersistenceFailure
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


@dataclass
class IntegrationPipeline:
    monitor: object
    supervisor: object
    scope: object          # supervisor_p1_rev2.Scope (trusted config)
    head: str              # pinned head commit (40 hex)
    incident_fingerprint: str
    record_sink: object = None   # callable(record) or None = in-memory
    records: list = field(default_factory=list)
    _seen_ids: set = field(default_factory=set)
    _seen_keys: set = field(default_factory=set)
    _processed: set = field(default_factory=set)  # (event_id, key) spent/done
    _lock: object = field(default_factory=threading.Lock)

    def __post_init__(self):
        if not (isinstance(self.head, str) and HEAD_RE.fullmatch(self.head)):
            raise ValueError("head must be 40 lowercase hex")
        if not (isinstance(self.incident_fingerprint, str)
                and FP_RE.fullmatch(self.incident_fingerprint)):
            raise ValueError("incident_fingerprint must be 64 lowercase hex")
        if getattr(self.scope, "operation", None) != "create_new_file":
            raise ValueError("v1 scope operation must be create_new_file")

    def attest(self, claim):
        """Delegate fresh attestation/reconciliation to the supervisor."""
        return self.supervisor.attest(copy.deepcopy(claim))

    def _deny(self, stage, reason, permit_spent=False):
        return Result("denied", stage, str(reason),
                      permit_spent=permit_spent)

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
        # -- duplicate gate (before detection/permit) -------------------
        if isinstance(submitted, dict) and isinstance(
                submitted.get("event_id"), str) and isinstance(
                submitted.get("idempotency_key"), str):
            marker = (submitted["event_id"], submitted["idempotency_key"])
            if marker in self._processed:
                return Result("duplicate", "duplicate",
                              "submission already processed")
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
        if status == "unchanged":
            return Result("no_work", "detect", "snapshot unchanged")
        if status not in ("baseline_initialized", "changed"):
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
                return self._deny("validate", ",".join(errors))
            seen_ids.add(event["event_id"])
            seen_keys.add(event["idempotency_key"])
        if submitted.get("base_commit") != self.head:
            return self._deny("validate", "base_commit != pinned head")
        manifest_paths = [m.get("path") for m in submitted.get("manifest")
                          or [] if isinstance(m, dict)]
        if manifest_paths != [self.scope.path]:
            return self._deny("validate", "manifest != [scope.path]")

        # -- 3. supervisor permit -----------------------------------------
        permit = self.supervisor.issue_permit(
            self.head, self.scope, self.incident_fingerprint, "healthy")
        if permit is None:
            return self._deny("permit", "permit issue denied "
                              "(attestation required or tuple mismatch)")
        if not self.supervisor.consume_permit(
                permit, self.head, self.scope, "healthy"):
            return self._deny("permit", "permit consumption denied")

        # Permit is spent from here: mark processed BEFORE recording so a
        # sink failure can never be retried into a second permit/record.
        self._processed.add(marker)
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
        return Result("recorded", "record", "", record=record,
                      permit_spent=True)
