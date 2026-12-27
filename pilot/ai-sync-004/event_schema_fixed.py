"""P2 event schema validator (prototype, pure functions, stdlib only)."""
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
            "schema_version", "idempotency_key", "state")
# Actor labels are claims, not authentication; reserved labels are rejected
# so an agent event cannot present itself as the human/system approver.
RESERVED_ACTORS = {"human", "system", "admin"}


def _parse_ts(v):
    if not isinstance(v, str):
        return None
    try:
        ts = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        return None
    return ts if ts.tzinfo is not None else None


def validate_event(e, seen_ids=None, parent_ids=None,
                   seen_idempotency_keys=None, now=None):
    errs = []
    if not isinstance(e, dict):
        return ["not_dict"]
    for k in REQUIRED:
        if k not in e:
            errs.append(f"missing_{k}")
    for k in ("event_id", "task_id", "actor", "recipient",
              "idempotency_key"):
        if k in e and (not isinstance(e[k], str) or not e[k]):
            errs.append(f"bad_{k}")
    if isinstance(e.get("actor"), str) and \
            e["actor"].lower() in RESERVED_ACTORS:
        errs.append("reserved_actor_label")
    if e.get("actor") is not None and e.get("actor") == e.get("recipient"):
        errs.append("actor_equals_recipient")
    if seen_ids and e.get("event_id") in seen_ids:
        errs.append("duplicate_event_id")
    if seen_idempotency_keys and \
            e.get("idempotency_key") in seen_idempotency_keys:
        errs.append("duplicate_idempotency_key")
    parent = e.get("parent_event_id")
    if parent is not None:
        if not isinstance(parent, str) or not parent:
            errs.append("bad_parent_event_id")
        elif parent == e.get("event_id"):
            errs.append("self_parent")
        elif parent_ids is not None and parent not in parent_ids:
            errs.append("unknown_parent")
    if not (isinstance(e.get("artifact_sha256"), str)
            and SHA256_RE.fullmatch(e["artifact_sha256"])):
        errs.append("bad_artifact_sha256")
    if not (isinstance(e.get("base_commit"), str)
            and SHA_RE.fullmatch(e["base_commit"])):
        errs.append("bad_base_commit")
    if e.get("schema_version") != 1 or \
            isinstance(e.get("schema_version"), bool):
        errs.append("bad_schema_version")
    ts = _parse_ts(e.get("timestamp"))
    if ts is None:
        errs.append("bad_timestamp")
    if "expires_at" in e and e["expires_at"] is not None:
        exp = _parse_ts(e["expires_at"])
        if exp is None:
            errs.append("bad_expires_at")
        elif ts is not None and exp <= ts:
            errs.append("expires_not_after_timestamp")
        elif now is not None and exp <= now:
            errs.append("expired")
    if e.get("state") not in TRANSITIONS:
        errs.append("bad_state")
    return errs


def can_transition(a, b):
    return b in TRANSITIONS.get(a, set())
