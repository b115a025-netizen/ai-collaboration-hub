"""ai-sync-004 integration v5: conditional-write plan + dry-run gate.

DESIGN (no real GitHub write is performed anywhere in this module):

1. ``build_write_plan`` turns a validated multi-file manifest into an
   immutable write *plan*: repo, ref, operation (create-new-files
   only; no overwrite, no delete), expected head SHA, canonical
   manifest, manifest fingerprint, a content fingerprint (identity of
   what would be written, excluding idempotency key / timestamps) and
   a plan fingerprint (binds everything, including the idempotency
   key). Permitted paths must equal the manifest path set exactly
   (least privilege; a broad permission cannot be reused).

2. ``evaluate_gate`` is a pure dry-run decision. It returns
   executable only if ALL of the following hold at evaluation time:
   - the plan is structurally exact and every fingerprint recomputes
     from its fields (a tampered plan denies);
   - the actual file bytes still match the manifest exactly;
   - a fresh trusted observation says the current head equals the
     plan's expected head, and none of the manifest paths already
     exist at that head (create-new only);
   - a human approval token exists, is bound to this exact plan /
     head / manifest / repo / ref, is unexpired, was not issued in
     the future, approver != submitter, and an injected trusted
     verifier returns exactly ``True`` for it (token authenticity is
     an external premise; a bare dict is never trusted on its own);
   - the plan itself is not stale.
   Any failure, malformed input or exception denies. ``writes_performed``
   is always 0.

3. ``PlanRecorder`` connects the gate to the v4 ledger idea: when (and
   only when) the gate is executable, it appends one ``processed``
   entry to an unmodified v4 ``Ledger`` (hash chain + external anchor)
   recording that this plan was accepted for dry-run. The same content
   fingerprint, idempotency key, or approval token id can never be
   recorded twice, including after restart and under concurrent
   recorders sharing the ledger file (the check runs inside the
   ledger transaction). Changing only the idempotency key does not
   evade duplicate detection, because content identity is checked too.
   The record explicitly states no GitHub write was performed.

TOCTOU LIMIT (not closed, by design honesty): the gate checks the
head at observation/evaluation time. The real head can move between
that check and any future real write, and this module cannot prevent
it. A real executor must therefore, immediately before writing,
re-observe the head, re-run this gate, and write only through an API
that itself conditions on the expected head (e.g. a ref update that
fails if the ref moved), under a human approval whose scope covers
that exact plan fingerprint. If the write API cannot condition on
the head, the residual race must be accepted explicitly by the human
or the write must not happen. Nothing here fabricates that approval.

Other external premises: clock trust, approval-token issuance and
verifier correctness, head/existing-paths observation authenticity,
ledger/anchor separate storage (see ledger_v4.py / anchor_v4.py).
"""
import copy
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from manifest_v5 import (HEAD_RE, SHA256_RE, build_manifest,
                         manifest_fingerprint, valid_path,
                         validate_manifest)
from ledger_v4 import Ledger, LedgerCorrupt, LedgerWriteFailure

PLAN_VERSION = 5
OPERATION = "create_new_files"
MAX_PLAN_AGE = timedelta(hours=1)
MAX_OBSERVATION_AGE = timedelta(seconds=300)
MAX_CLOCK_SKEW = timedelta(seconds=60)
MAX_APPROVAL_TTL = timedelta(hours=24)
MAX_EXISTING_PATHS = 10000

_PLAN_DOMAIN = b"ai-sync-004/write-plan/v5\n"
_CONTENT_DOMAIN = b"ai-sync-004/write-plan-content/v5\n"
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/"
                      r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
_REF_RE = re.compile(r"refs/heads/[A-Za-z0-9][A-Za-z0-9_./-]{0,200}")
_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_PLAN_KEYS = {"version", "kind", "operation", "repo", "ref",
              "expected_head", "manifest", "manifest_fingerprint",
              "file_count", "total_bytes", "idempotency_key",
              "created_at", "content_fingerprint", "plan_fingerprint"}
_TOKEN_KEYS = {"token_id", "plan_fingerprint", "expected_head",
               "manifest_fingerprint", "repo", "ref", "approver",
               "issued_at", "expires_at"}


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def _fp(domain, obj):
    return hashlib.sha256(domain + _canonical(obj)).hexdigest()


def _parse_ts(v):
    if type(v) is not str:
        return None
    try:
        ts = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except Exception:
        return None
    if ts.tzinfo is None:
        return None
    return ts.astimezone(timezone.utc)


def _fmt_ts(ts):
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _valid_repo(repo):
    if type(repo) is not str or _REPO_RE.fullmatch(repo) is None \
            or ".." in repo or repo.endswith(".git"):
        return False
    owner = repo.split("/")[0]
    return not owner.endswith("-") and "--" not in owner


def _valid_ref(ref):
    if type(ref) is not str or _REF_RE.fullmatch(ref) is None \
            or ".." in ref or "//" in ref:
        return False
    # git check-ref-format rules that matter here: no segment may
    # start with "." or end with ".lock".
    return all(not seg.startswith(".")
               and not seg.endswith((".lock", "."))
               for seg in ref.split("/"))


def _valid_label(v):
    return type(v) is str and _LABEL_RE.fullmatch(v) is not None


def _content_obj(plan_like):
    return {"version": PLAN_VERSION, "operation": OPERATION,
            "repo": plan_like["repo"], "ref": plan_like["ref"],
            "expected_head": plan_like["expected_head"],
            "manifest_fingerprint": plan_like["manifest_fingerprint"]}


@dataclass
class GateResult:
    executable: bool
    status: str            # "executable_dry_run" | "denied" | "duplicate"
    reasons: tuple = ()
    plan_fingerprint: object = None
    content_fingerprint: object = None
    writes_performed: int = 0
    recorded: bool = False


def build_write_plan(*, repo, ref, expected_head, files,
                     permitted_paths, idempotency_key, now):
    """Build a conditional-write plan. Returns (plan, errors).

    On any error plan is None. ``permitted_paths`` must be exactly the
    manifest path set. ``now`` must be a timezone-aware datetime from
    a trusted clock. Never raises, never writes anything.
    """
    try:
        if not _valid_repo(repo):
            return None, ["bad_repo"]
        if not _valid_ref(ref):
            return None, ["bad_ref"]
        if type(expected_head) is not str \
                or not HEAD_RE.fullmatch(expected_head):
            return None, ["bad_expected_head"]
        if not _valid_label(idempotency_key):
            return None, ["bad_idempotency_key"]
        if not isinstance(now, datetime) or now.tzinfo is None:
            return None, ["bad_clock"]
        entries, mfp, errors = build_manifest(files)
        if errors:
            return None, errors
        if type(permitted_paths) not in (set, frozenset) \
                or set(permitted_paths) != {e["path"] for e in entries}:
            return None, ["permitted_paths_must_equal_manifest"]
        plan = {
            "version": PLAN_VERSION,
            "kind": "conditional_write_plan",
            "operation": OPERATION,
            "repo": repo,
            "ref": ref,
            "expected_head": expected_head,
            "manifest": entries,
            "manifest_fingerprint": mfp,
            "file_count": len(entries),
            "total_bytes": sum(e["size"] for e in entries),
            "idempotency_key": idempotency_key,
            "created_at": _fmt_ts(now),
        }
        plan["content_fingerprint"] = _fp(_CONTENT_DOMAIN,
                                          _content_obj(plan))
        plan["plan_fingerprint"] = _fp(_PLAN_DOMAIN, plan)
        return plan, []
    except Exception:
        return None, ["plan_internal_error"]


def _validate_plan(plan, files):
    """Return list of errors; [] means plan+bytes are self-consistent."""
    if type(plan) is not dict or set(plan) != _PLAN_KEYS:
        return ["bad_plan_shape"]
    if type(plan["version"]) is not int or plan["version"] != PLAN_VERSION:
        return ["bad_plan_version"]
    if plan["kind"] != "conditional_write_plan" \
            or plan["operation"] != OPERATION:
        return ["bad_plan_kind"]
    if not _valid_repo(plan["repo"]) or not _valid_ref(plan["ref"]):
        return ["bad_plan_target"]
    if type(plan["expected_head"]) is not str \
            or not HEAD_RE.fullmatch(plan["expected_head"]):
        return ["bad_expected_head"]
    if not _valid_label(plan["idempotency_key"]):
        return ["bad_idempotency_key"]
    if _parse_ts(plan["created_at"]) is None:
        return ["bad_created_at"]
    for key in ("manifest_fingerprint", "content_fingerprint",
                "plan_fingerprint"):
        if type(plan[key]) is not str or not SHA256_RE.fullmatch(plan[key]):
            return ["bad_plan_fingerprint"]
    entries, mfp, errors = validate_manifest(plan["manifest"], files)
    if errors:
        return errors
    if entries != plan["manifest"]:
        return ["manifest_not_canonical"]
    if mfp != plan["manifest_fingerprint"] \
            or manifest_fingerprint(entries) != mfp:
        return ["manifest_fingerprint_mismatch"]
    if type(plan["file_count"]) is not int \
            or plan["file_count"] != len(entries) \
            or type(plan["total_bytes"]) is not int \
            or plan["total_bytes"] != sum(e["size"] for e in entries):
        return ["plan_counts_mismatch"]
    if _fp(_CONTENT_DOMAIN, _content_obj(plan)) \
            != plan["content_fingerprint"]:
        return ["content_fingerprint_mismatch"]
    body = {k: v for k, v in plan.items() if k != "plan_fingerprint"}
    if _fp(_PLAN_DOMAIN, body) != plan["plan_fingerprint"]:
        return ["plan_fingerprint_mismatch"]
    return []


def evaluate_gate(plan, files, *, observed_head, observed_at,
                  existing_paths, approval_token, approval_verifier,
                  submitter, now):
    """Pure dry-run gate. See module docstring. Never raises/writes."""
    try:
        return _evaluate_gate(plan, files, observed_head, observed_at,
                              existing_paths, approval_token,
                              approval_verifier, submitter, now)
    except Exception:
        return GateResult(False, "denied", ("gate_internal_error",))


def _deny(reason, plan=None):
    pfp = plan.get("plan_fingerprint") if type(plan) is dict else None
    cfp = plan.get("content_fingerprint") if type(plan) is dict else None
    return GateResult(False, "denied", (reason,),
                      pfp if type(pfp) is str else None,
                      cfp if type(cfp) is str else None)


def _evaluate_gate(plan, files, observed_head, observed_at,
                   existing_paths, approval_token, approval_verifier,
                   submitter, now):
    if not isinstance(now, datetime) or now.tzinfo is None:
        return _deny("bad_clock", plan)
    now = now.astimezone(timezone.utc)
    errors = _validate_plan(plan, files)
    if errors:
        return _deny(errors[0], plan)
    created = _parse_ts(plan["created_at"])
    if created > now + MAX_CLOCK_SKEW:
        return _deny("plan_from_future", plan)
    if now - created > MAX_PLAN_AGE:
        return _deny("plan_stale", plan)
    # Fresh trusted head observation.
    if type(observed_head) is not str \
            or not HEAD_RE.fullmatch(observed_head):
        return _deny("bad_observed_head", plan)
    if observed_head != plan["expected_head"]:
        return _deny("head_mismatch", plan)
    if not isinstance(observed_at, datetime) or observed_at.tzinfo is None:
        return _deny("bad_observation_clock", plan)
    observed_at = observed_at.astimezone(timezone.utc)
    if observed_at > now + MAX_CLOCK_SKEW:
        return _deny("observation_from_future", plan)
    if now - observed_at > MAX_OBSERVATION_AGE:
        return _deny("observation_stale", plan)
    # Create-new only: no manifest path may already exist at head.
    if type(existing_paths) not in (set, frozenset) \
            or len(existing_paths) > MAX_EXISTING_PATHS \
            or not all(valid_path(p) for p in existing_paths):
        return _deny("bad_existing_paths", plan)
    existing_lower = {p.lower() for p in existing_paths}
    if {e["path"].lower() for e in plan["manifest"]} & existing_lower:
        # Case-insensitive too: a path differing only by case would
        # collide on case-insensitive checkouts/filesystems.
        return _deny("artifact_path_already_exists", plan)
    # Human approval token, exact-bound and externally verified.
    if not _valid_label(submitter):
        return _deny("bad_submitter", plan)
    token = approval_token
    if type(token) is not dict or set(token) != _TOKEN_KEYS:
        return _deny("approval_token_missing_or_malformed", plan)
    if not _valid_label(token["token_id"]) \
            or not _valid_label(token["approver"]):
        return _deny("approval_token_bad_label", plan)
    if token["approver"] == submitter or token["approver"] == "system":
        return _deny("self_approval_forbidden", plan)
    if token["plan_fingerprint"] != plan["plan_fingerprint"] \
            or token["expected_head"] != plan["expected_head"] \
            or token["manifest_fingerprint"] \
            != plan["manifest_fingerprint"] \
            or token["repo"] != plan["repo"] \
            or token["ref"] != plan["ref"]:
        return _deny("approval_token_target_mismatch", plan)
    issued = _parse_ts(token["issued_at"])
    expires = _parse_ts(token["expires_at"])
    if issued is None or expires is None or not issued < expires:
        return _deny("approval_token_bad_times", plan)
    if expires - issued > MAX_APPROVAL_TTL:
        return _deny("approval_token_ttl_too_long", plan)
    if issued > now + MAX_CLOCK_SKEW:
        return _deny("approval_token_from_future", plan)
    if issued < created - MAX_CLOCK_SKEW:
        # Approval cannot predate the plan it approves (backdated or
        # recycled token); the plan fingerprint binding alone does
        # not prove issuance order.
        return _deny("approval_token_predates_plan", plan)
    if now >= expires:
        return _deny("approval_token_expired", plan)
    if not callable(approval_verifier):
        return _deny("approval_verifier_required", plan)
    try:
        verdict = approval_verifier(copy.deepcopy(token))
    except Exception:
        return _deny("approval_verifier_error", plan)
    if verdict is not True:  # exact True; 1/"yes" do not pass
        return _deny("approval_token_unverified", plan)
    return GateResult(True, "executable_dry_run", (),
                      plan["plan_fingerprint"],
                      plan["content_fingerprint"])


def plan_from_v4_record(record, files, *, repo, ref, permitted_paths,
                        idempotency_key, now):
    """Adapter: v4 submission record -> v5 plan (re-verified).

    The record is NOT trusted: its manifest (v4 ``length`` entries) is
    converted to v5 ``size`` entries and checked against the actual
    bytes, and the plan head comes from the record only after shape
    checks. Record authenticity (that it really came from the v4
    ledger) is the caller's premise; a forged record yields a plan
    whose fingerprint differs, so it still needs its own approval.
    Returns (plan, errors); never raises.
    """
    try:
        if type(record) is not dict \
                or record.get("status") != "submitted_awaiting_review":
            return None, ["bad_v4_record"]
        head = record.get("head")
        manifest = record.get("manifest")
        if type(head) is not str or not HEAD_RE.fullmatch(head) \
                or type(manifest) is not list or not manifest:
            return None, ["bad_v4_record"]
        converted = []
        for entry in manifest:
            if type(entry) is not dict \
                    or set(entry) != {"path", "length", "sha256"}:
                return None, ["bad_v4_manifest_entry"]
            converted.append({"path": entry["path"],
                              "size": entry["length"],
                              "sha256": entry["sha256"]})
        entries, _mfp, errors = validate_manifest(converted, files)
        if errors:
            return None, errors
        return build_write_plan(
            repo=repo, ref=ref, expected_head=head, files=files,
            permitted_paths=permitted_paths,
            idempotency_key=idempotency_key, now=now)
    except Exception:
        return None, ["adapter_internal_error"]


_RECORD_KEYS = {"event_id", "idempotency_key", "kind", "status",
                "plan_fingerprint", "content_fingerprint",
                "manifest_fingerprint", "expected_head", "repo", "ref",
                "file_count", "total_bytes", "approval_token_id",
                "approver", "submitter", "recorded_at",
                "github_write_performed", "writes_performed"}


def _valid_processed_entry(data):
    """Strict shape check for a ledger 'processed' entry.

    v4 records need marker/record/seen consistency; v5 dry-run
    records additionally need the exact record shape this module
    writes. Anything else is semantic corruption: deny, do not
    append past it (a malformed prior record must not let duplicate
    or token-reuse checks be bypassed).
    """
    marker = data.get("marker")
    if type(marker) is not list or len(marker) != 2 \
            or not all(type(x) is str for x in marker):
        return False
    for key in ("seen_ids", "seen_keys"):
        v = data.get(key)
        if type(v) is not list or not all(type(x) is str for x in v):
            return False
    rec = data.get("record")
    if type(rec) is not dict or rec.get("event_id") != marker[0] \
            or rec.get("idempotency_key") != marker[1]:
        return False
    if rec.get("kind") != "conditional_write_plan_dry_run":
        return True  # v4 record; shape above matches v4 replay
    if set(rec) != _RECORD_KEYS \
            or rec["status"] != "plan_recorded_dry_run_no_github_write" \
            or rec["github_write_performed"] is not False \
            or type(rec["writes_performed"]) is not int \
            or rec["writes_performed"] != 0 \
            or type(rec["file_count"]) is not int \
            or type(rec["total_bytes"]) is not int \
            or not _valid_label(rec["approval_token_id"]) \
            or not _valid_repo(rec["repo"]) or not _valid_ref(rec["ref"]) \
            or _parse_ts(rec["recorded_at"]) is None:
        return False
    return all(type(rec[k]) is str and SHA256_RE.fullmatch(rec[k])
               for k in ("plan_fingerprint", "content_fingerprint",
                         "manifest_fingerprint")) \
        and type(rec["expected_head"]) is str \
        and HEAD_RE.fullmatch(rec["expected_head"]) is not None


class PlanRecorder:
    """Gate + idempotent dry-run record in an unmodified v4 Ledger.

    ``ledger_path``/``anchor_path`` follow ledger_v4 rules (anchor
    required here, stored separately). Recording means "plan accepted
    in dry-run"; it never claims a GitHub write happened.
    """

    def __init__(self, ledger_path, anchor_path, ledger_key=None,
                 anchor_key=None):
        if type(ledger_path) is not str or not ledger_path \
                or type(anchor_path) is not str or not anchor_path:
            raise ValueError("ledger_path and anchor_path are required")
        self._ledger = Ledger(ledger_path, key=ledger_key,
                              anchor_path=anchor_path,
                              anchor_key=anchor_key)

    def record_if_executable(self, plan, files, *, observed_head,
                             observed_at, existing_paths,
                             approval_token, approval_verifier,
                             submitter, now):
        """Evaluate the gate; iff executable, record exactly once.

        Duplicate content/idempotency-key/token returns status
        "duplicate" and appends nothing. Ledger corruption or write
        failure denies and claims nothing recorded. Never raises for
        gate/ledger failures; writes_performed is always 0.
        """
        result = evaluate_gate(
            plan, files, observed_head=observed_head,
            observed_at=observed_at, existing_paths=existing_paths,
            approval_token=approval_token,
            approval_verifier=approval_verifier,
            submitter=submitter, now=now)
        if not result.executable:
            return result
        plan_id = "plan-" + plan["content_fingerprint"][:32]
        record = {
            "event_id": plan_id,
            "idempotency_key": plan["idempotency_key"],
            "kind": "conditional_write_plan_dry_run",
            "status": "plan_recorded_dry_run_no_github_write",
            "plan_fingerprint": plan["plan_fingerprint"],
            "content_fingerprint": plan["content_fingerprint"],
            "manifest_fingerprint": plan["manifest_fingerprint"],
            "expected_head": plan["expected_head"],
            "repo": plan["repo"],
            "ref": plan["ref"],
            "file_count": plan["file_count"],
            "total_bytes": plan["total_bytes"],
            "approval_token_id": approval_token["token_id"],
            "approver": approval_token["approver"],
            "submitter": submitter,
            "recorded_at": _fmt_ts(now),
            "github_write_performed": False,
            "writes_performed": 0,
        }
        try:
            with self._ledger.transaction():
                for entry in self._ledger.entries():
                    data = entry["data"]
                    if entry["type"] == "processed" \
                            and not _valid_processed_entry(data):
                        # Semantically malformed record with a valid
                        # chain: fail closed, never append past it.
                        return GateResult(
                            False, "denied",
                            ("ledger_semantic_corrupt",),
                            plan["plan_fingerprint"],
                            plan["content_fingerprint"])
                    if data.get("marker") == [plan_id,
                                              plan["idempotency_key"]]:
                        return GateResult(
                            False, "duplicate",
                            ("plan_already_recorded",),
                            plan["plan_fingerprint"],
                            plan["content_fingerprint"])
                    seen_keys = data.get("seen_keys")
                    if type(seen_keys) is list \
                            and plan["idempotency_key"] in seen_keys:
                        return GateResult(
                            False, "duplicate",
                            ("idempotency_key_already_used",),
                            plan["plan_fingerprint"],
                            plan["content_fingerprint"])
                    rec = data.get("record")
                    if type(rec) is dict and rec.get("kind") == \
                            "conditional_write_plan_dry_run":
                        if rec.get("content_fingerprint") == \
                                plan["content_fingerprint"]:
                            return GateResult(
                                False, "duplicate",
                                ("plan_content_already_recorded",),
                                plan["plan_fingerprint"],
                                plan["content_fingerprint"])
                        if rec.get("approval_token_id") == \
                                approval_token["token_id"]:
                            return GateResult(
                                False, "denied",
                                ("approval_token_reuse",),
                                plan["plan_fingerprint"],
                                plan["content_fingerprint"])
                self._ledger.append("processed", {
                    "marker": [plan_id, plan["idempotency_key"]],
                    "record": record,
                    "seen_ids": [plan_id],
                    "seen_keys": [plan["idempotency_key"]]})
        except (LedgerCorrupt, LedgerWriteFailure) as exc:
            return GateResult(False, "denied",
                              (f"ledger_failure:{type(exc).__name__}",),
                              plan["plan_fingerprint"],
                              plan["content_fingerprint"])
        return GateResult(True, "executable_dry_run", (),
                          plan["plan_fingerprint"],
                          plan["content_fingerprint"], recorded=True)
