"""P3 validator v5 rev2 (repair round 1; pure functions, stdlib only).

Role semantics (blanket actor alternation from rev1 is REJECTED):
- "requested": the requester (actor) assigns the owner; recipient=owner,
  reviewer=None, repair_round=0 (root round is always zero).
- "claimed": actor=owner (the assigned owner claims), recipient=requester
  (notification), expires_at required. Owner is unchanged for the task.
- "submitted": actor=owner, the SAME authenticated owner who claimed;
  recipient=requester; manifest required and bound to actual supplied
  bytes; claim expiry enforced at submission (event timestamp AND the
  trusted clock must both be before the claim's expires_at).
- "reviewing": actor=reviewer, an independent reviewer (reviewer != owner
  and != submitted_by); recipient=owner.
- "changes_requested" / "human_approval_pending": actor=the same reviewer
  who reviewed; recipient=owner in both cases. The reviewer
  issues exactly one of these. Self-review/self-approval is rejected.
  Human final approval stays external and exact-hash-bound:
  human_approval_pending is terminal and carries the submitted artifact
  hash; no event here can represent human approval.

Trusted context is REQUIRED and fail-closed: validate_event(e, context)
where context is a dict with exactly the keys authenticated_actor,
parent, now, seen_event_ids, seen_idempotency_keys, submitted_by,
artifact_files, permitted_paths. Absent/malformed context (no trusted
actor, no parent record for a non-root, no timezone-aware clock, no
idempotency/id sets) is an error, never a pass. For "submitted",
artifact_files must be {path: exact bytes} and permitted_paths the exact
set of permitted changed paths; the manifest must match the supplied
bytes file-for-file (path, length, SHA-256) and stay within the permitted
paths. For other states both must be None. submitted_by must be the
owner for reviewing/changes_requested/human_approval_pending and None
before submission.

State-specific fields: expires_at only on "claimed", manifest only on
"submitted", reviewer only from "reviewing" on. Same task_id and
base_commit across the chain; parent_fingerprint binds the trusted
parent record; schema_version is exact int 5 (rev4/other versions are
rejected, never silently downgraded; rev1-format records lacking the
owner/reviewer fields are likewise rejected). Duplicate event_id /
idempotency_key (against the trusted seen sets and the parent) rejected.
Max three repair rounds; round increments only on changes_requested.

Actor labels are claims; authentication is the caller's trusted context.
No autonomous writes. validate_event never raises.
"""
import hashlib
import json
import re
from datetime import datetime, timedelta

SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
TRANSITIONS = {
    "requested": {"claimed"},
    "claimed": {"submitted"},
    "submitted": {"reviewing"},
    "reviewing": {"changes_requested", "human_approval_pending"},
    "changes_requested": {"claimed"},
    "human_approval_pending": set(),
}
REQUIRED = ("event_id", "parent_event_id", "parent_fingerprint", "task_id",
            "actor", "recipient", "owner", "reviewer", "artifact_sha256",
            "base_commit", "timestamp", "schema_version",
            "idempotency_key", "state", "repair_round", "manifest",
            "expires_at")
CONTEXT_KEYS = {"authenticated_actor", "parent", "now", "seen_event_ids",
                "seen_idempotency_keys", "submitted_by", "artifact_files",
                "permitted_paths"}
RESERVED_ACTORS = {"human", "system", "admin"}
MAX_REPAIR_ROUNDS = 3
MAX_MANIFEST_FILES = 1000
MAX_CLAIM_TTL = timedelta(days=7)
MAX_CLOCK_SKEW = timedelta(seconds=60)


def _parse_ts(v):
    if not isinstance(v, str):
        return None
    try:
        ts = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        return None
    return ts if ts.tzinfo is not None else None


def _is_label(v):
    return (isinstance(v, str) and 0 < len(v) <= 128
            and v == v.strip() and all(32 < ord(c) < 127 for c in v)
            and v.lower() not in RESERVED_ACTORS)


def can_transition(a, b):
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return b in TRANSITIONS.get(a, set())


def canonical_bytes(obj):
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except Exception:
        return None


def fingerprint(record):
    raw = canonical_bytes(record)
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def parse_event_json(text):
    """Parse JSON rejecting duplicate keys / non-finite numbers."""
    def no_dupes(pairs):
        obj = {}
        for k, v in pairs:
            if k in obj:
                raise ValueError("duplicate_key")
            obj[k] = v
        return obj

    def no_constant(_v):
        raise ValueError("non_finite_number")

    def finite_float(s):
        v = float(s)
        if v != v or v in (float("inf"), float("-inf")):
            raise ValueError("non_finite_number")  # e.g. 1e999 overflow
        return v

    try:
        if not isinstance(text, (str, bytes)):
            return None
        return json.loads(text, object_pairs_hook=no_dupes,
                          parse_constant=no_constant,
                          parse_float=finite_float)
    except Exception:
        return None


def _valid_path(p):
    if not isinstance(p, str) or not (0 < len(p) <= 512):
        return False
    if p.startswith("/") or p.endswith("/") or "\\" in p or "\x00" in p:
        return False
    if not all(32 < ord(c) < 127 for c in p):  # ASCII only: no homoglyphs
        return False
    return all(seg not in ("", ".", "..") for seg in p.split("/"))


def _validate_manifest(manifest, artifact_files, permitted_paths, errs):
    """Return canonical manifest hash or None; append errors."""
    if not isinstance(manifest, list) or not manifest \
            or len(manifest) > MAX_MANIFEST_FILES:
        errs.append("bad_manifest")
        return None
    paths = []
    for entry in manifest:
        if not isinstance(entry, dict) \
                or set(entry) != {"path", "length", "sha256"}:
            errs.append("bad_manifest_entry")
            return None
        if not _valid_path(entry["path"]):
            errs.append("bad_manifest_path")
            return None
        if type(entry["length"]) is not int or entry["length"] < 0:
            errs.append("bad_manifest_length")
            return None
        if not (isinstance(entry["sha256"], str)
                and SHA256_RE.fullmatch(entry["sha256"])):
            errs.append("bad_manifest_sha256")
            return None
        paths.append(entry["path"])
    if len(set(paths)) != len(paths):
        errs.append("duplicate_manifest_path")
        return None
    if paths != sorted(paths):
        errs.append("manifest_not_canonical_order")
        return None
    # Exact binding to the actual supplied bytes.
    if not isinstance(artifact_files, dict):
        errs.append("artifact_bytes_context_required")
        return None
    if set(artifact_files) != set(paths):
        errs.append("manifest_bytes_file_set_mismatch")
        return None
    for entry in manifest:
        data = artifact_files[entry["path"]]
        if type(data) is not bytes:
            errs.append("artifact_bytes_not_bytes")
            return None
        if len(data) != entry["length"] \
                or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            errs.append("manifest_bytes_mismatch")
            return None
    # Permitted changed paths: exact set from trusted context.
    if type(permitted_paths) not in (set, frozenset) \
            or not all(_valid_path(p) for p in permitted_paths):
        errs.append("permitted_paths_context_required")
        return None
    if not set(paths).issubset(permitted_paths):
        errs.append("manifest_path_not_permitted")
        return None
    return fingerprint(manifest)


def _check_context(context, errs):
    """Return context dict or None. Fail closed on anything absent."""
    if not isinstance(context, dict) or set(context) != CONTEXT_KEYS:
        errs.append("trusted_context_required")
        return None
    if not _is_label(context["authenticated_actor"]):
        errs.append("trusted_actor_context_required")
    now = context["now"]
    if not isinstance(now, datetime) or now.tzinfo is None:
        errs.append("trusted_clock_context_required")
    for key in ("seen_event_ids", "seen_idempotency_keys"):
        seen = context[key]
        if type(seen) not in (set, frozenset) \
                or not all(isinstance(x, str) for x in seen):
            errs.append(f"trusted_{key}_context_required")
    return context


def validate_event(e, context=None):
    """Return a list of error strings; [] means valid. Never raises."""
    try:
        return _validate(e, context)
    except Exception:
        return ["validator_internal_error"]


def _validate(e, context):
    errs = []
    if not isinstance(e, dict):
        return ["not_dict"]
    ctx = _check_context(context, errs)
    if ctx is None:
        return errs
    for k in REQUIRED:
        if k not in e:
            errs.append(f"missing_{k}")
    for k in e:
        if k not in REQUIRED:
            errs.append(f"unknown_field_{k}" if isinstance(k, str)
                        else "unknown_field")
    for k in ("event_id", "task_id", "idempotency_key"):
        if k in e and not _is_label(e[k]):
            errs.append(f"bad_{k}")
    for k in ("actor", "recipient", "owner"):
        if k in e and not _is_label(e[k]):
            errs.append(f"bad_{k}")
    if e.get("reviewer") is not None and not _is_label(e.get("reviewer")):
        errs.append("bad_reviewer")
    # Authenticated actor must be the event actor (no impersonation).
    if e.get("actor") != ctx["authenticated_actor"]:
        errs.append("actor_not_authenticated_actor")
    # Duplicate IDs / idempotency keys against trusted seen sets.
    if _is_label(e.get("event_id")) \
            and e["event_id"] in ctx["seen_event_ids"]:
        errs.append("duplicate_event_id")
    if _is_label(e.get("idempotency_key")) \
            and e["idempotency_key"] in ctx["seen_idempotency_keys"]:
        errs.append("duplicate_idempotency_key")
    if not (isinstance(e.get("artifact_sha256"), str)
            and SHA256_RE.fullmatch(e["artifact_sha256"])):
        errs.append("bad_artifact_sha256")
    if not (isinstance(e.get("base_commit"), str)
            and SHA_RE.fullmatch(e["base_commit"])):
        errs.append("bad_base_commit")
    if type(e.get("schema_version")) is not int \
            or e.get("schema_version") != 5:
        errs.append("bad_schema_version_no_downgrade")
    rr = e.get("repair_round")
    if type(rr) is not int or rr < 0 or rr > MAX_REPAIR_ROUNDS:
        errs.append("bad_repair_round")
    ts = _parse_ts(e.get("timestamp"))
    if ts is None:
        errs.append("bad_timestamp")
    now = ctx["now"] if isinstance(ctx["now"], datetime) \
        and ctx["now"].tzinfo is not None else None
    if ts is not None and now is not None and ts > now + MAX_CLOCK_SKEW:
        errs.append("timestamp_in_future")
    state = e.get("state")
    if not isinstance(state, str) or state not in TRANSITIONS:
        errs.append("bad_state")
        state = None
    # State-specific fields.
    exp = None
    if state == "claimed":
        exp = _parse_ts(e.get("expires_at"))
        if exp is None:
            errs.append("claim_expiry_required")
        elif ts is not None and not (ts < exp <= ts + MAX_CLAIM_TTL):
            errs.append("bad_claim_expiry_window")
        elif now is not None and exp <= now:
            errs.append("claim_already_expired")
    elif "expires_at" in e and e.get("expires_at") is not None:
        errs.append("expires_at_only_on_claim")
    if state in ("reviewing", "changes_requested",
                 "human_approval_pending"):
        if not _is_label(e.get("reviewer")):
            errs.append("reviewer_required")
    elif "reviewer" in e and e.get("reviewer") is not None:
        errs.append("reviewer_only_from_reviewing")
    # submitted_by context is state-specific too.
    if state in ("reviewing", "changes_requested",
                 "human_approval_pending"):
        if ctx["submitted_by"] != e.get("owner"):
            errs.append("submitted_by_context_mismatch")
        if e.get("actor") == ctx["submitted_by"] \
                or e.get("reviewer") == e.get("owner"):
            errs.append("self_review_forbidden")
    elif ctx["submitted_by"] is not None:
        errs.append("submitted_by_context_must_be_null_before_review")
    # Manifest / bytes / permitted paths: exactly at submission.
    if state == "submitted":
        manifest_hash = _validate_manifest(
            e.get("manifest"), ctx["artifact_files"],
            ctx["permitted_paths"], errs)
        if manifest_hash is not None \
                and manifest_hash != e.get("artifact_sha256"):
            errs.append("artifact_not_manifest_hash")
    else:
        if "manifest" in e and e.get("manifest") is not None:
            errs.append("manifest_only_at_submission")
        if ctx["artifact_files"] is not None \
                or ctx["permitted_paths"] is not None:
            errs.append("artifact_context_only_at_submission")

    parent_id = e.get("parent_event_id")
    parent = ctx["parent"]
    if parent_id is None:
        # Root: requester assigns owner, round zero.
        if state is not None and state != "requested":
            errs.append("root_must_be_requested")
        if parent is not None:
            errs.append("root_with_parent_record")
        if e.get("parent_fingerprint") is not None:
            errs.append("root_parent_fingerprint_must_be_null")
        if type(rr) is int and rr != 0:
            errs.append("root_repair_round_must_be_zero")
        if e.get("recipient") != e.get("owner"):
            errs.append("request_recipient_must_be_assigned_owner")
        if e.get("actor") == e.get("owner"):
            errs.append("requester_must_not_assign_self_as_owner")
        return errs
    if not _is_label(parent_id):
        errs.append("bad_parent_event_id")
        return errs
    if parent_id == e.get("event_id"):
        errs.append("self_parent")
    pf = e.get("parent_fingerprint")
    if not (isinstance(pf, str) and SHA256_RE.fullmatch(pf)):
        errs.append("parent_fingerprint_required")
    if not isinstance(parent, dict):
        errs.append("trusted_parent_record_required")
        return errs
    if isinstance(pf, str) and fingerprint(parent) != pf:
        errs.append("parent_fingerprint_mismatch")
    if parent.get("event_id") != parent_id:
        errs.append("parent_record_mismatch")
    if e.get("event_id") == parent.get("event_id"):
        errs.append("duplicate_event_id")
    if e.get("idempotency_key") == parent.get("idempotency_key"):
        errs.append("duplicate_idempotency_key")
    if parent.get("task_id") != e.get("task_id"):
        errs.append("task_mismatch")
    if type(parent.get("schema_version")) is not int \
            or parent.get("schema_version") != 5 \
            or "owner" not in parent or "reviewer" not in parent:
        errs.append("parent_not_v5_rev2_no_downgrade")
    if parent.get("owner") != e.get("owner"):
        errs.append("owner_changed")
    if e.get("base_commit") != parent.get("base_commit"):
        errs.append("base_commit_changed")
    if state is not None and not can_transition(parent.get("state"), state):
        errs.append("invalid_transition")
    parent_ts = _parse_ts(parent.get("timestamp"))
    if ts is not None and parent_ts is not None and ts < parent_ts:
        errs.append("timestamp_before_parent")
    prr = parent.get("repair_round")
    if type(prr) is int and type(rr) is int:
        expected = prr + (1 if state == "changes_requested" else 0)
        if rr != expected:
            errs.append("repair_round_mismatch")
    # Parent role sanity: a trusted parent should already satisfy these,
    # but a forged/inconsistent parent must not launder a valid child.
    if parent.get("state") == "requested" and (
            parent.get("actor") == parent.get("owner")
            or parent.get("recipient") != parent.get("owner")
            or parent.get("repair_round") != 0
            or parent.get("reviewer") is not None):
        errs.append("parent_request_inconsistent")
    if parent.get("state") == "claimed" and (
            parent.get("actor") != parent.get("owner")
            or _parse_ts(parent.get("expires_at")) is None):
        errs.append("parent_claim_inconsistent")
    if parent.get("state") == "submitted" and (
            parent.get("actor") != parent.get("owner")
            or not isinstance(parent.get("manifest"), list)):
        errs.append("parent_submission_inconsistent")
    if parent.get("state") == "reviewing" and (
            parent.get("actor") != parent.get("reviewer")
            or parent.get("reviewer") == parent.get("owner")):
        errs.append("parent_review_inconsistent")
    # Role rules per state (no blanket alternation).
    owner = e.get("owner")
    if state == "claimed":
        if e.get("actor") != owner:
            errs.append("claim_actor_must_be_assigned_owner")
        if parent.get("state") == "requested" \
                and e.get("recipient") != parent.get("actor"):
            errs.append("claim_recipient_must_be_requester")
        if parent.get("state") == "changes_requested" \
                and e.get("recipient") != parent.get("reviewer"):
            errs.append("reclaim_recipient_must_be_reviewer")
        if e.get("artifact_sha256") != parent.get("artifact_sha256"):
            errs.append("artifact_changed_outside_submission")
    elif state == "submitted":
        if parent.get("state") == "claimed" \
                and parent.get("actor") != owner:
            errs.append("parent_claim_not_by_owner")
        if e.get("actor") != owner:
            errs.append("wrong_submitter_must_be_claim_owner")
        if e.get("recipient") != parent.get("recipient"):
            errs.append("submission_recipient_mismatch")
        claim_exp = _parse_ts(parent.get("expires_at"))
        if claim_exp is None:
            errs.append("parent_claim_expiry_required")
        else:
            if ts is not None and ts >= claim_exp:
                errs.append("submission_after_claim_expiry")
            if now is not None and now >= claim_exp:
                errs.append("submission_received_after_claim_expiry")
    elif state == "reviewing":
        if parent.get("state") == "submitted" \
                and parent.get("actor") != owner:
            errs.append("parent_submission_not_by_owner")
        if e.get("actor") != e.get("reviewer"):
            errs.append("review_actor_must_be_reviewer")
        if e.get("recipient") != owner:
            errs.append("review_recipient_must_be_owner")
        if e.get("artifact_sha256") != parent.get("artifact_sha256"):
            errs.append("artifact_changed_outside_submission")
    elif state in ("changes_requested", "human_approval_pending"):
        if parent.get("state") == "reviewing" \
                and parent.get("actor") != parent.get("reviewer"):
            errs.append("parent_review_not_by_reviewer")
        if e.get("actor") != parent.get("reviewer") \
                or e.get("reviewer") != parent.get("reviewer"):
            errs.append("decision_actor_must_be_reviewing_reviewer")
        # Both decisions are addressed to the owner; for
        # human_approval_pending the artifact hash stays bound for the
        # external, exact-hash human approval.
        if e.get("recipient") != owner:
            errs.append("decision_recipient_must_be_owner")
        if e.get("artifact_sha256") != parent.get("artifact_sha256"):
            errs.append("artifact_changed_outside_submission")
    return errs
