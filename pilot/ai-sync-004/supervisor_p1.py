"""P1 Supervisor prototype (pure, in-memory, stdlib only).

Separate workstream for the rev4 escalation: if an unlatched durable state
exists, BOTH state and marker writes fail, and the process restarts, the
monitor alone cannot distinguish that from "nothing happened". This
supervisor is the external deny latch: it owns the write gate, defaults to
deny on every restart, and never lets a permit survive a restart, a failure
report, or its own expiry.

Contract:
- A fresh Supervisor instance knows no permits. Permits issued by a previous
  instance (pre-restart) are unknown here and always denied; there is no
  permit persistence to reload, by design.
- Issuing requires an independently verified fresh session: the injected
  trusted `verifier` callable must return exactly True for the session
  claim. No verifier, a verifier exception, or any non-True return denies.
  A dict/string "clearance" alone never verifies anything.
- A permit is bound to: this session, a pinned head (40 lowercase hex),
  an exact scope string (wildcards rejected), an incident fingerprint
  (64 lowercase hex), issue/expiry times, and a random single-use id.
- Consumption is atomic under one lock: the permit is marked consumed
  before True is returned, so simultaneous consumers get exactly one True.
  Replay, expiry, head/scope mismatch, unhealthy monitor, pending
  reconciliation, or an unavailable supervisor all deny.
- Any failure report (monitor crash, timeout, persistence failure,
  unknown state, supervisor failure) latches deny and invalidates all
  outstanding permits. If ALL durable storage failed, this prototype does
  NOT claim durable incident recovery: no new permit is issued until a
  trusted external reconciliation, verified out-of-band and bound to the
  incident fingerprint + single-use nonce + expiry + exact scope,
  succeeds. Reconciliation nonces cannot be replayed.
- The monitor cannot bypass the gate: it holds no permit-issuing
  capability; the only path to a write is consume_permit() returning True
  for a permit this supervisor issued in this session.

TOCTOU limitation (explicit): consume_permit() is a point-in-time check.
Between consumption and the caller's actual write, the pinned head could
move or a new incident could occur. This prototype cannot close that gap;
a real deployment must re-check the head at write time or use a
conditional write (e.g. compare-and-swap on the head), and must treat a
consumed-but-unwritten permit as spent, never reusable.

No real GitHub writes, credentials, deployment, or permission changes.
"""
import re
import secrets
import threading
import time
from dataclasses import dataclass

HEAD_RE = re.compile(r"[0-9a-f]{40}")
FINGERPRINT_RE = re.compile(r"[0-9a-f]{64}")
FAILURE_KINDS = {"monitor_crash", "monitor_timeout", "persistence_failure",
                 "unknown_state", "supervisor_failure"}
MAX_PERMIT_TTL = 300  # seconds; permits are short-lived by design


@dataclass(frozen=True)
class Permit:
    permit_id: str
    session_id: str
    head: str
    scope: str
    incident_fingerprint: str
    issued_at: float
    expires_at: float


class Supervisor:
    def __init__(self, verifier=None, clock=None):
        # verifier: trusted callable(claim_dict) -> exactly True.
        self._verifier = verifier
        self._clock = clock or time.time
        self.session_id = secrets.token_hex(16)  # fresh every restart
        self._lock = threading.Lock()
        self._permits = {}       # permit_id -> Permit (this session only)
        self._consumed = set()   # permit_ids already spent
        self._latched = False    # deny latch after any failure report
        self._needs_reconciliation = False
        self._incident = None    # incident fingerprint while latched
        self._used_nonces = set()
        self._available = True

    # -- helpers ---------------------------------------------------------
    def _verified(self, claim):
        if not callable(self._verifier):
            return False
        try:
            return self._verifier(claim) is True
        except Exception:
            return False

    @staticmethod
    def _valid_scope(scope):
        return (isinstance(scope, str) and 0 < len(scope) <= 200
                and "*" not in scope and "\x00" not in scope)

    def set_available(self, available):
        """Simulate supervisor (un)availability; unavailable = deny all."""
        with self._lock:
            self._available = available is True

    # -- permit lifecycle -------------------------------------------------
    def issue_permit(self, session_claim, head, scope, incident_fingerprint,
                     monitor_status, ttl=60):
        """Return a Permit, or None (deny). Never raises."""
        try:
            with self._lock:
                if not self._available or self._latched \
                        or self._needs_reconciliation:
                    return None
                if monitor_status != "healthy":
                    return None
                if not (isinstance(head, str) and HEAD_RE.fullmatch(head)):
                    return None
                if not self._valid_scope(scope):
                    return None
                if not (isinstance(incident_fingerprint, str)
                        and FINGERPRINT_RE.fullmatch(incident_fingerprint)):
                    return None
                if type(ttl) not in (int, float) or isinstance(ttl, bool) \
                        or not (0 < ttl <= MAX_PERMIT_TTL):
                    return None
                if not isinstance(session_claim, dict) \
                        or session_claim.get("session_id") != self.session_id:
                    return None
                if not self._verified(session_claim):
                    return None
                now = self._clock()
                permit = Permit(
                    permit_id=secrets.token_hex(16),
                    session_id=self.session_id, head=head, scope=scope,
                    incident_fingerprint=incident_fingerprint,
                    issued_at=now, expires_at=now + ttl)
                self._permits[permit.permit_id] = permit
                return permit
        except Exception:
            return None

    def consume_permit(self, permit, head, scope, monitor_status):
        """Atomically consume a permit for one write. True exactly once."""
        try:
            with self._lock:
                if not self._available or self._latched \
                        or self._needs_reconciliation:
                    return False
                if monitor_status != "healthy":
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
                now = self._clock()
                if now < permit.issued_at or now >= permit.expires_at:
                    return False  # stale / expired / clock moved backwards
                self._consumed.add(permit.permit_id)  # spent before True
                return True
        except Exception:
            return False

    # -- failure latch + reconciliation -----------------------------------
    def report_failure(self, kind, incident_fingerprint,
                       all_storage_failed=False):
        """Latch deny. Returns True if latched. Never raises."""
        try:
            with self._lock:
                if kind not in FAILURE_KINDS:
                    kind = "unknown_state"
                if not (isinstance(incident_fingerprint, str)
                        and FINGERPRINT_RE.fullmatch(incident_fingerprint)):
                    return False
                self._latched = True
                self._incident = incident_fingerprint
                self._permits.clear()  # outstanding permits invalidated
                if all_storage_failed is True or kind == "persistence_failure":
                    # No durable-recovery claim: external reconciliation
                    # is required before any new permit.
                    self._needs_reconciliation = True
                return True
        except Exception:
            return False

    def reconcile(self, clearance):
        """Clear the latch only via trusted out-of-band verification.

        clearance must be a dict bound to the latched incident, exact scope
        'reconcile:<incident>', a fresh nonce (>=16 chars, single-use),
        and a future expiry; the verifier must return exactly True for it.
        A forged dict without verifier approval changes nothing.
        """
        try:
            with self._lock:
                if not self._latched or not isinstance(clearance, dict):
                    return False
                if clearance.get("incident_fingerprint") != self._incident:
                    return False
                if clearance.get("scope") != f"reconcile:{self._incident}":
                    return False
                nonce = clearance.get("nonce")
                if not isinstance(nonce, str) or len(nonce) < 16 \
                        or nonce in self._used_nonces:
                    return False
                expires = clearance.get("expires_at")
                if type(expires) not in (int, float) \
                        or isinstance(expires, bool) \
                        or expires <= self._clock():
                    return False
                if set(clearance) != {"incident_fingerprint", "scope",
                                      "nonce", "expires_at"}:
                    return False
                if not self._verified(clearance):
                    return False
                self._used_nonces.add(nonce)
                self._latched = False
                self._needs_reconciliation = False
                self._incident = None
                return True
        except Exception:
            return False
