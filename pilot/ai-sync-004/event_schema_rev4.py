"""P2 event schema validator rev4 (prototype, pure functions, stdlib only).

Round-3 repair: validate_event NEVER raises, whatever types it is fed
(list/dict IDs or state included). Schema version must be the exact int 1
(1.0 and True rejected). Non-root events require an explicit trusted parent
record (not just an ID): same task, valid transition, chain-of-custody
actor (parent recipient acts next), artifact/base binding, claim expiry,
idempotency, and at most three repair rounds are enforced against it.

Actor labels are claims, not authentication. authorized_actors, when the
caller supplies it from a trusted source, is the authorization boundary;
reserved labels (human/system/admin) are always rejected so an agent event
cannot present itself as the approver. No autonomous writes happen here.
"""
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
REQUIRED = ("event_id", "parent_event_id", "task_id", "actor", "recipient",
            "artifact_sha256", "base_commit", "timestamp",
            "schema_version", "idempotency_key", "state", "repair_round")
OPTIONAL = ("expires_at",)
RESERVED_ACTORS = {"human", "system", "admin"}
MAX_REPAIR_ROUNDS = 3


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


def validate_event(e, seen_ids=None, parent_ids=None,
                   seen_idempotency_keys=None, now=None, parent=None,
                   authorized_actors=None, submitted_by=None):
    """Return a list of error strings; [] means valid. Never raises.

    parent: the trusted parent record (dict) for non-root events.
    parent_ids is retained only as a legacy existence check and does NOT
    substitute for the parent record. submitted_by: trusted actor label of
    the submitter, used to reject reviewer self-approval outcomes.
    """
    try:
        return _validate(e, seen_ids, parent_ids, seen_idempotency_keys,
                         now, parent, authorized_actors, submitted_by)
    except Exception:
        return ["validator_internal_error"]


def _validate(e, seen_ids, parent_ids, seen_keys, now, parent,
              authorized_actors, submitted_by):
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
    if seen_ids is not None and _is_str(e.get("event_id")):
        try:
            if e["event_id"] in seen_ids:
                errs.append("duplicate_event_id")
        except Exception:
            errs.append("bad_seen_ids")
    if seen_keys is not None and _is_str(e.get("idempotency_key")):
        try:
            if e["idempotency_key"] in seen_keys:
                errs.append("duplicate_idempotency_key")
        except Exception:
            errs.append("bad_seen_idempotency_keys")
    if not (isinstance(e.get("artifact_sha256"), str)
            and SHA256_RE.fullmatch(e["artifact_sha256"])):
        errs.append("bad_artifact_sha256")
    if not (isinstance(e.get("base_commit"), str)
            and SHA_RE.fullmatch(e["base_commit"])):
        errs.append("bad_base_commit")
    if type(e.get("schema_version")) is not int or \
            e.get("schema_version") != 1:
        errs.append("bad_schema_version")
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
    parent_id = e.get("parent_event_id")
    if parent_id is None:
        if state is not None and state != "requested":
            errs.append("root_must_be_requested")
        if parent is not None:
            errs.append("root_with_parent_record")
        return errs
    if not _is_str(parent_id):
        errs.append("bad_parent_event_id")
        return errs
    if parent_id == e.get("event_id"):
        errs.append("self_parent")
    if parent_ids is not None:
        try:
            if parent_id not in parent_ids:
                errs.append("unknown_parent")
        except Exception:
            errs.append("bad_parent_ids")
    if not isinstance(parent, dict):
        errs.append("trusted_parent_record_required")
        return errs
    if parent.get("event_id") != parent_id:
        errs.append("parent_record_mismatch")
    if parent.get("task_id") != e.get("task_id"):
        errs.append("task_mismatch")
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
