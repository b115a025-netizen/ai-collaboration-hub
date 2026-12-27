"""P0 rev3 fixed: fail-closed monitor state, stdlib only.

Design notes (single-writer assumption made explicit and enforced):
- State writes are compare-and-swap under an inter-process file lock
  (fcntl.flock on a sidecar lock file). A writer whose loaded version no
  longer matches the file on disk raises ConcurrentUpdate instead of
  silently losing the other writer's update.
- A persistence failure latches the ref in memory and writes a sidecar
  latch marker, so the latch survives a restart even when the main state
  file could not be written. If even the marker cannot be written, the
  exception still propagates (fail closed, never swallowed).
- JSON is parsed strictly: duplicate keys and non-finite numbers
  (NaN/Infinity) are rejected at every boundary.
- Entry order is canonicalised before fingerprinting/storage, so a pure
  reorder is "unchanged", not "changed".
- Human clearance requires a structured record (human_id, cleared_at,
  reason, ref); a bare boolean is rejected.
"""
import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
from datetime import datetime

SHA_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


def is_sha(v):
    return isinstance(v, str) and SHA_RE.fullmatch(v) is not None


def _no_duplicates(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate_json_key")
        obj[k] = v
    return obj


def _no_non_finite(name):
    raise ValueError("non_finite_number")


def strict_json_loads(text):
    """Parse JSON rejecting duplicate keys and NaN/Infinity."""
    return json.loads(
        text,
        object_pairs_hook=_no_duplicates,
        parse_constant=_no_non_finite,
    )


def canonical_snapshot(s):
    out = copy.deepcopy(s)
    if isinstance(out.get("entries"), list):
        out["entries"] = sorted(
            out["entries"],
            key=lambda e: (e.get("path", ""), e.get("sha", ""))
            if isinstance(e, dict) else ("", ""),
        )
    return out


def fingerprint(data):
    if isinstance(data, dict) and "entries" in data:
        data = canonical_snapshot(data)
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False,
                   separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _bad_path(p):
    return (
        not isinstance(p, str) or not p or p.startswith("/")
        or "\\" in p or p.endswith("/") or "//" in p
        or any(x in (".", "..") for x in p.split("/"))
    )


def validate_snapshot(s, expected_commit, expected_tree):
    """expected_commit/expected_tree are required trusted IDs.

    Passing None (or anything that is not a full SHA) is an error, never
    a way to skip the pinning check.
    """
    e = []
    if not isinstance(s, dict):
        return ["snapshot_not_dict"]
    if s.get("truncated") is not False:
        e.append("truncated_or_unknown")
    if not is_sha(s.get("commit")):
        e.append("bad_commit_sha")
    if not is_sha(expected_commit):
        e.append("bad_expected_commit")
    elif s.get("commit") != expected_commit:
        e.append("commit_mismatch")
    if not is_sha(expected_tree):
        e.append("bad_expected_tree")
    elif s.get("tree") != expected_tree:
        e.append("tree_mismatch")
    if "tree" in s and not is_sha(s.get("tree")):
        e.append("bad_tree_sha")
    entries = s.get("entries")
    if not isinstance(entries, list) or not entries:
        e.append("entries_empty_or_not_list")
        return e
    seen = set()
    for en in entries:
        if not isinstance(en, dict):
            e.append("entry_not_dict")
            continue
        p, sha = en.get("path"), en.get("sha")
        if _bad_path(p):
            e.append("bad_path")
        elif p in seen:
            e.append("duplicate_path")
        else:
            seen.add(p)
        if not is_sha(sha):
            e.append("bad_sha")
    return e


def snapshot_from_github(commit_meta, tree_response):
    """Pure adapter: build a snapshot from pinned GitHub API payloads.

    No network. Raises ValueError on any malformed/truncated payload so a
    partial tree can never become last_good.
    """
    if not isinstance(commit_meta, dict) or not isinstance(tree_response, dict):
        raise ValueError("bad_github_payload")
    commit = commit_meta.get("sha")
    tree_obj = commit_meta.get("commit", {}).get("tree", {}) \
        if isinstance(commit_meta.get("commit"), dict) else {}
    tree = tree_obj.get("sha") if isinstance(tree_obj, dict) else None
    if not is_sha(commit):
        raise ValueError("bad_commit_sha")
    if not is_sha(tree):
        raise ValueError("bad_tree_sha")
    if tree_response.get("sha") != tree:
        raise ValueError("tree_mismatch")
    if tree_response.get("truncated") is not False:
        raise ValueError("truncated_or_unknown")
    raw = tree_response.get("tree")
    if not isinstance(raw, list) or not raw:
        raise ValueError("entries_empty_or_not_list")
    entries = []
    for en in raw:
        if not isinstance(en, dict) or en.get("type") not in ("blob", "tree"):
            raise ValueError("bad_tree_entry")
        if _bad_path(en.get("path")) or not is_sha(en.get("sha")):
            raise ValueError("bad_tree_entry")
        entries.append({"path": en["path"], "sha": en["sha"]})
    snap = {"commit": commit, "tree": tree, "truncated": False,
            "entries": entries}
    errors = validate_snapshot(snap, commit, tree)
    if errors:
        raise ValueError(",".join(errors))
    return canonical_snapshot(snap)


def _validate_state(data):
    if not isinstance(data, dict) or set(data) != {"schema", "refs"}:
        raise ValueError("corrupted_state")
    if data["schema"] != 1 or isinstance(data["schema"], bool):
        raise ValueError("corrupted_state")
    if not isinstance(data["refs"], dict):
        raise ValueError("corrupted_state")
    for ref, rs in data["refs"].items():
        if not isinstance(ref, str) or not ref or not isinstance(rs, dict):
            raise ValueError("corrupted_state")
        if set(rs) != {"last_good", "latched", "last_failure"}:
            raise ValueError("corrupted_state")
        if not isinstance(rs["latched"], bool):
            raise ValueError("corrupted_state")
        lf = rs["last_failure"]
        if lf is not None and not (
                isinstance(lf, str) and SHA256_RE.fullmatch(lf)):
            raise ValueError("corrupted_state")
        lg = rs["last_good"]
        if lg is not None:
            if not isinstance(lg, dict):
                raise ValueError("corrupted_state")
            errors = validate_snapshot(lg, lg.get("commit"), lg.get("tree"))
            if errors:
                raise ValueError("corrupted_state")
    return data


class ConcurrentUpdate(RuntimeError):
    pass


class PersistentState:
    """CAS state file: save() only succeeds on the version load() saw."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.version = None  # sha256 of file bytes, None = absent

    def _read_bytes(self):
        if not os.path.exists(self.path):
            return None
        with open(self.path, "rb") as f:
            return f.read()

    @staticmethod
    def _version_of(raw):
        return None if raw is None else hashlib.sha256(raw).hexdigest()

    def load(self):
        raw = self._read_bytes()
        self.version = self._version_of(raw)
        if raw is None:
            return {"schema": 1, "refs": {}}
        try:
            data = strict_json_loads(raw.decode("utf-8", "strict"))
        except Exception:
            raise ValueError("corrupted_state")
        return _validate_state(data)

    def save(self, data):
        _validate_state(data)
        payload = json.dumps(data, sort_keys=True, allow_nan=False).encode()
        with self.lock:
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
            lock_fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                current = self._version_of(self._read_bytes())
                if current != self.version:
                    raise ConcurrentUpdate(
                        "state changed by another writer; refusing lost update")
                fd, tmp = tempfile.mkstemp(dir=d)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(payload)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, self.path)
                finally:
                    if os.path.exists(tmp):
                        os.unlink(tmp)
                self.version = self._version_of(payload)
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)


class Monitor:
    def __init__(self, state_path=None):
        self.store = PersistentState(state_path) if state_path else None
        self.state = self.store.load() if self.store else {
            "schema": 1, "refs": {}}
        self._apply_latch_markers()

    # -- latch markers: survive a failed main-state write + restart --
    def _marker_path(self, ref):
        safe = hashlib.sha256(ref.encode()).hexdigest()[:16]
        return self.store.path + f".latch-{safe}"

    def _apply_latch_markers(self):
        if not self.store:
            return
        d = os.path.dirname(os.path.abspath(self.store.path))
        base = os.path.basename(self.store.path) + ".latch-"
        if not os.path.isdir(d):
            return
        for name in os.listdir(d):
            if not name.startswith(base):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    marker = strict_json_loads(f.read())
                ref = marker["ref"]
            except Exception:
                raise ValueError("corrupted_latch_marker")
            rs = self.state["refs"].setdefault(
                ref, {"last_good": None, "latched": False,
                      "last_failure": None})
            rs["latched"] = True

    def _write_latch_marker(self, ref, cause):
        if not self.store:
            return
        with open(self._marker_path(ref), "w", encoding="utf-8") as f:
            json.dump({"ref": ref, "cause": cause}, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())

    def _persist(self, ref=None, cause="persistence_failure"):
        if not self.store:
            return
        try:
            self.store.save(self.state)
        except Exception:
            # Fail closed: latch in memory, persist a sidecar marker so a
            # restart stays latched, then surface the original failure.
            if ref is not None:
                rs = self.state["refs"].setdefault(
                    ref, {"last_good": None, "latched": False,
                          "last_failure": None})
                rs["latched"] = True
                self._write_latch_marker(ref, cause)
            raise

    def process(self, status_code, body, timestamp, ref,
                expected_commit, expected_tree=None, expected_format="json"):
        if not isinstance(ref, str) or not ref:
            return self._fail("integrity_error", "bad_ref", timestamp,
                              str(ref), latch=True)
        rs = self.state["refs"].setdefault(
            ref, {"last_good": None, "latched": False, "last_failure": None})
        if rs.get("latched"):
            return {"status": "integrity_error", "latched": True,
                    "duplicate_notification": True,
                    "snapshot": copy.deepcopy(rs["last_good"])}
        if (status_code is None or isinstance(status_code, bool)
                or not isinstance(status_code, int) or status_code != 200):
            latch = status_code in (401, 403)
            return self._fail("access_error", f"http_{status_code}",
                              timestamp, ref, latch=latch)
        if expected_format not in ("json",):
            return self._fail("parse_error", "format_not_allowed",
                              timestamp, ref)
        if isinstance(body, bytes):
            try:
                body = body.decode("utf-8", "strict")
            except Exception:
                return self._fail("parse_error", "bad_utf8", timestamp, ref)
        if not isinstance(body, str) or body.lstrip().startswith("#"):
            return self._fail("parse_error", "not_json", timestamp, ref)
        try:
            parsed = strict_json_loads(body)
        except Exception:
            return self._fail("parse_error", "malformed_json",
                              timestamp, ref)
        errors = validate_snapshot(parsed, expected_commit, expected_tree)
        if errors:
            return self._fail("integrity_error", ",".join(errors),
                              timestamp, ref, latch=True)
        parsed = canonical_snapshot(parsed)
        recovered = rs.get("last_failure") is not None
        if rs["last_good"] is None:
            status = "baseline_initialized"
        elif fingerprint(parsed) == fingerprint(rs["last_good"]):
            status = "unchanged"
        else:
            status = "changed"
        previous = (rs["last_good"], rs["last_failure"])
        rs["last_failure"] = None
        rs["last_good"] = copy.deepcopy(parsed)
        try:
            self._persist(ref=ref)
        except Exception:
            rs["last_good"], rs["last_failure"] = previous
            raise
        return {"status": status, "recovered": recovered,
                "duplicate_notification": False,
                "snapshot": copy.deepcopy(parsed)}

    def _fail(self, status, cause, timestamp, ref, latch=False):
        rs = self.state["refs"].setdefault(
            ref, {"last_good": None, "latched": False, "last_failure": None})
        fp = fingerprint({"status": status, "cause": cause, "ref": ref})
        dup = rs.get("last_failure") == fp
        rs["last_failure"] = fp
        if latch:
            rs["latched"] = True
        self._persist(ref=ref, cause=cause)
        if latch and self.store:
            self._write_latch_marker(ref, cause)
        return {"status": status, "cause": cause, "timestamp": timestamp,
                "ref": ref, "fingerprint": fp,
                "duplicate_notification": dup,
                "latched": rs.get("latched", False),
                "snapshot": copy.deepcopy(rs["last_good"])}

    def clear_latch(self, ref, clearance=None):
        """clearance must be a structured human record, never a boolean."""
        if not isinstance(clearance, dict):
            raise PermissionError("structured human clearance required")
        if clearance.get("ref") != ref:
            raise PermissionError("clearance ref mismatch")
        for k in ("human_id", "reason"):
            if not isinstance(clearance.get(k), str) or not clearance[k]:
                raise PermissionError(f"clearance missing {k}")
        try:
            ts = datetime.fromisoformat(
                str(clearance.get("cleared_at")).replace("Z", "+00:00"))
        except Exception:
            raise PermissionError("clearance cleared_at invalid")
        if ts.tzinfo is None:
            raise PermissionError("clearance cleared_at must be tz-aware")
        if ref in self.state["refs"]:
            self.state["refs"][ref]["latched"] = False
            self._persist(ref=ref, cause="clear_latch")
            if self.store and os.path.exists(self._marker_path(ref)):
                os.unlink(self._marker_path(ref))
