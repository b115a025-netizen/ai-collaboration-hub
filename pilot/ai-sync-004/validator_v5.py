"""P3 validator v5 (prototype, pure functions, stdlib only).

Implements the P3 design decisions recorded 2026-12-30:
- schema_version must be the exact int 5. A rev4 record (version 1) is
  rejected, never silently downgraded or upgraded.
- Non-root events MUST carry parent_fingerprint: the SHA-256 of the
  canonical encoding of the trusted parent record. A swapped or edited
  parent record is detectable. Root events must carry None.
- Submission (state == "submitted") MUST carry a per-file manifest:
  a list of {path, length, sha256} entries, canonically sorted by path.
  Duplicate paths, absolute paths, ".."/"." segments, backslashes, NUL,
  empty segments and trailing slashes are rejected. artifact_sha256 must
  equal the SHA-256 of the canonical manifest encoding, so "same artifact
  hash, different contents" and silent extra files are both detectable.
  Non-submission events must carry manifest=None.
- Canonical encoding: JSON, sorted keys, compact separators, UTF-8,
  ensure_ascii=False, non-finite numbers rejected. parse_event_json
  additionally rejects duplicate JSON keys at the parse boundary.
- Carried over from rev4: validate_event NEVER raises on any input type;
  exact types; trusted parent record required for non-root; same task,
  valid transition, chain-of-custody actor, artifact/base binding, claim
  expiry, idempotency, max three repair rounds, reserved labels, and
  self-approval rejection. Human final approval stays external and
  exact-hash-bound: human_approval_pending is terminal for agents, and
  no event here can represent human approval.

Actor labels are claims, not authentication. authorized_actors /
submitted_by come from a trusted caller. No autonomous writes.
"""
import hashlib
import json
import re
from datetime import datetime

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
            "actor", "recipient", "artifact_sha256", "base_commit",
            "timestamp", "schema_version", "idempotency_key", "state",
            "repair_round", "manifest")
OPTIONAL = ("expires_at",)
RESERVED_ACTORS = {"human", "system", "admin"}
MAX_REPAIR_ROUNDS = 3
MAX_MANIFEST_FILES = 1000


def _parse_ts(v):
    if not isinstance(v, str):
        return None
    try:
        ts = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        return None
    return ts if ts.tzinfo is not None else None


def _is_str(v):
    return isinstance(v, str) and bool(v)


def can_transition(a, b):
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return b in TRANSITIONS.get(a, set())


def canonical_bytes(obj):
    """Canonical JSON encoding, or None if obj is not canonically encodable."""
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False,
                          allow_nan=False).encode("utf-8")
    except Exception:
        return None


def fingerprint(record):
    """SHA-256 hex of the canonical encoding, or None."""
    raw = canonical_bytes(record)
    return hashlib.sha256(raw).hexdigest() if raw is not None else None


def parse_event_json(text):
    """Parse JSON text rejecting duplicate keys / non-finite numbers.

    Returns the parsed object, or None on any parse problem. Never raises.
    """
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
    if not _is_str(p) or len(p) > 512:
        return False
    if p.startswith("/") or p.endswith("/") or "\\" in p or "\x00" in p:
        return False
    segments = p.split("/")
    return all(seg not in ("", ".", "..") for seg in segments)


def _validate_manifest(manifest, errs):
    """Append manifest errors; return canonical manifest hash or None."""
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
    return fingerprint(manifest)


def validate_event(e, seen_ids=None, seen_idempotency_keys=None, now=None,
                   parent=None, authorized_actors=None, submitted_by=None):
    """Return a list of error strings; [] means valid. Never raises."""
    try:
        return _validate(e, seen_ids, seen_idempotency_keys, now, parent,
                         authorized_actors, submitted_by)
    except Exception:
        return ["validator_internal_error"]


def _validate(e, seen_ids, seen_keys, now, parent, authorized_actors,
              submitted_by):
    errs = []
    if not isinstance(e, dict):
        return ["not_dict"]
    for k in REQUIRED:
        if k not in e:
            errs.append(f"missing_{k}")
    for k in e:
        if k not in REQUIRED and k not in OPTIONAL:
            errs.append(f"unknown_field_{k}" if isinstance(k, str)
                        else "unknown_field")
    for k in ("event_id", "task_id", "actor", "recipient",
              "idempotency_key"):
        if k in e and not _is_str(e[k]):
            errs.append(f"bad_{k}")
    if _is_str(e.get("actor")) and e["actor"].lower() in RESERVED_ACTORS:
        errs.append("reserved_actor_label")
    if _is_str(e.get("recipient")) and \
            e["recipient"].lower() in RESERVED_ACTORS and \
            e.get("state") != "human_approval_pending":
        errs.append("reserved_recipient_label")
    if _is_str(e.get("actor")) and e.get("actor") == e.get("recipient"):
        errs.append("actor_equals_recipient")
    if authorized_actors is not None:
        try:
            allowed = set(authorized_actors)
        except Exception:
            allowed = set()
        if e.get("actor") not in allowed:
            errs.append("actor_not_authorized")
    for seen, key, label in ((seen_ids, "event_id", "duplicate_event_id"),
                             (seen_keys, "idempotency_key",
                              "duplicate_idempotency_key")):
        if seen is not None and _is_str(e.get(key)):
            try:
                if e[key] in seen:
                    errs.append(label)
            except Exception:
                errs.append("bad_seen_set")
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
    state = e.get("state")
    if not isinstance(state, str) or state not in TRANSITIONS:
        errs.append("bad_state")
        state = None
    exp = None
    if e.get("expires_at") is not None:
        exp = _parse_ts(e["expires_at"])
        if exp is None:
            errs.append("bad_expires_at")
        elif ts is not None and exp <= ts:
            errs.append("expires_not_after_timestamp")
        elif now is not None and isinstance(now, datetime) and exp <= now:
            errs.append("expired")
    if state == "claimed" and exp is None:
        errs.append("claim_expiry_required")
    # Manifest binding: required exactly at submission.
    if state == "submitted":
        manifest_hash = _validate_manifest(e.get("manifest"), errs)
        if manifest_hash is not None \
                and manifest_hash != e.get("artifact_sha256"):
            errs.append("artifact_not_manifest_hash")
    elif "manifest" in e and e.get("manifest") is not None:
        errs.append("manifest_only_at_submission")
    parent_id = e.get("parent_event_id")
    if parent_id is None:
        if state is not None and state != "requested":
            errs.append("root_must_be_requested")
        if parent is not None:
            errs.append("root_with_parent_record")
        if e.get("parent_fingerprint") is not None:
            errs.append("root_parent_fingerprint_must_be_null")
        return errs
    if not _is_str(parent_id):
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
    if parent.get("task_id") != e.get("task_id"):
        errs.append("task_mismatch")
    if type(parent.get("schema_version")) is not int \
            or parent.get("schema_version") != 5:
        errs.append("parent_not_v5_no_downgrade")
    if state is not None and not can_transition(parent.get("state"), state):
        errs.append("invalid_transition")
    if _is_str(parent.get("recipient")) and \
            e.get("actor") != parent["recipient"]:
        errs.append("actor_not_parent_recipient")
    if e.get("base_commit") != parent.get("base_commit"):
        errs.append("base_commit_changed")
    if state != "submitted" and \
            e.get("artifact_sha256") != parent.get("artifact_sha256"):
        errs.append("artifact_changed_outside_submission")
    parent_ts = _parse_ts(parent.get("timestamp"))
    if ts is not None and parent_ts is not None and ts < parent_ts:
        errs.append("timestamp_before_parent")
    parent_exp = _parse_ts(parent.get("expires_at"))
    if state == "claimed" and parent_exp is not None and \
            ts is not None and ts > parent_exp:
        errs.append("claim_after_parent_expiry")
    prr = parent.get("repair_round")
    if type(prr) is int and type(rr) is int:
        expected = prr + (1 if state == "changes_requested" else 0)
        if rr != expected:
            errs.append("repair_round_mismatch")
    if state in ("changes_requested", "human_approval_pending") and \
            _is_str(submitted_by) and e.get("actor") == submitted_by:
        errs.append("self_approval_forbidden")
    return errs
