"""P1 Supervisor rev2 (repair round 1; pure, in-memory, stdlib only).

Changes from rev1, per request-supervisor-p1-p3-rev2.md:
- A fresh instance (every restart) starts latched: it issues NO permit
  until a trusted external fresh attestation succeeds. It never relies on
  a possibly-lost failure being reported again after restart.
- Attestation/reconciliation claims cover, and the injected verifier is
  bound to, ALL of: kind, session_id, pinned head, exact structured scope
  (repository, ref, path, operation), incident fingerprint, monitor
  health, nonce, expiry. Permits are then issued only for exactly that
  attested head/scope/incident tuple; anything else needs a new
  attestation. Permit issue claims likewise bind every permit field.
- ALL outstanding permits are invalidated on: unavailable supervisor,
  unhealthy/unknown monitor observation, any failure report INCLUDING a
  malformed one, and on recovery (attestation/reconciliation clears the
  latch but never resurrects a permit; recovery alone, e.g. availability
  returning or monitor reporting healthy, does not clear the latch).
- Non-finite expiry/ttl/clock values are rejected everywhere.
- Reconciliation/attestation nonces require EXTERNAL replay protection:
  an injected replay_store whose claim_nonce(nonce) atomically returns
  exactly True only the first time, durably across restarts. No store, a
  non-True return, or an exception denies and leaves the latch set. The
  in-memory nonce set is only a second layer.
- No credentials, no real writes. The verifier and replay store are
  trusted injected callables; a dict claim alone verifies nothing.

TOCTOU / conditional-write limitation (explicit): consume_permit() is a
point-in-time check. Between consumption and the caller's actual write the
pinned head could move or a new incident could occur. This prototype
cannot close that gap; a real deployment must re-check the head at write
time or use a conditional write (compare-and-swap on the head / create-
only semantics for a new path), and must treat a consumed-but-unwritten
permit as spent, never reusable. Likewise the external replay store must
itself be atomic and durable; if it is not, cross-restart replay
protection is only as strong as that store (its owner's responsibility,
not something this module can prove).
"""
import copy
import math
import re
import secrets
import threading
import time
from dataclasses import dataclass

HEAD_RE = re.compile(r"[0-9a-f]{40}")
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
REPO_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
FAILURE_KINDS = {"monitor_crash", "monitor_timeout", "persistence_failure",
                 "unknown_state", "supervisor_failure"}
OPERATIONS = {"create_new_file", "write_file"}
MAX_PERMIT_TTL = 300
MAX_ATTESTATION_TTL = 300


@dataclass(frozen=True)
class Scope:
    repository: str   # exact "owner/repo", no wildcards
    ref: str          # exact "refs/heads/<branch>", no wildcards
    path: str         # exact repository-relative path, no wildcards
    operation: str    # one of OPERATIONS

    def as_dict(self):
        return {"repository": self.repository, "ref": self.ref,
                "path": self.path, "operation": self.operation}


@dataclass(frozen=True)
class Permit:
    permit_id: str
    session_id: str
    head: str
    scope: Scope
    incident_fingerprint: str
    issued_at: float
    expires_at: float


def _finite_number(v):
    return type(v) in (int, float) and math.isfinite(v)


def _valid_scope(scope):
    if not isinstance(scope, Scope):
        return False
    if not (isinstance(scope.repository, str)
            and REPO_RE.fullmatch(scope.repository)
            and all(seg not in (".", "..")
                    for seg in scope.repository.split("/"))):
        return False
    if not (isinstance(scope.ref, str)
            and scope.ref.startswith("refs/heads/")
            and len(scope.ref) > len("refs/heads/")
            and "*" not in scope.ref and ".." not in scope.ref
            and not scope.ref.endswith("/") and "//" not in scope.ref
            and all(32 < ord(c) < 127 for c in scope.ref)):
        return False
    p = scope.path
    if not (isinstance(p, str) and 0 < len(p) <= 512
            and not p.startswith("/") and not p.endswith("/")
            and "\\" not in p and "\x00" not in p and "*" not in p
            and all(32 < ord(c) < 127 for c in p)
            and all(seg not in ("", ".", "..") for seg in p.split("/"))):
        return False
    return scope.operation in OPERATIONS


class Supervisor:
    def __init__(self, verifier=None, replay_store=None, clock=None):
        # verifier: trusted callable(claim_dict) -> exactly True.
        # replay_store: trusted object with claim_nonce(nonce) -> exactly
        # True iff this nonce was never claimed before (durable, atomic).
        self._verifier = verifier
        self._replay_store = replay_store
        self._clock = clock or time.time
        self.session_id = secrets.token_hex(16)  # fresh every restart
        self._lock = threading.Lock()
        self._permits = {}
        self._consumed = set()
        self._used_nonces = set()
        self._available = True
        # Restart default-deny: latched until fresh attestation.
        self._latched = True
        self._attested = None   # (head, Scope, incident_fingerprint)
        self._latched_incidents = set()  # known incidents awaiting repair
        self._incident_unknown = True    # restart: prior state unknown

    # -- helpers ---------------------------------------------------------
    def _now(self):
        try:
            now = self._clock()
        except Exception:
            return None
        return float(now) if _finite_number(now) else None

    def _verified(self, claim):
        if not callable(self._verifier):
            return False
        try:
            # Deep copy: a verifier mutating its argument cannot change
            # the values this supervisor acts on.
            return self._verifier(copy.deepcopy(claim)) is True
        except Exception:
            return False

    def _claim_nonce_externally(self, nonce):
        store = self._replay_store
        claim = getattr(store, "claim_nonce", None)
        if not callable(claim):
            return False
        try:
            return claim(nonce) is True
        except Exception:
            return False

    def _invalidate_all(self):
        self._permits.clear()

    def _latch(self, incident=None, unknown=False):
        self._latched = True
        self._attested = None
        if incident is not None:
            self._latched_incidents.add(incident)
        if unknown:
            self._incident_unknown = True
        self._invalidate_all()

    # -- availability / monitor observations ------------------------------
    def set_available(self, available):
        """Unavailable invalidates all permits and latches deny.

        Availability returning does NOT clear the latch: recovery still
        requires a fresh attestation, and old permits stay invalid.
        """
        with self._lock:
            if available is True:
                self._available = True
            else:
                self._available = False
                self._latch(unknown=True)

    def report_monitor_status(self, status):
        """Any non-healthy observation latches deny + invalidates permits.

        A healthy report alone never clears the latch.
        """
        with self._lock:
            if status != "healthy":
                self._latch(unknown=True)
                return False
            return True

    # -- attestation / reconciliation --------------------------------------
    def attest(self, claim):
        """Fresh attestation (after restart) or reconciliation (after a
        failure). Same fail-closed path for both. Returns True only if
        the latch cleared. Never raises.

        claim must be exactly: kind ("fresh_attestation"|"reconciliation"),
        session_id (this session), head, scope (dict with repository/ref/
        path/operation), incident_fingerprint, reconciled_incidents
        (sorted list of incident fingerprints this attestation covers),
        monitor_status ("healthy"), nonce (>=16 chars), expires_at
        (finite, future, <= now+300). The covered list must include every
        known latched incident (exactly those, unless an unknown-state
        latch means the list is whatever the trusted verifier confirms);
        a later/malformed report can never erase a known incident.
        The verifier must approve the whole claim, and the nonce must be
        claimed in the external replay store (cross-restart single-use).
        Clearing the latch invalidates any prior permits (none survive).
        """
        try:
            with self._lock:
                if not self._available or not self._latched:
                    return False
                if not isinstance(claim, dict) or set(claim) != {
                        "kind", "session_id", "head", "scope",
                        "incident_fingerprint", "reconciled_incidents",
                        "monitor_status", "nonce", "expires_at"}:
                    return False
                if claim["kind"] not in ("fresh_attestation",
                                         "reconciliation"):
                    return False
                if claim["session_id"] != self.session_id:
                    return False
                head = claim["head"]
                if not (isinstance(head, str) and HEAD_RE.fullmatch(head)):
                    return False
                scope_d = claim["scope"]
                if not isinstance(scope_d, dict) or set(scope_d) != {
                        "repository", "ref", "path", "operation"}:
                    return False
                scope = Scope(scope_d["repository"], scope_d["ref"],
                              scope_d["path"], scope_d["operation"])
                if not _valid_scope(scope):
                    return False
                incident = claim["incident_fingerprint"]
                if not (isinstance(incident, str)
                        and FINGERPRINT_RE.fullmatch(incident)):
                    return False
                covered = claim["reconciled_incidents"]
                if not isinstance(covered, list) or not covered \
                        or covered != sorted(set(covered)) \
                        or any(not (isinstance(c, str)
                                    and FINGERPRINT_RE.fullmatch(c))
                               for c in covered) \
                        or incident not in covered:
                    return False
                if not self._latched_incidents.issubset(set(covered)):
                    return False
                if not self._incident_unknown \
                        and set(covered) != self._latched_incidents:
                    return False
                if claim["monitor_status"] != "healthy":
                    return False
                nonce = claim["nonce"]
                if not isinstance(nonce, str) or len(nonce) < 16 \
                        or nonce in self._used_nonces:
                    return False
                now = self._now()
                expires = claim["expires_at"]
                if now is None or not _finite_number(expires) \
                        or not (now < expires <= now + MAX_ATTESTATION_TTL):
                    return False
                if not self._verified(claim):
                    return False
                if not self._claim_nonce_externally(nonce):
                    return False  # replay (incl. pre-restart) or no store
                self._used_nonces.add(nonce)
                self._invalidate_all()  # recovery never resurrects permits
                self._latched = False
                self._latched_incidents = set()
                self._incident_unknown = False
                self._attested = (head, scope, incident)
                return True
        except Exception:
            return False

    # Backwards-readable alias: reconciliation is the same gate.
    def reconcile(self, claim):
        return self.attest(claim)

    # -- permit lifecycle --------------------------------------------------
    def issue_permit(self, head, scope, incident_fingerprint,
                     monitor_status, ttl=60):
        """Return a Permit, or None (deny). Never raises.

        Only for exactly the attested (head, scope, incident) tuple, with
        a healthy monitor, and only if the verifier approves a claim
        binding session, head, scope, incident, monitor health and ttl.
        An unhealthy/unknown monitor observation invalidates all permits
        and latches deny.
        """
        try:
            with self._lock:
                if monitor_status != "healthy":
                    self._latch(unknown=True)
                    return None
                if not self._available or self._latched \
                        or self._attested is None:
                    return None
                if not _valid_scope(scope):
                    return None
                if (head, scope, incident_fingerprint) != self._attested:
                    return None
                if not _finite_number(ttl) or not (0 < ttl <= MAX_PERMIT_TTL):
                    return None
                now = self._now()
                if now is None:
                    self._latch(unknown=True)
                    return None
                claim = {"kind": "permit_issue",
                         "session_id": self.session_id, "head": head,
                         "scope": scope.as_dict(),
                         "incident_fingerprint": incident_fingerprint,
                         "monitor_status": monitor_status, "ttl": ttl}
                if not self._verified(claim):
                    return None
                permit = Permit(permit_id=secrets.token_hex(16),
                                session_id=self.session_id, head=head,
                                scope=scope,
                                incident_fingerprint=incident_fingerprint,
                                issued_at=now, expires_at=now + ttl)
                if not math.isfinite(permit.expires_at):
                    return None
                self._permits[permit.permit_id] = permit
                return permit
        except Exception:
            return None

    def consume_permit(self, permit, head, scope, monitor_status):
        """Atomically consume a permit for one write. True exactly once.

        Unhealthy/unknown monitor or unavailable supervisor invalidates
        all permits and latches deny (the presented permit included).
        """
        try:
            with self._lock:
                if monitor_status != "healthy":
                    self._latch(unknown=True)
                    return False
                if not self._available or self._latched:
                    return False
                if not isinstance(permit, Permit):
                    return False
                issued = self._permits.get(permit.permit_id)
                if issued is None or issued != permit:
                    return False  # forged, foreign, or pre-restart permit
                if permit.permit_id in self._consumed:
                    return False  # replay
                if permit.session_id != self.session_id:
                    return False
                if head != permit.head or scope != permit.scope:
                    return False  # pinned head / exact scope
                if self._attested != (permit.head, permit.scope,
                                      permit.incident_fingerprint):
                    return False
                now = self._now()
                if now is None:
                    self._latch(unknown=True)
                    return False
                if not (math.isfinite(permit.issued_at)
                        and math.isfinite(permit.expires_at)) \
                        or now < permit.issued_at or now >= permit.expires_at:
                    return False
                self._consumed.add(permit.permit_id)  # spent before True
                return True
        except Exception:
            return False

    # -- failure latch -------------------------------------------------------
    def report_failure(self, kind, incident_fingerprint=None,
                       all_storage_failed=False):
        """Latch deny and invalidate all permits. Never raises.

        A malformed report (unknown kind, bad/missing incident) is itself
        an unknown state: it latches deny too, with the incident unknown,
        so recovery then needs an attestation naming whatever incident
        the trusted verifier confirms. Returns True iff the report was
        well-formed; the latch is set either way.
        """
        try:
            with self._lock:
                well_formed = kind in FAILURE_KINDS and isinstance(
                    incident_fingerprint, str) and bool(
                    FINGERPRINT_RE.fullmatch(incident_fingerprint))
                # Malformed: latch as unknown, but preserve every known
                # latched incident (never let a bad report erase one).
                self._latch(incident_fingerprint if well_formed else None,
                            unknown=not well_formed)
                return well_formed
        except Exception:
            try:
                with self._lock:
                    self._latch(unknown=True)
            except Exception:
                pass
            return False
