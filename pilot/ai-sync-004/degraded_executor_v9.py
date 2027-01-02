"""ai-sync-004 integration v9: degraded-mode executor (no CAS).

v6 closed the gate-to-write race only under an atomic conditional
write API (``conditional_create(expected_head, ...)``). v7 found
GraphQL ``createCommitOnBranch`` + ``expectedHeadOid`` closest, and
the v8 throwaway-branch test showed the currently available GitHub
MCP route cannot specify ``expectedHeadOid`` at all: multi-file
single-commit works, conditional rejection does not. So today the
only writable route is unconditional (``push_files``-like).

v9 is the explicit degraded mode for that reality. It does NOT
close TOCTOU and must never be described as doing so. What it does:

1. Re-observe immediately before writing. After the v5 gate and
   after recording intent, take a SECOND fresh snapshot and require
   head == expected_head exactly, the whole file map identical to
   the gate snapshot, and every target path still absent. Any
   mismatch: zero writes, terminal outcome, new plan + new human
   approval required. This shrinks the race window to the interval
   between this re-observation and write completion; it does not
   eliminate it.
2. Write unconditionally (injected transport; simulation only in
   this package -- no real GitHub write exists here).
3. Verify after writing with a fresh snapshot: returned head,
   head != expected_head, parent == expected_head, plan-fingerprint
   attribution, manifest exact (path/size/SHA256), and the WHOLE
   file map equal to the only acceptable post-state (so extra
   files, missing files, and deletion/modification of unrelated
   files are all caught, not just manifest paths).
4. Any post-write mismatch, ambiguous transport failure, or
   unclassifiable state LATCHES fail-closed: the outcome is recorded
   as latched, no automatic retry and no automatic rollback happen
   (rollback would itself be an unconditional write racing whoever
   moved the head), and every further degraded execute on this
   journal is denied until a human clears that specific latch with
   a bound, expiring attestation verified strictly. The latched
   plan itself stays terminal even after clearing.
5. The residual TOCTOU window (re-observation -> write completion)
   is measured when a clock is injected and recorded in the journal
   outcome; the design doc defines it and the conditions for
   switching back to the v6 CAS executor
   (``assess_cas_readiness``). If a transport claims CAS support,
   this executor refuses to run degraded at all.

Reuse: manifest_v5 / conditional_write_v5 / ledger_v4 / anchor_v4
are imported unmodified (copied byte-identical, SHA256 in the ack).
executor_v6 is deliberately not imported: its journal kind, record
shape and CAS contract are incompatible with degraded outcomes, and
its helpers are private; the small snapshot/manifest helpers are
re-implemented here against the same strict rules rather than
reaching into v6 internals.

External premises (unchanged): approval token issuance/verifier,
clock, snapshot authenticity (a transport that lies consistently in
every snapshot cannot be caught from inside), journal+anchor stored
separately, keyless-chain limits from v4. Simulation proves the
protocol against a faithful unconditional-write model; it proves
nothing about GitHub.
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
_DETAIL_RE = re.compile(r"[a-z0-9_:.\-;]{0,240}")
_RECORD_KEYS = {
    "event_id", "idempotency_key", "kind", "phase", "status",
    "plan_fingerprint", "content_fingerprint",
    "manifest_fingerprint", "expected_head", "repo", "ref",
    "file_count", "total_bytes", "approval_token_id", "approver",
    "submitter", "attempt", "recorded_at", "new_head",
    "commits_performed", "pre_snapshot_fingerprint",
    "expected_after_fingerprint", "reobserved_head",
    "residual_window_ms", "latch_id", "detail",
}
_LATCHED = {"latched_post_verify_mismatch",
            "latched_transport_ambiguous", "unknown_escalated"}
_TERMINAL = {"committed_degraded", "committed_reconciled",
             "pre_write_head_moved", "pre_write_aborted",
             "not_committed_head_moved"} | _LATCHED
_OUTCOME_STATUSES = _TERMINAL | {"not_committed"}


class AmbiguousTransportError(Exception):
    """Unconditional write failed; may or may not have landed."""


@dataclass
class DegradedResult:
    status: str
    reasons: tuple = ()
    plan_fingerprint: object = None
    content_fingerprint: object = None
    new_head: object = None
    # 1 = one commit verified, 0 = provably none, None = unknown.
    commits_performed: object = 0
    recorded: bool = False
    latch_id: object = None
    residual_window_ms: object = None
    mode: str = "degraded_no_cas"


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
    return hashlib.sha256(json.dumps(
        files, sort_keys=True, separators=(",", ":"),
        ensure_ascii=True).encode("ascii")).hexdigest()


def _fresh(snap, now):
    observed = snap["observed_at"].astimezone(timezone.utc)
    return observed <= now + timedelta(seconds=60) \
        and now - observed <= timedelta(seconds=300)


def assess_cas_readiness(capabilities):
    """Decide degraded -> v6 CAS switch. Never raises.

    Returns ("use_v6_cas_executor", ()) only when every condition
    is proven with strict types; otherwise
    ("stay_degraded_or_stop", missing_tuple). Truthy non-bool
    values ("true", 1) never count as proof.
    """
    required_bool = (
        "supports_expected_head_oid",
        "atomic_reject_on_head_mismatch_proven",
        "multi_file_single_commit_proven",
        "attribution_trailer_supported",
        "human_reviewed_switch",
    )
    missing = []
    if type(capabilities) is not dict:
        return "stay_degraded_or_stop", ("capabilities_not_dict",)
    for key in required_bool:
        if capabilities.get(key) is not True:
            missing.append(key)
    evidence = capabilities.get("competition_test_evidence_head")
    if type(evidence) is not str or not HEAD_RE.fullmatch(evidence):
        missing.append("competition_test_evidence_head")
    if set(capabilities) - set(required_bool) \
            - {"competition_test_evidence_head"}:
        missing.append("unknown_capability_keys")
    if missing:
        return "stay_degraded_or_stop", tuple(missing)
    return "use_v6_cas_executor", ()


def _valid_record(data):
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
            or rec["kind"] != "conditional_write_degraded_v9":
        return False
    if type(rec["detail"]) is not str \
            or not _DETAIL_RE.fullmatch(rec["detail"]):
        return False
    window = rec["residual_window_ms"]
    if window is not None and (type(window) is not int or window < 0):
        return False
    reobserved = rec["reobserved_head"]
    if reobserved is not None and (type(reobserved) is not str
                                   or not HEAD_RE.fullmatch(reobserved)):
        return False
    if rec["phase"] == "intent":
        if rec["status"] != "intent_recorded" \
                or rec["new_head"] is not None \
                or rec["commits_performed"] != 0 \
                or rec["latch_id"] is not None:
            return False
    elif rec["phase"] == "outcome":
        if rec["status"] not in _OUTCOME_STATUSES:
            return False
        if rec["status"] in _LATCHED:
            if rec["latch_id"] != rec["event_id"] \
                    or rec["commits_performed"] is not None:
                return False
        elif rec["latch_id"] is not None:
            return False
        if rec["status"] in ("committed_degraded",
                             "committed_reconciled"):
            if type(rec["new_head"]) is not str \
                    or not HEAD_RE.fullmatch(rec["new_head"]) \
                    or rec["commits_performed"] != 1:
                return False
        elif rec["status"] not in _LATCHED \
                and rec["commits_performed"] != 0:
            return False
    elif rec["phase"] == "latch_clear":
        if rec["status"] != "latch_cleared_by_human" \
                or rec["commits_performed"] != 0 \
                or rec["new_head"] is not None \
                or type(rec["latch_id"]) is not str \
                or not rec["latch_id"] \
                or rec["approver"] == rec["submitter"] \
                or rec["detail"] != "decision:resume_degraded":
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
    """Strict replay: per-content legal sequence + global latch set.

    Sequences are validated for EVERY content in the journal, not
    just the target plan: intent n -> outcome n, attempts counting
    up, no intent after a terminal outcome, outcome token ==
    intent token, one plan fingerprint per content. A latched
    outcome opens a latch keyed by its event_id; only a later
    latch_clear naming that exact latch (same content, human !=
    submitter, attestation id never reused) closes it. Anything
    else is semantic corruption: deny, never append past it.
    """

    def __init__(self, entries, plan, token_id):
        self.intents = 0
        self.outcome = None
        self.committed_head = None
        self.token_spent_elsewhere = False
        self.open_intent = False
        self.open_intent_record = None
        self.open_latches = {}       # latch_id -> latched record
        self.open_intent_contents = set()
        self._clear_attestations = set()
        content_fp = plan["content_fingerprint"] if plan else None
        seq = {}  # content_fp -> [expect, attempt, intent_token,
        #                           terminal, plan_fingerprint]
        for entry in entries:
            if entry["type"] != "processed" \
                    or not _valid_record(entry["data"]):
                raise LedgerCorrupt("degraded journal semantic corrupt")
            rec = entry["data"]["record"]
            if rec["phase"] == "latch_clear":
                latched = self.open_latches.get(rec["latch_id"])
                if latched is None \
                        or latched["content_fingerprint"] \
                        != rec["content_fingerprint"] \
                        or rec["approval_token_id"] \
                        in self._clear_attestations:
                    raise LedgerCorrupt("latch clear corrupt")
                self._clear_attestations.add(rec["approval_token_id"])
                del self.open_latches[rec["latch_id"]]
                continue
            if token_id is not None \
                    and rec["approval_token_id"] == token_id \
                    and rec["content_fingerprint"] != content_fp:
                self.token_spent_elsewhere = True
            if rec["phase"] == "outcome" \
                    and rec["status"] in _LATCHED:
                self.open_latches[rec["latch_id"]] = rec
            state = seq.setdefault(
                rec["content_fingerprint"],
                ["intent", 0, None, False, rec["plan_fingerprint"]])
            if state[4] != rec["plan_fingerprint"] \
                    or state[3] or rec["phase"] != state[0]:
                raise LedgerCorrupt("journal sequence corrupt")
            if rec["phase"] == "intent":
                state[1] += 1
                if rec["attempt"] != state[1]:
                    raise LedgerCorrupt("journal attempt corrupt")
                state[2] = rec["approval_token_id"]
                state[0] = "outcome"
                self.open_intent_contents.add(
                    rec["content_fingerprint"])
            else:
                if rec["attempt"] != state[1] \
                        or rec["approval_token_id"] != state[2]:
                    raise LedgerCorrupt("journal outcome corrupt")
                state[0] = "intent"
                state[3] = rec["status"] in _TERMINAL
                self.open_intent_contents.discard(
                    rec["content_fingerprint"])
            if plan is None \
                    or rec["content_fingerprint"] != content_fp:
                continue
            if (rec["manifest_fingerprint"]
                    != plan["manifest_fingerprint"]
                    or rec["expected_head"] != plan["expected_head"]
                    or rec["repo"] != plan["repo"]
                    or rec["ref"] != plan["ref"]
                    or rec["file_count"] != plan["file_count"]
                    or rec["total_bytes"] != plan["total_bytes"]
                    or rec["idempotency_key"]
                    != plan["idempotency_key"]):
                raise LedgerCorrupt("journal record/plan mismatch")
            if rec["phase"] == "intent":
                self.intents = state[1]
                self.open_intent_record = rec
            else:
                self.outcome = rec
                if rec["status"] in ("committed_degraded",
                                     "committed_reconciled"):
                    self.committed_head = rec["new_head"]
                self.open_intent_record = None
        self.open_intent = content_fp in self.open_intent_contents


class DegradedExecutor:
    """Journal-first degraded executor over an unconditional transport.

    Transport contract: ``snapshot()`` as in v6, plus
    ``unconditional_create(files, plan_fingerprint) -> new_head``
    which creates all files in one commit on top of whatever the
    current head is (NO head condition -- that absence is the whole
    point of degraded mode) stamping parent + plan fingerprint.
    Any failure raises; the outcome is then latched UNKNOWN.
    ``supports_cas`` must be absent/False/None: a CAS-capable
    transport must go through the v6 executor instead.
    """

    def __init__(self, journal_path, anchor_path, journal_key=None,
                 anchor_key=None):
        if type(journal_path) is not str or not journal_path \
                or type(anchor_path) is not str or not anchor_path:
            raise ValueError("journal_path and anchor_path required")
        self._ledger = Ledger(journal_path, key=journal_key,
                              anchor_path=anchor_path,
                              anchor_key=anchor_key)
        # In-memory latch for failures that could not be journaled
        # (e.g. outcome append failed after a write). Restart loses
        # it; the open intent in the journal still blocks this
        # content, which is the documented residual limit.
        self._local_latch = False

    # -- journal helpers ------------------------------------------------
    def _record(self, plan, token_id, approver, submitter, phase,
                status, attempt, now, new_head=None, commits=0,
                pre_fp=None, expected_after_fp=None,
                reobserved_head=None, window_ms=None, latch_id=None,
                detail=""):
        event_id = "degraded-{}-{}-{}".format(
            plan["content_fingerprint"][:32], phase, attempt)
        if phase == "latch_clear":
            event_id = "degraded-clear-{}".format(token_id)
        record = {
            "event_id": event_id,
            "idempotency_key": plan["idempotency_key"],
            "kind": "conditional_write_degraded_v9",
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
            "approval_token_id": token_id,
            "approver": approver,
            "submitter": submitter,
            "attempt": attempt,
            "recorded_at": _fmt_ts(now),
            "new_head": new_head,
            "commits_performed": commits,
            "pre_snapshot_fingerprint": pre_fp,
            "expected_after_fingerprint": expected_after_fp,
            "reobserved_head": reobserved_head,
            "residual_window_ms": window_ms,
            "latch_id": latch_id if latch_id is not None else (
                event_id if status in _LATCHED else None),
            "detail": detail[:240],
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
        return DegradedResult(status, tuple(reasons),
                              plan["plan_fingerprint"],
                              plan["content_fingerprint"], **kw)

    @staticmethod
    def _clock_reading(clock):
        if clock is None:
            return None
        try:
            value = clock()
        except Exception:
            return None
        if not isinstance(value, datetime) or value.tzinfo is None:
            return None
        return value.astimezone(timezone.utc)

    # -- execution --------------------------------------------------------
    def execute(self, plan, files, *, transport, approval_token,
                approval_verifier, submitter, now, clock=None):
        try:
            return self._execute(plan, files, transport,
                                 approval_token, approval_verifier,
                                 submitter, now, clock)
        except Exception:
            pfp = plan.get("plan_fingerprint") \
                if type(plan) is dict else None
            cfp = plan.get("content_fingerprint") \
                if type(plan) is dict else None
            return DegradedResult(
                "denied", ("executor_internal_error",),
                pfp if type(pfp) is str else None,
                cfp if type(cfp) is str else None)

    def _execute(self, plan, files, transport, token, verifier,
                 submitter, now, clock):
        if not isinstance(now, datetime) or now.tzinfo is None:
            return DegradedResult("denied", ("bad_clock",))
        now = now.astimezone(timezone.utc)
        snap_files = _snapshot_files(files)
        if snap_files is None:
            return DegradedResult("denied", ("bad_files",))
        plan, errors = _rebuild_plan(copy.deepcopy(plan), snap_files)
        if errors:
            return DegradedResult("denied", tuple(errors))
        if type(token) is not dict \
                or not _valid_label(token.get("token_id")) \
                or not _valid_label(token.get("approver")) \
                or not _valid_label(submitter):
            return self._result("denied", plan, ("bad_approval",))
        if transport is None \
                or not callable(getattr(transport, "snapshot", None)) \
                or not callable(getattr(
                    transport, "unconditional_create", None)):
            return self._result("denied", plan, ("bad_transport",))
        if getattr(transport, "supports_cas", False) \
                not in (False, None):
            # CAS exists: degraded mode is no longer acceptable.
            return self._result("denied", plan,
                                ("cas_available_use_v6_executor",))
        try:
            with self._ledger.transaction():
                state = self._state_locked(plan, token["token_id"])
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))
        if state.committed_head is not None:
            return self._result(
                "already_committed", plan,
                ("content_already_committed",),
                new_head=state.committed_head, commits_performed=0)
        if state.token_spent_elsewhere:
            return self._result("denied", plan,
                                ("approval_token_reuse",))
        if state.outcome is not None \
                and state.outcome["status"] in _TERMINAL:
            return self._result(
                "denied", plan,
                ("terminal_outcome:" + state.outcome["status"],),
                latch_id=state.outcome.get("latch_id"))
        if state.open_intent:
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("intent_without_outcome",), commits_performed=None)
        if state.open_latches:
            return self._result(
                "denied", plan,
                ("latched_human_decision_required",),
                latch_id=sorted(state.open_latches)[0])
        if self._local_latch:
            # A local latch from an unjournaled failure clears only
            # when the journal proves nothing is latched or open;
            # a latch cleared by another instance satisfies this.
            if state.open_intent_contents:
                return self._result(
                    "denied", plan,
                    ("latched_human_decision_required",))
            self._local_latch = False
        if state.intents >= MAX_ATTEMPTS:
            return self._result("denied", plan,
                                ("attempts_exhausted",))

        # Gate snapshot + v5 gate. Denial records nothing.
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
        pre_fp = _files_fingerprint(snap["files"])
        expected_after = dict(snap["files"])
        for entry in plan["manifest"]:
            expected_after[entry["path"]] = {
                "size": entry["size"], "sha256": entry["sha256"]}
        expected_after_fp = _files_fingerprint(expected_after)

        # Claim intent under the journal lock, re-checking latch and
        # sequence there so concurrent executors cannot both write.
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
                if state.open_latches or self._local_latch:
                    return self._result(
                        "denied", plan,
                        ("latched_human_decision_required",),
                        latch_id=sorted(state.open_latches)[0]
                        if state.open_latches else None)
                if state.intents >= MAX_ATTEMPTS:
                    return self._result(
                        "denied", plan, ("attempts_exhausted",))
                attempt = state.intents + 1
                self._record(plan, token["token_id"],
                             token["approver"], submitter, "intent",
                             "intent_recorded", attempt, now,
                             pre_fp=pre_fp,
                             expected_after_fp=expected_after_fp)
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))

        # (1) Immediate pre-write re-observation. This is the last
        # check degraded mode gets; the window after it is residual.
        try:
            reobs = transport.snapshot()
        except Exception:
            reobs = None
        reobs_at = self._clock_reading(clock)
        if not _valid_snapshot(reobs) or not _fresh(reobs, now):
            return self._finish(
                plan, token, submitter, attempt, now,
                "pre_write_aborted", commits=0, status="denied",
                reasons=("pre_write_observation_failed",),
                pre_fp=pre_fp, expected_after_fp=expected_after_fp,
                detail="pre_write_observation_failed")
        if reobs["head"] != plan["expected_head"] \
                or _files_fingerprint(reobs["files"]) != pre_fp \
                or _manifest_state(plan, reobs) != "absent":
            # Head moved (or state changed) before we wrote: zero
            # writes by us, no latch, but this plan is dead.
            return self._finish(
                plan, token, submitter, attempt, now,
                "pre_write_head_moved", commits=0, status="denied",
                reasons=("pre_write_head_moved_new_plan_required",),
                pre_fp=pre_fp, expected_after_fp=expected_after_fp,
                reobserved_head=reobs["head"],
                detail="head_moved_before_write")

        # (2) Unconditional write. No head condition exists to give.
        write_error = None
        new_head = None
        try:
            new_head = transport.unconditional_create(
                dict(snap_files), plan["plan_fingerprint"])
        except Exception as exc:  # may or may not have landed
            write_error = exc
        returned_at = self._clock_reading(clock)
        window_ms = None
        if reobs_at is not None and returned_at is not None \
                and returned_at >= reobs_at:
            window_ms = int((returned_at - reobs_at)
                            .total_seconds() * 1000)
        if write_error is not None:
            return self._latch(
                plan, token, submitter, attempt, now,
                "latched_transport_ambiguous",
                ("transport_ambiguous_no_retry_no_rollback",),
                pre_fp=pre_fp, expected_after_fp=expected_after_fp,
                reobserved_head=reobs["head"], window_ms=window_ms,
                detail="transport_exception:"
                       + type(write_error).__name__.lower())
        if type(new_head) is not str \
                or not HEAD_RE.fullmatch(new_head) \
                or new_head == plan["expected_head"]:
            return self._latch(
                plan, token, submitter, attempt, now,
                "latched_post_verify_mismatch",
                ("bad_new_head_from_transport",),
                pre_fp=pre_fp, expected_after_fp=expected_after_fp,
                reobserved_head=reobs["head"], window_ms=window_ms,
                detail="bad_new_head")

        # (3) Post-write verification against the whole state.
        try:
            after = transport.snapshot()
        except Exception:
            after = None
        problems = []
        if not _valid_snapshot(after) or not _fresh(after, now):
            problems.append("post_snapshot_bad_or_stale")
        else:
            if after["head"] != new_head:
                problems.append("post_head_mismatch")
            if after["head_parent"] != plan["expected_head"]:
                problems.append("post_parent_mismatch")
            if after["head_plan_fingerprint"] \
                    != plan["plan_fingerprint"]:
                problems.append("post_attribution_mismatch")
            mstate = _manifest_state(plan, after)
            if mstate != "exact":
                problems.append("manifest_state:" + mstate)
            if _files_fingerprint(after["files"]) \
                    != expected_after_fp:
                problems.append("whole_map_mismatch")
        if problems:
            return self._latch(
                plan, token, submitter, attempt, now,
                "latched_post_verify_mismatch", tuple(problems),
                pre_fp=pre_fp, expected_after_fp=expected_after_fp,
                reobserved_head=reobs["head"], window_ms=window_ms,
                new_head=new_head,
                detail=",".join(problems).replace(",", ";"))
        return self._finish(
            plan, token, submitter, attempt, now,
            "committed_degraded", commits=1,
            status="committed_degraded",
            reasons=("degraded_no_cas_residual_window_accepted",),
            new_head=new_head, pre_fp=pre_fp,
            expected_after_fp=expected_after_fp,
            reobserved_head=reobs["head"], window_ms=window_ms,
            detail="post_verify_exact")

    def _finish(self, plan, token, submitter, attempt, now,
                outcome_status, *, commits, status, reasons=(),
                new_head=None, pre_fp=None, expected_after_fp=None,
                reobserved_head=None, window_ms=None, detail=""):
        try:
            with self._ledger.transaction():
                record = self._record(
                    plan, token["token_id"], token["approver"],
                    submitter, "outcome", outcome_status, attempt,
                    now, new_head=new_head, commits=commits,
                    pre_fp=pre_fp,
                    expected_after_fp=expected_after_fp,
                    reobserved_head=reobserved_head,
                    window_ms=window_ms, detail=detail)
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            if commits != 0:
                self._local_latch = True
            return self._result(
                "unknown_requires_reconciliation", plan,
                ("outcome_journal_failure:" + type(exc).__name__,),
                new_head=new_head, commits_performed=None,
                recorded=True, residual_window_ms=window_ms)
        return self._result(status, plan, reasons, new_head=new_head,
                            commits_performed=commits, recorded=True,
                            latch_id=record["latch_id"],
                            residual_window_ms=window_ms)

    def _latch(self, plan, token, submitter, attempt, now,
               outcome_status, reasons, *, pre_fp,
               expected_after_fp, reobserved_head, window_ms,
               detail, new_head=None):
        """Record a latched outcome; never retry, never roll back."""
        self._local_latch = True
        result = self._finish(
            plan, token, submitter, attempt, now, outcome_status,
            commits=None, status="latched",
            reasons=tuple(reasons)
            + ("latched_human_decision_required",),
            new_head=new_head, pre_fp=pre_fp,
            expected_after_fp=expected_after_fp,
            reobserved_head=reobserved_head, window_ms=window_ms,
            detail=detail)
        if result.status == "latched" and result.latch_id is None:
            result.latch_id = "degraded-{}-outcome-{}".format(
                plan["content_fingerprint"][:32], attempt)
        return result

    # -- reconciliation ---------------------------------------------------
    def reconcile(self, plan, files, *, transport, approval_token,
                  submitter, now):
        """Resolve an open intent from a fresh snapshot only.

        Same classification discipline as v6, except every
        unclassifiable state latches (unknown_escalated) instead of
        merely terminating, because in degraded mode an unexplained
        state may include a race we lost. Never writes.
        """
        try:
            return self._reconcile(plan, files, transport,
                                   approval_token, submitter, now)
        except Exception:
            return DegradedResult("denied",
                                  ("executor_internal_error",))

    def _reconcile(self, plan, files, transport, token, submitter,
                   now):
        if not isinstance(now, datetime) or now.tzinfo is None:
            return DegradedResult("denied", ("bad_clock",))
        now = now.astimezone(timezone.utc)
        snap_files = _snapshot_files(files)
        if snap_files is None:
            return DegradedResult("denied", ("bad_files",))
        plan, errors = _rebuild_plan(copy.deepcopy(plan), snap_files)
        if errors:
            return DegradedResult("denied", tuple(errors))
        if type(token) is not dict \
                or not _valid_label(token.get("token_id")) \
                or not _valid_label(token.get("approver")) \
                or not _valid_label(submitter) \
                or transport is None \
                or not callable(getattr(transport, "snapshot", None)):
            return self._result("denied", plan, ("bad_approval",))
        try:
            with self._ledger.transaction():
                state = self._state_locked(plan, token["token_id"])
                if state.committed_head is not None:
                    return self._result(
                        "already_committed", plan,
                        ("content_already_committed",),
                        new_head=state.committed_head)
                if not state.open_intent:
                    return self._result("denied", plan,
                                        ("no_open_intent",))
                intent = state.open_intent_record
                if token["token_id"] != intent["approval_token_id"] \
                        or token["approver"] != intent["approver"]:
                    return self._result(
                        "denied", plan, ("reconcile_token_mismatch",))
                other_latches = {
                    k: v for k, v in state.open_latches.items()
                    if v["content_fingerprint"]
                    != plan["content_fingerprint"]}
                if other_latches or (self._local_latch and (
                        state.open_intent_contents
                        - {plan["content_fingerprint"]})):
                    return self._result(
                        "denied", plan,
                        ("latched_human_decision_required",),
                        latch_id=sorted(other_latches)[0]
                        if other_latches else None)
                attempt = state.intents
                pre_fp = intent["pre_snapshot_fingerprint"]
                expected_after_fp = \
                    intent["expected_after_fingerprint"]
                try:
                    snap = transport.snapshot()
                except Exception:
                    snap = None
                if not _valid_snapshot(snap) or not _fresh(snap, now):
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
                    self._record(
                        plan, token["token_id"], token["approver"],
                        submitter, "outcome", "committed_reconciled",
                        attempt, now, new_head=snap["head"], commits=1,
                        pre_fp=pre_fp,
                        expected_after_fp=expected_after_fp,
                        detail="reconcile_exact")
                    return self._result(
                        "committed_reconciled", plan,
                        new_head=snap["head"], commits_performed=1,
                        recorded=True)
                if mstate == "absent" \
                        and snap["head"] == plan["expected_head"] \
                        and _files_fingerprint(snap["files"]) == pre_fp:
                    self._record(
                        plan, token["token_id"], token["approver"],
                        submitter, "outcome", "not_committed",
                        attempt, now, commits=0, pre_fp=pre_fp,
                        expected_after_fp=expected_after_fp,
                        detail="reconcile_absent_head_unchanged")
                    return self._result(
                        "not_committed", plan,
                        ("head_unchanged_no_files",),
                        commits_performed=0, recorded=True)
                if mstate == "absent":
                    self._record(
                        plan, token["token_id"], token["approver"],
                        submitter, "outcome",
                        "not_committed_head_moved", attempt, now,
                        commits=0, pre_fp=pre_fp,
                        expected_after_fp=expected_after_fp,
                        detail="reconcile_absent_head_moved")
                    return self._result(
                        "not_committed_head_moved", plan,
                        ("head_moved_no_files_new_plan_required",),
                        commits_performed=0, recorded=True)
                self._local_latch = True
                record = self._record(
                    plan, token["token_id"], token["approver"],
                    submitter, "outcome", "unknown_escalated",
                    attempt, now, commits=None, pre_fp=pre_fp,
                    expected_after_fp=expected_after_fp,
                    detail="manifest_state:" + mstate)
                return self._result(
                    "latched", plan,
                    ("manifest_state:" + mstate,
                     "latched_human_decision_required"),
                    commits_performed=None, recorded=True,
                    latch_id=record["latch_id"])
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return self._result(
                "denied", plan,
                ("journal_failure:" + type(exc).__name__,))

    # -- human latch clearing ---------------------------------------------
    def clear_latch(self, latch_id, attestation, *, verifier,
                    submitter, now):
        """Clear one specific latch on bound human attestation.

        The attestation must name the exact latch_id and content,
        carry decision "resume_degraded", be unexpired and freshly
        issued, come from a human who is neither the latched
        submitter nor the clearing submitter, use an attestation id
        never used before (as attestation or approval token), and
        pass ``verifier(attestation) is True`` strictly. Clearing
        re-enables FUTURE degraded writes only; the latched plan
        stays terminal and nothing is retried or rolled back here.
        """
        try:
            return self._clear_latch(latch_id, attestation, verifier,
                                     submitter, now)
        except Exception:
            return DegradedResult("denied",
                                  ("executor_internal_error",))

    def _clear_latch(self, latch_id, attestation, verifier,
                     submitter, now):
        if not isinstance(now, datetime) or now.tzinfo is None \
                or type(latch_id) is not str or not latch_id \
                or type(attestation) is not dict \
                or not _valid_label(submitter) \
                or not callable(verifier):
            return DegradedResult("denied", ("bad_attestation",))
        now = now.astimezone(timezone.utc)
        att_id = attestation.get("attestation_id")
        human = attestation.get("human")
        issued = _parse_ts(attestation.get("issued_at"))
        expires = _parse_ts(attestation.get("expires_at"))
        if set(attestation) != {"attestation_id", "latch_id",
                                "content_fingerprint", "human",
                                "decision", "issued_at",
                                "expires_at"} \
                or not _valid_label(att_id) \
                or not _valid_label(human) \
                or attestation.get("latch_id") != latch_id \
                or attestation.get("decision") != "resume_degraded" \
                or type(attestation.get("content_fingerprint")) \
                is not str \
                or not SHA256_RE.fullmatch(
                    attestation["content_fingerprint"]) \
                or issued is None or expires is None \
                or issued > now + timedelta(seconds=60) \
                or expires <= now \
                or expires - issued > timedelta(hours=24) \
                or human == submitter:
            return DegradedResult("denied", ("bad_attestation",))
        try:
            verified = verifier(copy.deepcopy(attestation))
        except Exception:
            verified = None
        if verified is not True:
            return DegradedResult("denied",
                                  ("attestation_not_verified",))
        try:
            with self._ledger.transaction():
                entries = self._ledger.entries()
                state = _JournalState(entries, None, None)
                latched = state.open_latches.get(latch_id)
                if latched is None:
                    return DegradedResult(
                        "denied", ("latch_not_open",),
                        latch_id=latch_id)
                if latched["content_fingerprint"] \
                        != attestation["content_fingerprint"] \
                        or human == latched["submitter"]:
                    return DegradedResult(
                        "denied", ("attestation_binding_mismatch",),
                        latch_id=latch_id)
                for entry in entries:
                    rec = entry["data"]["record"]
                    if rec["approval_token_id"] == att_id:
                        return DegradedResult(
                            "denied", ("attestation_id_reuse",),
                            latch_id=latch_id)
                plan_like = {
                    "content_fingerprint":
                        latched["content_fingerprint"],
                    "plan_fingerprint": latched["plan_fingerprint"],
                    "manifest_fingerprint":
                        latched["manifest_fingerprint"],
                    "expected_head": latched["expected_head"],
                    "repo": latched["repo"], "ref": latched["ref"],
                    "file_count": latched["file_count"],
                    "total_bytes": latched["total_bytes"],
                    "idempotency_key": latched["idempotency_key"],
                }
                self._record(
                    plan_like, att_id, human, submitter,
                    "latch_clear", "latch_cleared_by_human",
                    latched["attempt"], now, commits=0,
                    pre_fp=latched["pre_snapshot_fingerprint"],
                    expected_after_fp=latched[
                        "expected_after_fingerprint"],
                    latch_id=latch_id,
                    detail="decision:resume_degraded")
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return DegradedResult(
                "denied",
                ("journal_failure:" + type(exc).__name__,),
                latch_id=latch_id)
        self._local_latch = False
        return DegradedResult(
            "latch_cleared", ("future_degraded_writes_reenabled",),
            plan_like["plan_fingerprint"],
            plan_like["content_fingerprint"], commits_performed=0,
            recorded=True, latch_id=latch_id)


class SimulatedDegradedRepo:
    """In-memory UNCONDITIONAL transport. SIMULATION ONLY.

    Models the push_files-like route: ``unconditional_create``
    commits on top of whatever head is current, with no head
    condition to reject on. ``race_hook`` (callable taking this
    repo) runs inside create before applying, simulating another
    actor landing in the residual window. ``fail_mode`` in
    {None, "before_commit_raise", "after_commit_raise",
    "partial_then_raise", "extra_file", "delete_other",
    "modify_other", "missing_file", "lie_success",
    "no_attribution", "wrong_parent"}.
    """

    supports_cas = False

    def __init__(self, head, files=None, clock=None):
        if type(head) is not str or not HEAD_RE.fullmatch(head):
            raise ValueError("bad initial head")
        self._lock = threading.RLock()
        self._head = head
        self._parent = None
        self._head_plan_fp = None
        self._files = dict(files or {})
        self.clock = clock
        self.fail_mode = None
        self.race_hook = None
        self.commit_count = 0
        self.create_calls = 0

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

    def _advance(self, plan_fingerprint):
        self._parent = self._head
        digest = hashlib.sha256(
            (self._head + str(plan_fingerprint)
             + str(self.commit_count)).encode()).hexdigest()
        self._head = digest[:40]
        self._head_plan_fp = plan_fingerprint
        self.commit_count += 1
        return self._head

    def unconditional_create(self, files, plan_fingerprint):
        with self._lock:
            self.create_calls += 1
            if self.race_hook is not None:
                hook, self.race_hook = self.race_hook, None
                hook(self)
            if self.fail_mode == "before_commit_raise":
                raise AmbiguousTransportError("simulated pre-commit")
            if self.fail_mode == "lie_success":
                return "f" * 40
            if self.fail_mode == "partial_then_raise":
                first = sorted(files)[0]
                self._files[first] = files[first]
                self._advance(plan_fingerprint)
                raise AmbiguousTransportError("simulated partial")
            if self.fail_mode == "missing_file":
                first = sorted(files)[0]
                self._files[first] = files[first]
            else:
                self._files.update(files)
            if self.fail_mode == "extra_file":
                self._files["pilot/ai-sync-004/extra.txt"] = b"extra\n"
            if self.fail_mode == "delete_other":
                for path in sorted(self._files):
                    if path not in files:
                        del self._files[path]
                        break
            if self.fail_mode == "modify_other":
                for path in sorted(self._files):
                    if path not in files:
                        self._files[path] = b"tampered\n"
                        break
            new_head = self._advance(plan_fingerprint)
            if self.fail_mode == "no_attribution":
                self._head_plan_fp = None
            if self.fail_mode == "wrong_parent":
                self._parent = "b" * 40
            if self.fail_mode == "after_commit_raise":
                raise AmbiguousTransportError("simulated post-commit")
            return new_head

    def external_commit(self, path, content):
        """Simulate another actor moving the head."""
        with self._lock:
            self._files[path] = content
            self._parent = self._head
            self._head = hashlib.sha256(
                (self._head + path
                 + str(self.commit_count)).encode()).hexdigest()[:40]
            self._head_plan_fp = None
            self.commit_count += 1
            return self._head
