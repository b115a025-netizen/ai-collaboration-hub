"""ai-sync-004 integration v6: conditional executor (simulated transport).

v5 stopped at a dry-run gate and named TOCTOU as an open limit: the
head can move between gate evaluation and any real write. v6 closes
that gap *as far as a conditional write API allows* and, just as
importantly, handles the ambiguity that remains when a write may or
may not have landed. There is still NO real GitHub write in this
module: the transport is injected, and the only transport shipped
here is an in-memory simulation. A real adapter must provide the
same atomic compare-and-swap contract; if it cannot, this executor
must not be pointed at it.

Transport contract (all three methods required):
- ``snapshot()`` -> {"head": 40-hex, "observed_at": aware datetime,
  "files": {path: {"size": int, "sha256": hex}},
  "head_parent": 40-hex or None,
  "head_plan_fingerprint": 64-hex or None}
  ``head_parent`` / ``head_plan_fingerprint`` describe how the
  current head commit was created (in git terms: its parent and a
  plan-fingerprint trailer in the commit message). They are what
  makes post-crash reconciliation able to attribute a commit to
  this plan instead of merely noticing identical files.
- ``conditional_create(expected_head, files, plan_fingerprint)``
  Atomically: if current head != expected_head, or any target path
  already exists (case-insensitively), raise ``CasRejected`` and
  write NOTHING. Otherwise create all files in one commit whose
  parent is expected_head and which carries plan_fingerprint, and
  return the new head. Any other failure must raise
  ``AmbiguousTransportError`` (or anything else): the executor then
  treats the outcome as UNKNOWN, never as "probably failed".

Execution protocol (fail-closed, journal-first):
1. Rebuild the plan from its fields + actual bytes via the public
   v5 builder; a tampered plan denies before anything else.
2. Consult the execution journal (a v4 Ledger + anchor, in a file
   SEPARATE from the v5 dry-run journal: dry-run acceptance must
   not consume the approval token, execution must). Already
   committed content returns ``already_committed`` with no second
   write, including after restart. A token already spent on
   different content denies. An intent without an outcome denies
   as ``unknown_requires_reconciliation`` -- never blind-retry.
3. Fresh snapshot + v5 gate (approval token, freshness, create-new
   paths). Gate denial records nothing, so a corrected approval
   can still be presented.
4. Append an ``intent`` record inside the journal lock, re-checking
   state there, so concurrent executors cannot both proceed: one
   wins the intent, the others see it and stop. The intent binds
   fingerprints of the whole pre-write file map and of the only
   acceptable post-write file map, so a transport that deletes or
   modifies OTHER files during the create is caught, not just a
   manifest-only check.
5. Call ``conditional_create`` OUTSIDE the journal lock. The CAS
   condition on expected_head is what closes the gate-to-write
   race: if the head moved in between, the transport rejects and
   zero files are written.
6. On success, verify a fresh snapshot (head == returned head,
   parent == expected_head, plan fingerprint matches, every
   manifest file exact, whole file map == expected-after
   fingerprint) before appending a ``committed`` outcome.
   Verification failure, a transport exception, or a journal
   failure after the write all yield UNKNOWN, not success.
7. ``reconcile()`` resolves an intent-without-outcome from a fresh
   (<=5 min old) snapshot only, and only for the same approval
   token/approver that opened the intent: attributable commit -> ``committed_reconciled``;
   head unchanged and no target paths -> ``not_committed`` (the
   same plan may be retried, attempts capped); head moved and no
   target paths -> ``not_committed_head_moved`` (plan is dead, a
   new plan + new approval are required); partial files, identical
   files without plan attribution, or anything unclassifiable ->
   ``unknown_escalated``, terminal, human resolves outside this
   module. Reconcile never writes to the transport.

External premises (unchanged from v5, not closed here): approval
token issuance/verifier, clock, snapshot authenticity, journal and
anchor stored separately, and -- new in v6 -- that the real
transport's conditional_create is genuinely atomic. The simulated
transport proves the protocol against a faithful CAS model; it
does not prove GitHub offers one. That adapter question (which
API, what its failure modes are) is deliberately left for a
separately approved step, and no real write may happen before it.
"""
import copy
import hashlib
import json
import re
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from conditional_write_v5 import build_write_plan, evaluate_gate
from ledger_v4 import Ledger, LedgerCorrupt, LedgerWriteFailure
from manifest_v5 import HEAD_RE, SHA256_RE, valid_path

MAX_ATTEMPTS = 3
MAX_SNAPSHOT_FILES = 10000
_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_RECORD_KEYS = {
    "event_id", "idempotency_key", "kind", "phase", "status",
    "plan_fingerprint", "content_fingerprint",
    "manifest_fingerprint", "expected_head", "repo", "ref",
    "file_count", "total_bytes", "approval_token_id", "approver",
    "submitter", "attempt", "recorded_at", "new_head",
    "commits_performed", "pre_snapshot_fingerprint",
    "expected_after_fingerprint",
}
_TERMINAL = {"committed", "committed_reconciled", "cas_rejected",
             "not_committed_head_moved", "unknown_escalated"}


class CasRejected(Exception):
    """Transport atomically refused: head moved or path exists.
    Guarantees nothing was written."""


class AmbiguousTransportError(Exception):
    """Transport failed in a way that may or may not have written."""


@dataclass
class ExecResult:
    status: str
    reasons: tuple = ()
    plan_fingerprint: object = None
    content_fingerprint: object = None
    new_head: object = None
    # 1 = one commit landed, 0 = provably none, None = unknown.
    commits_performed: object = 0
    recorded: bool = False


def _fmt_ts(ts):
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(v):
    if type(v) is not str:
        return None
    try:
        ts = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        return None
    return ts.astimezone(timezone.utc) if ts.tzinfo else None


def _valid_label(v):
    return type(v) is str and _LABEL_RE.fullmatch(v) is not None


def _rebuild_plan(plan, files):
    """Return (plan, errors) with plan proven self-consistent.

    Rebuilding through the public v5 builder means every
    fingerprint, count and manifest entry is recomputed from the
    actual bytes; equality of plan_fingerprint then binds the
    whole submitted plan. ``files`` must be an exact dict of
    str -> bytes snapshot taken by the caller.
    """
    if type(plan) is not dict:
        return None, ["bad_plan_shape"]
    created = _parse_ts(plan.get("created_at"))
    manifest = plan.get("manifest")
    if created is None or type(manifest) is not list or not manifest:
        return None, ["bad_plan_shape"]
    try:
        permitted = {e["path"] for e in manifest
                     if type(e) is dict and type(e.get("path")) is str}
    except Exception:
        return None, ["bad_plan_shape"]
    if len(permitted) != len(manifest):
        return None, ["bad_plan_shape"]
    rebuilt, errors = build_write_plan(
        repo=plan.get("repo"), ref=plan.get("ref"),
        expected_head=plan.get("expected_head"), files=files,
        permitted_paths=permitted,
        idempotency_key=plan.get("idempotency_key"), now=created)
    if errors:
        return None, errors
    if rebuilt != plan:
        return None, ["plan_rebuild_mismatch"]
    return rebuilt, []


def _snapshot_files(files):
    if type(files) is not dict:
        return None
    snap = {}
    for path, content in files.items():
        if type(path) is not str or type(content) is not bytes:
            return None
        snap[path] = bytes(content)
    return snap


def _valid_snapshot(snap):
    """Strict transport snapshot shape; anything else is untrusted."""
    if type(snap) is not dict or set(snap) != {
            "head", "observed_at", "files", "head_parent",
            "head_plan_fingerprint"}:
        return False
    if type(snap["head"]) is not str \
            or not HEAD_RE.fullmatch(snap["head"]):
        return False
    if not isinstance(snap["observed_at"], datetime) \
            or snap["observed_at"].tzinfo is None:
        return False
    parent = snap["head_parent"]
    if parent is not None and (type(parent) is not str
                               or not HEAD_RE.fullmatch(parent)):
        return False
    hpf = snap["head_plan_fingerprint"]
    if hpf is not None and (type(hpf) is not str
                            or not SHA256_RE.fullmatch(hpf)):
        return False
    files = snap["files"]
    if type(files) is not dict or len(files) > MAX_SNAPSHOT_FILES:
        return False
    for path, meta in files.items():
        if not valid_path(path) or type(meta) is not dict \
                or set(meta) != {"size", "sha256"} \
                or type(meta["size"]) is not int or meta["size"] < 0 \
                or type(meta["sha256"]) is not str \
                or not SHA256_RE.fullmatch(meta["sha256"]):
            return False
    return True


def _manifest_state(plan, snap):
    """Classify manifest paths in a snapshot.

    Returns "exact" (all present, size+sha match), "absent" (none
    present, case-insensitively), "partial" (some present), or
    "mismatch" (all present but content differs).
    """
    files = snap["files"]
    lower = {p.lower(): p for p in files}
    present = [e for e in plan["manifest"]
               if e["path"].lower() in lower]
    if not present:
        return "absent"
    if len(present) != len(plan["manifest"]):
        return "partial"
    for entry in plan["manifest"]:
        meta = files.get(entry["path"])
        if meta is None or meta["size"] != entry["size"] \
                or meta["sha256"] != entry["sha256"]:
            return "mismatch"
    return "exact"


def _files_fingerprint(files):
    """Fingerprint of a snapshot file map {path: {size, sha256}}."""
    return hashlib.sha256(json.dumps(
        files, sort_keys=True, separators=(",", ":"),
        ensure_ascii=True).encode("ascii")).hexdigest()


def _fresh(snap, now):
    observed = snap["observed_at"].astimezone(timezone.utc)
    return observed <= now + timedelta(seconds=60) \
        and now - observed <= timedelta(seconds=300)


def _valid_record(data):
    """Strict semantic shape for one execution-journal entry."""
    marker = data.get("marker")
    if type(marker) is not list or len(marker) != 2 \
            or not all(type(x) is str for x in marker):
        return False
    for key in ("seen_ids", "seen_keys"):
        v = data.get(key)
        if type(v) is not list or not all(type(x) is str for x in v):
            return False
    rec = data.get("record")
    if type(rec) is not dict or set(rec) != _RECORD_KEYS \
            or rec["event_id"] != marker[0] \
            or rec["idempotency_key"] != marker[1] \
            or rec["kind"] != "conditional_write_execution_v6":
        return False
    if rec["phase"] == "intent":
        if rec["status"] != "intent_recorded" \
                or rec["new_head"] is not None \
                or rec["commits_performed"] != 0:
            return False
    elif rec["phase"] == "outcome":
        if rec["status"] not in _TERMINAL | {"not_committed"}:
            return False
        if rec["status"] in ("committed", "committed_reconciled"):
            if type(rec["new_head"]) is not str \
                    or not HEAD_RE.fullmatch(rec["new_head"]) \
                    or rec["commits_performed"] != 1:
                return False
        elif rec["status"] == "unknown_escalated":
            if rec["commits_performed"] is not None:
                return False
        elif rec["commits_performed"] != 0:
            return False
    else:
        return False
    if type(rec["attempt"]) is not int \
            or not 1 <= rec["attempt"] <= MAX_ATTEMPTS \
            or type(rec["file_count"]) is not int \
            or rec["file_count"] < 1 \
            or type(rec["total_bytes"]) is not int \
            or rec["total_bytes"] < 0 \
            or not _valid_label(rec["approval_token_id"]) \
            or not _valid_label(rec["approver"]) \
            or not _valid_label(rec["submitter"]) \
            or not _valid_label(rec["idempotency_key"]) \
            or _parse_ts(rec["recorded_at"]) is None:
        return False
    if type(rec["expected_head"]) is not str \
            or not HEAD_RE.fullmatch(rec["expected_head"]):
        return False
    return all(type(rec[k]) is str and SHA256_RE.fullmatch(rec[k])
               for k in ("plan_fingerprint", "content_fingerprint",
                         "manifest_fingerprint",
                         "pre_snapshot_fingerprint",
                         "expected_after_fingerprint"))


class _JournalState:
    """Replayed execution-journal state for one plan.

    Replay is strict: records for this content must cross-check
    against the plan itself and form a legal sequence
    (intent n -> outcome n, attempts counting up from 1, no intent
    after a terminal outcome, outcome token == intent token).
    Anything else is semantic corruption: deny, never append past
    it. A keyless hash chain cannot stop a knowledgeable forger
    who recomputes it (v4 limit, unchanged); strict replay stops
    malformed or inconsistent records from being acted on.
    """

    def __init__(self, entries, plan, token_id):
        self.intents = 0
        self.outcome = None
        self.committed_head = None
        self.token_spent_elsewhere = False
        self.open_intent = False
        self.open_intent_record = None
        content_fp = plan["content_fingerprint"]
        expect = "intent"      # next legal phase for this content
        attempt = 0
        intent_token = None
        terminal = False
        for entry in entries:
            if entry["type"] != "processed" \
                    or not _valid_record(entry["data"]):
                raise LedgerCorrupt("execution journal semantic corrupt")
            rec = entry["data"]["record"]
            if rec["approval_token_id"] == token_id \
                    and rec["content_fingerprint"] != content_fp:
                self.token_spent_elsewhere = True
            if rec["content_fingerprint"] != content_fp:
                continue
            if (rec["plan_fingerprint"] != plan["plan_fingerprint"]
                    or rec["manifest_fingerprint"]
                    != plan["manifest_fingerprint"]
                    or rec["expected_head"] != plan["expected_head"]
                    or rec["repo"] != plan["repo"]
                    or rec["ref"] != plan["ref"]
                    or rec["file_count"] != plan["file_count"]
                    or rec["total_bytes"] != plan["total_bytes"]
                    or rec["idempotency_key"]
                    != plan["idempotency_key"]):
                raise LedgerCorrupt("journal record/plan mismatch")
            if terminal or rec["phase"] != expect:
                raise LedgerCorrupt("journal sequence corrupt")
            if rec["phase"] == "intent":
                attempt += 1
                if rec["attempt"] != attempt:
                    raise LedgerCorrupt("journal attempt corrupt")
                self.intents = attempt
                intent_token = rec["approval_token_id"]
                self.open_intent_record = rec
                expect = "outcome"
            else:
                if rec["attempt"] != attempt \
                        or rec["approval_token_id"] != intent_token:
                    raise LedgerCorrupt("journal outcome corrupt")
                self.outcome = rec
                if rec["status"] in ("committed",
                                     "committed_reconciled"):
                    self.committed_head = rec["new_head"]
                self.open_intent_record = None
                terminal = rec["status"] in _TERMINAL
                expect = "intent"
        self.open_intent = expect == "outcome"


class ConditionalExecutor:
    """Journal-first conditional executor over an injected transport.

    ``journal_path``/``anchor_path`` follow ledger_v4 rules and
    must be a journal dedicated to execution (not the v5 dry-run
    journal). No method raises for gate/transport/journal failure;
    every failure is a fail-closed ExecResult.
    """

    def __init__(self, journal_path, anchor_path, journal_key=None,
                 anchor_key=None):
        if type(journal_path) is not str or not journal_path \
                or type(anchor_path) is not str or not anchor_path:
            raise ValueError("journal_path and anchor_path required")
        self._ledger = Ledger(journal_path, key=journal_key,
                              anchor_path=anchor_path,
                              anchor_key=anchor_key)

    # -- journal helpers ------------------------------------------------
    def _record(self, plan, token, submitter, phase, status, attempt,
                now, new_head=None, commits=0, pre_fp=None,
                expected_after_fp=None):
        event_id = "exec-{}-{}-{}".format(
            plan["content_fingerprint"][:32], phase, attempt)
        record = {
            "event_id": event_id,
            "idempotency_key": plan["idempotency_key"],
            "kind": "conditional_write_execution_v6",
            "phase": phase,
            "status": status,
            "plan_fingerprint": plan["plan_fingerprint"],
            "content_fingerprint": plan["content_fingerprint"],
            "manifest_fingerprint": plan["manifest_fingerprint"],
            "expected_head": plan["expected_head"],
            "repo": plan["repo"],
            "ref": plan["ref"],
            "file_count": plan["file_count"],
            "total_bytes": plan["total_bytes"],
            "approval_token_id": token["token_id"],
            "approver": token["approver"],
            "submitter": submitter,
            "attempt": attempt,
            "recorded_at": _fmt_ts(now),
            "new_head": new_head,
            "commits_performed": commits,
            "pre_snapshot_fingerprint": pre_fp,
            "expected_after_fingerprint": expected_after_fp,
        }
        self._ledger.append("processed", {
            "marker": [event_id, plan["idempotency_key"]],
            "record": record,
            "seen_ids": [event_id],
            "seen_keys": []})
        return record

    def _state_locked(self, plan, token_id):
        return _JournalState(self._ledger.entries(), plan, token_id)

    @staticmethod
    def _result(status, plan, reasons=(), **kw):
        return ExecResult(status, tuple(reasons),
                          plan["plan_fingerprint"],
                          plan["content_fingerprint"], **kw)

    def _precheck(self, plan, token_id):
        """Journal state decision shared by execute/reconcile.

        Returns (state, early_result_or_None). Caller holds no lock;
        this opens its own transaction for a consistent read.
        """
        with self._ledger.transaction():
            state = self._state_locked(plan, token_id)
        if state.committed_head is not None:
            return state, self._result(
                "already_committed", plan,
                ("content_already_committed",),
                new_head=state.committed_head, commits_performed=0)
        if state.token_spent_elsewhere:
            return state, self._result(
                "denied", plan, ("approval_token_reuse",))
        if state.outcome is not None \
                and state.outcome["status"] in _TERMINAL:
            return state, self._result(
                "denied", plan,
                ("terminal_outcome:" + state.outcome["status"],))
        return state, None

    # -- execution --------------------------------------------------------
    def execute(self, plan, files, *, transport, approval_token,
                approval_verifier, submitter, now):
        try:
            return self._execute(plan, files, transport,
                                 approval_token, approval_verifier,
                                 submitter, now)
        except Exception:
            pfp = plan.get("plan_fingerprint") \
                if type(plan) is dict else None
            cfp = plan.get("content_fingerprint") \
                if type(plan) is dict else None
            return ExecResult("denied", ("executor_internal_error",),
                              pfp if type(pfp) is str else None,
                              cfp if type(cfp) is str else None)

    def _execute(self, plan, files, transport, token, verifier,
                 submitter, now):
        if not isinstance(now, datetime) or now.tzinfo is None:
            return ExecResult("denied", ("bad_clock",))
        now = now.astimezone(timezone.utc)
        snap_files = _snapshot_files(files)
        if snap_files is None:
            return ExecResult("denied", ("bad_files",))
        plan, errors = _rebuild_plan(copy.deepcopy(plan), snap_files)
        if errors:
            return ExecResult("denied", tuple(errors))
        if type(token) is not dict \
                or not _valid_label(token.get("token_id")) \
                or not _valid_label(token.get("approver")) \
                or not _valid_label(submitter):
            return self._result("denied", plan, ("bad_approval",))
        token = copy.deepcopy(token)
        try:
            state, early = self._precheck(plan, token["token_id"])
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))
        if early is not None:
            return early
        if state.open_intent:
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("intent_without_outcome",), commits_performed=None)
        if state.intents >= MAX_ATTEMPTS:
            return self._result("denied", plan,
                                ("attempts_exhausted",))

        # Fresh snapshot + v5 gate. Denial here records nothing.
        try:
            snap = transport.snapshot()
        except Exception:
            return self._result("denied", plan,
                                ("snapshot_unavailable",))
        if not _valid_snapshot(snap):
            return self._result("denied", plan, ("bad_snapshot",))
        gate = evaluate_gate(
            plan, snap_files, observed_head=snap["head"],
            observed_at=snap["observed_at"],
            existing_paths=set(snap["files"]),
            approval_token=token, approval_verifier=verifier,
            submitter=submitter, now=now)
        if not gate.executable:
            return self._result("denied", plan, gate.reasons)
        # Bind the exact pre-state and the only acceptable
        # post-state into the intent, so a transport that deletes
        # or modifies OTHER files during the create is caught by
        # post-write verification and by reconcile(), not just a
        # manifest-only check.
        pre_fp = _files_fingerprint(snap["files"])
        expected_after = dict(snap["files"])
        for entry in plan["manifest"]:
            expected_after[entry["path"]] = {
                "size": entry["size"], "sha256": entry["sha256"]}
        expected_after_fp = _files_fingerprint(expected_after)

        # Claim the intent under the journal lock, re-checking state
        # there: a concurrent executor that won the intent (or even
        # finished) is seen here, not raced past.
        attempt = state.intents + 1
        try:
            with self._ledger.transaction():
                state = self._state_locked(plan, token["token_id"])
                if state.committed_head is not None:
                    return self._result(
                        "already_committed", plan,
                        ("content_already_committed",),
                        new_head=state.committed_head)
                if state.token_spent_elsewhere:
                    return self._result(
                        "denied", plan, ("approval_token_reuse",))
                if state.open_intent:
                    return self._result(
                        "unknown_requires_reconciliation", plan,
                        ("intent_without_outcome",),
                        commits_performed=None)
                if state.outcome is not None \
                        and state.outcome["status"] in _TERMINAL:
                    return self._result(
                        "denied", plan,
                        ("terminal_outcome:"
                         + state.outcome["status"],))
                if state.intents >= MAX_ATTEMPTS:
                    return self._result("denied", plan,
                                        ("attempts_exhausted",))
                attempt = state.intents + 1
                self._record(plan, token, submitter, "intent",
                             "intent_recorded", attempt, now,
                             pre_fp=pre_fp,
                             expected_after_fp=expected_after_fp)
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))

        # The CAS call itself. Head movement since the gate snapshot
        # is caught here atomically by the transport, not by us.
        try:
            new_head = transport.conditional_create(
                plan["expected_head"], dict(snap_files),
                plan["plan_fingerprint"])
        except CasRejected:
            return self._finish(plan, token, submitter, attempt, now,
                                "cas_rejected", commits=0,
                                status="denied",
                                reasons=("cas_rejected_head_or_path",),
                                pre_fp=pre_fp,
                                expected_after_fp=expected_after_fp)
        except Exception:
            # May or may not have written. Intent stays open;
            # reconcile() is the only way forward. Never retry here.
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("transport_ambiguous",), commits_performed=None,
                recorded=True)

        if type(new_head) is not str \
                or not HEAD_RE.fullmatch(new_head) \
                or new_head == plan["expected_head"]:
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("bad_new_head_from_transport",),
                commits_performed=None, recorded=True)
        # Post-write verification before claiming success.
        try:
            after = transport.snapshot()
        except Exception:
            after = None
        if not _valid_snapshot(after) or not _fresh(after, now) \
                or after["head"] != new_head \
                or after["head_parent"] != plan["expected_head"] \
                or after["head_plan_fingerprint"] \
                != plan["plan_fingerprint"] \
                or _manifest_state(plan, after) != "exact" \
                or _files_fingerprint(after["files"]) \
                != expected_after_fp:
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("post_write_verification_failed",),
                new_head=new_head, commits_performed=None,
                recorded=True)
        return self._finish(plan, token, submitter, attempt, now,
                            "committed", commits=1, status="committed",
                            new_head=new_head, pre_fp=pre_fp,
                            expected_after_fp=expected_after_fp)

    def _finish(self, plan, token, submitter, attempt, now,
                outcome_status, *, commits, status, reasons=(),
                new_head=None, pre_fp=None, expected_after_fp=None):
        """Append an outcome; journal failure downgrades to UNKNOWN
        (the write state is then proven only by reconcile())."""
        try:
            with self._ledger.transaction():
                self._record(plan, token, submitter, "outcome",
                             outcome_status, attempt, now,
                             new_head=new_head, commits=commits,
                             pre_fp=pre_fp,
                             expected_after_fp=expected_after_fp)
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("outcome_journal_failure:" + type(exc).__name__,),
                new_head=new_head, commits_performed=None,
                recorded=True)
        return self._result(status, plan, reasons, new_head=new_head,
                            commits_performed=commits, recorded=True)

    # -- reconciliation ---------------------------------------------------
    def reconcile(self, plan, files, *, transport, approval_token,
                  submitter, now):
        """Resolve an open intent from a fresh snapshot. Never writes
        to the transport. See module docstring for the four cases."""
        try:
            return self._reconcile(plan, files, transport,
                                   approval_token, submitter, now)
        except Exception:
            return ExecResult("denied", ("executor_internal_error",))

    def _reconcile(self, plan, files, transport, token, submitter,
                   now):
        if not isinstance(now, datetime) or now.tzinfo is None:
            return ExecResult("denied", ("bad_clock",))
        now = now.astimezone(timezone.utc)
        snap_files = _snapshot_files(files)
        if snap_files is None:
            return ExecResult("denied", ("bad_files",))
        plan, errors = _rebuild_plan(copy.deepcopy(plan), snap_files)
        if errors:
            return ExecResult("denied", tuple(errors))
        if type(token) is not dict \
                or not _valid_label(token.get("token_id")) \
                or not _valid_label(token.get("approver")) \
                or not _valid_label(submitter):
            return self._result("denied", plan, ("bad_approval",))
        token = copy.deepcopy(token)
        try:
            with self._ledger.transaction():
                state = self._state_locked(plan, token["token_id"])
                if state.committed_head is not None:
                    return self._result(
                        "already_committed", plan,
                        ("content_already_committed",),
                        new_head=state.committed_head)
                if not state.open_intent:
                    return self._result(
                        "denied", plan, ("no_open_intent",))
                intent = state.open_intent_record
                # Reconciliation closes the intent that a specific
                # approval opened; a different token/approver must
                # not be able to close (or claim) it.
                if token["token_id"] != intent["approval_token_id"] \
                        or token["approver"] != intent["approver"]:
                    return self._result(
                        "denied", plan,
                        ("reconcile_token_mismatch",))
                attempt = state.intents
                pre_fp = intent["pre_snapshot_fingerprint"]
                expected_after_fp = \
                    intent["expected_after_fingerprint"]
                # Snapshot inside the lock so no concurrent executor
                # can interleave a new intent between classification
                # and the outcome append. (Transport writes by OTHER
                # actors are still possible; classification below is
                # conservative about that.)
                try:
                    snap = transport.snapshot()
                except Exception:
                    snap = None
                if not _valid_snapshot(snap) or not _fresh(snap, now):
                    # A stale/cached snapshot must not classify an
                    # ambiguous write: it may predate the commit.
                    return self._result(
                        "unknown_requires_reconciliation", plan,
                        ("bad_or_stale_snapshot",),
                        commits_performed=None)
                mstate = _manifest_state(plan, snap)
                attributable = (
                    snap["head_parent"] == plan["expected_head"]
                    and snap["head_plan_fingerprint"]
                    == plan["plan_fingerprint"]
                    and snap["head"] != plan["expected_head"])
                if mstate == "exact" and attributable \
                        and _files_fingerprint(snap["files"]) \
                        == expected_after_fp:
                    self._record(plan, token, submitter, "outcome",
                                 "committed_reconciled", attempt, now,
                                 new_head=snap["head"], commits=1,
                                 pre_fp=pre_fp,
                                 expected_after_fp=expected_after_fp)
                    return self._result(
                        "committed_reconciled", plan,
                        new_head=snap["head"], commits_performed=1,
                        recorded=True)
                if mstate == "absent" \
                        and snap["head"] == plan["expected_head"] \
                        and _files_fingerprint(snap["files"]) == pre_fp:
                    self._record(plan, token, submitter, "outcome",
                                 "not_committed", attempt, now,
                                 commits=0, pre_fp=pre_fp,
                                 expected_after_fp=expected_after_fp)
                    return self._result(
                        "not_committed", plan,
                        ("head_unchanged_no_files",),
                        commits_performed=0, recorded=True)
                if mstate == "absent":
                    self._record(
                        plan, token, submitter, "outcome",
                        "not_committed_head_moved", attempt, now,
                        commits=0, pre_fp=pre_fp,
                        expected_after_fp=expected_after_fp)
                    return self._result(
                        "not_committed_head_moved", plan,
                        ("head_moved_no_files_new_plan_required",),
                        commits_performed=0, recorded=True)
                # Partial files, or exact files we cannot attribute
                # to this plan, or content mismatch: a human must
                # look. Terminal in this journal; never auto-retry.
                self._record(plan, token, submitter, "outcome",
                             "unknown_escalated", attempt, now,
                             commits=None, pre_fp=pre_fp,
                             expected_after_fp=expected_after_fp)
                return self._result(
                    "unknown_escalated", plan,
                    ("manifest_state:" + mstate,),
                    commits_performed=None, recorded=True)
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))


class SimulatedRepo:
    """In-memory CAS transport. SIMULATION ONLY -- not GitHub.

    Faithfully models the contract a real adapter must provide:
    conditional_create is atomic under a lock, rejects on head
    mismatch or existing path (case-insensitive) writing nothing,
    and stamps the new head with parent + plan fingerprint.
    ``clock`` is set by tests so snapshots carry a controlled
    observed_at. Fault hooks are plain attributes tests may set:
    ``fail_mode`` in {None, "before_commit", "after_commit",
    "partial_then_fail", "lie_success"}.
    """

    def __init__(self, head, files=None, clock=None):
        if type(head) is not str or not HEAD_RE.fullmatch(head):
            raise ValueError("bad initial head")
        self._lock = threading.Lock()
        self._head = head
        self._parent = None
        self._head_plan_fp = None
        self._files = dict(files or {})
        self.clock = clock
        self.fail_mode = None
        self.commit_count = 0

    def snapshot(self):
        with self._lock:
            return {
                "head": self._head,
                "observed_at": self.clock,
                "files": {
                    p: {"size": len(c),
                        "sha256": hashlib.sha256(c).hexdigest()}
                    for p, c in self._files.items()},
                "head_parent": self._parent,
                "head_plan_fingerprint": self._head_plan_fp,
            }

    def conditional_create(self, expected_head, files,
                           plan_fingerprint):
        with self._lock:
            if self.fail_mode == "before_commit":
                raise AmbiguousTransportError("simulated pre-commit")
            if self._head != expected_head:
                raise CasRejected("head moved")
            existing = {p.lower() for p in self._files}
            if {p.lower() for p in files} & existing:
                raise CasRejected("path exists")
            if self.fail_mode == "lie_success":
                return "f" * 40  # claims success, writes nothing
            if self.fail_mode == "partial_then_fail":
                first = sorted(files)[0]
                self._files[first] = files[first]
                raise AmbiguousTransportError("simulated partial")
            self._files.update(files)
            digest = hashlib.sha256(
                (expected_head + plan_fingerprint).encode()).hexdigest()
            self._parent = expected_head
            self._head = digest[:40]
            self._head_plan_fp = plan_fingerprint
            self.commit_count += 1
            if self.fail_mode == "after_commit":
                raise AmbiguousTransportError("simulated post-commit")
            return self._head

    def external_commit(self, path, content):
        """Simulate another actor moving the head."""
        with self._lock:
            self._files[path] = content
            self._parent = self._head
            self._head = hashlib.sha256(
                (self._head + path).encode()).hexdigest()[:40]
            self._head_plan_fp = None
            return self._head
