"""P0 rev4: fail-closed monitor state, stdlib only. Round-3 bounded repair.

External supervisor / write-gate contract (explicit, not implied):
- This module never grants write permission by itself. Callers that act on
  a snapshot MUST consult Monitor.write_permitted(ref) (and, in a real
  deployment, an external supervisor) before writing anywhere.
- Missing durable state is DENY, not a fresh start: a Monitor opened on a
  non-existent state file refuses to process (durable_state_missing) until
  initialize() is called with a supervisor gate that explicitly approves
  initialization. There is no automatic initialization granting writes.
  This is what closes the double-failure hole: "state and marker both
  failed to write, then restarted" is indistinguishable from "never
  initialized", and both deny.
- Uncertain durable state is DENY: after any persistence failure the
  instance is persistence-uncertain for its lifetime and
  write_permitted() is False, even if a later read looks clean.
- A stale instance (disk version moved since load) is DENY: process()
  re-checks the on-disk version before accepting anything.

Latch clearance:
- Disabled by default. clear_latch() always raises PermissionError unless
  the Monitor was constructed with a trusted out-of-band verifier callable
  clearance_verifier(clearance, context) -> True. A structured dict alone
  is never sufficient; no credentials are handled here.
- A clearance is bound to ref, the current incident fingerprint, a nonce,
  an expiry, and the exact scope "clear_latch:<ref>". Nonces of successful
  clearances are persisted; replay is rejected. Forged/expired/mis-scoped
  clearances are rejected before the verifier is consulted.

Crash boundaries (marker and state coordinated under one lock):
- Latching: marker file is written and fsynced (file + directory where
  supported) BEFORE the state file is replaced. Crash in between leaves a
  marker, so restart is latched (safe direction).
- Clearing: state (unlatched + consumed nonce) is replaced BEFORE the
  marker is removed, under the same lock. Crash in between leaves a
  marker, so restart re-latches and the consumed nonce blocks replay; a
  fresh clearance is required (safe direction).
- Double failure (marker and state both unwritable): PersistenceFailure
  propagates, the instance stays latched and persistence-uncertain, and a
  restart denies via the missing/uncertain-state rule above. No code in
  this module can guarantee a latch across a restart if nothing at all
  could be persisted; the supervisor contract above is the guarantee, and
  it is stated here rather than implied.
"""
import copy
import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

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


REF_KEYS = {"last_good", "latched", "last_failure",
            "incident_fingerprint", "used_clearance_nonces"}


def _empty_ref():
    return {"last_good": None, "latched": False, "last_failure": None,
            "incident_fingerprint": None, "used_clearance_nonces": []}


def _validate_state(data):
    if not isinstance(data, dict) or set(data) != {"schema", "refs"}:
        raise ValueError("corrupted_state")
    if type(data["schema"]) is not int or data["schema"] != 2:
        raise ValueError("corrupted_state")
    if not isinstance(data["refs"], dict):
        raise ValueError("corrupted_state")
    for ref, rs in data["refs"].items():
        if not isinstance(ref, str) or not ref or not isinstance(rs, dict):
            raise ValueError("corrupted_state")
        if set(rs) != REF_KEYS:
            raise ValueError("corrupted_state")
        if not isinstance(rs["latched"], bool):
            raise ValueError("corrupted_state")
        inc = rs["incident_fingerprint"]
        if inc is not None and not (
                isinstance(inc, str) and SHA256_RE.fullmatch(inc)):
            raise ValueError("corrupted_state")
        if rs["latched"] and inc is None:
            raise ValueError("corrupted_state")
        nonces = rs["used_clearance_nonces"]
        if not isinstance(nonces, list) or any(
                not isinstance(n, str) or not n for n in nonces) or \
                len(set(nonces)) != len(nonces):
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


class PersistenceFailure(RuntimeError):
    pass


def _fsync_dir(d):
    """fsync a directory where the platform supports it; else no-op."""
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # unsupported on this platform/filesystem; documented limit
    finally:
        os.close(fd)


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
        """Returns None when no durable state exists (deny, do not invent)."""
        raw = self._read_bytes()
        self.version = self._version_of(raw)
        if raw is None:
            return None
        try:
            data = strict_json_loads(raw.decode("utf-8", "strict"))
        except Exception:
            raise ValueError("corrupted_state")
        return _validate_state(data)

    def disk_version(self):
        return self._version_of(self._read_bytes())

    @contextmanager
    def locked(self):
        """One lock coordinating state AND latch-marker operations."""
        with self.lock:
            d = os.path.dirname(os.path.abspath(self.path))
            os.makedirs(d, exist_ok=True)
            lock_fd = os.open(self.path + ".lock", os.O_CREAT | os.O_RDWR)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                yield
            finally:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)

    def save_locked(self, data):
        """CAS save; caller must hold locked()."""
        _validate_state(data)
        payload = json.dumps(data, sort_keys=True, allow_nan=False).encode()
        current = self.disk_version()
        if current != self.version:
            raise ConcurrentUpdate(
                "state changed by another writer; refusing lost update")
        d = os.path.dirname(os.path.abspath(self.path))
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
        _fsync_dir(d)
        self.version = self._version_of(payload)

    def save(self, data):
        with self.locked():
            self.save_locked(data)


class Monitor:
    def __init__(self, state_path=None, clearance_verifier=None, clock=None):
        """clearance_verifier: trusted out-of-band callable or None.

        None (default) disables latch clearance entirely. clock: callable
        returning a tz-aware datetime, for expiry checks (tests inject it).
        """
        self.store = PersistentState(state_path) if state_path else None
        self.clearance_verifier = clearance_verifier
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._persistence_uncertain = False
        if self.store:
            loaded = self.store.load()
            self._durable_missing = loaded is None
            self.state = loaded if loaded is not None else {
                "schema": 2, "refs": {}}
        else:
            self._durable_missing = False  # explicit ephemeral mode
            self.state = {"schema": 2, "refs": {}}
        self._apply_latch_markers()

    # -- supervisor / write gate -------------------------------------------
    def initialize(self, supervisor_gate):
        """Create durable state ONLY on explicit supervisor approval.

        supervisor_gate(action, context) must return True. Without it, a
        missing state file stays deny. Returns True if initialized.
        """
        if not self.store or not self._durable_missing:
            return False
        if not callable(supervisor_gate) or supervisor_gate(
                "initialize_state", {"path": self.store.path}) is not True:
            raise PermissionError("supervisor approval required to initialize")
        with self.store.locked():
            if self.store.disk_version() is not None:
                raise ConcurrentUpdate("state appeared during initialization")
            self.store.version = None
            self.store.save_locked(self.state)
        self._durable_missing = False
        return True

    def write_permitted(self, ref):
        """The gate callers must consult before acting on a snapshot."""
        if self._persistence_uncertain or self._durable_missing:
            return False
        if self.store:
            try:
                if self.store.disk_version() != self.store.version:
                    return False  # stale instance
            except OSError:
                return False  # unreadable durable state is deny
        rs = self.state["refs"].get(ref)
        return bool(rs) and not rs["latched"] and rs["last_good"] is not None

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
        for name in sorted(os.listdir(d)):
            if not name.startswith(base):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    marker = strict_json_loads(f.read())
                if not isinstance(marker, dict) or set(marker) != {
                        "ref", "cause", "incident_fingerprint"}:
                    raise ValueError("corrupted_latch_marker")
                ref = marker["ref"]
                if not isinstance(ref, str) or not ref or \
                        not isinstance(marker["cause"], str) or \
                        not (isinstance(marker["incident_fingerprint"], str)
                             and SHA256_RE.fullmatch(
                                 marker["incident_fingerprint"])) or \
                        os.path.join(d, name) != self._marker_path(ref):
                    raise ValueError("corrupted_latch_marker")
            except ValueError:
                raise
            except Exception:
                raise ValueError("corrupted_latch_marker")
            rs = self.state["refs"].setdefault(ref, _empty_ref())
            rs["latched"] = True
            rs["incident_fingerprint"] = marker["incident_fingerprint"]
            # A marker with no durable state is still deny, never a
            # fresh start that happens to be latched.
            if self._durable_missing:
                pass

    def _write_latch_marker_locked(self, ref, cause, incident):
        with open(self._marker_path(ref), "w", encoding="utf-8") as f:
            json.dump({"ref": ref, "cause": cause,
                       "incident_fingerprint": incident}, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        _fsync_dir(os.path.dirname(os.path.abspath(self.store.path)))

    def _persist(self, ref=None, cause="persistence_failure", latch=False):
        """Persist state; when latching, marker first, same lock.

        Any failure: instance becomes persistence-uncertain (deny) and
        PersistenceFailure propagates. Never swallowed.
        """
        if not self.store:
            return
        if self._durable_missing:
            self._persistence_uncertain = True
            raise PersistenceFailure("durable_state_missing")
        try:
            with self.store.locked():
                if latch and ref is not None:
                    rs = self.state["refs"][ref]
                    self._write_latch_marker_locked(
                        ref, cause, rs["incident_fingerprint"])
                self.store.save_locked(self.state)
        except Exception as exc:
            self._persistence_uncertain = True
            if ref is not None:
                rs = self.state["refs"].setdefault(ref, _empty_ref())
                rs["latched"] = True
                if rs["incident_fingerprint"] is None:
                    rs["incident_fingerprint"] = fingerprint(
                        {"ref": ref, "cause": cause})
                # Best effort marker under the same lock; if this also
                # fails (double failure) the restart-side deny rule in
                # the module docstring is the guarantee, not this write.
                try:
                    with self.store.locked():
                        self._write_latch_marker_locked(
                            ref, cause, rs["incident_fingerprint"])
                except Exception:
                    pass
            raise PersistenceFailure(str(exc) or type(exc).__name__) from exc

    def _latch(self, ref, cause):
        rs = self.state["refs"].setdefault(ref, _empty_ref())
        rs["latched"] = True
        rs["incident_fingerprint"] = fingerprint(
            {"ref": ref, "cause": cause,
             "last_failure": rs.get("last_failure")})
        return rs

    def process(self, status_code, body, timestamp, ref,
                expected_commit, expected_tree=None, expected_format="json"):
        if not isinstance(ref, str) or not ref:
            return {"status": "integrity_error", "cause": "bad_ref",
                    "latched": True, "duplicate_notification": False,
                    "snapshot": None}
        if self._durable_missing:
            return {"status": "integrity_error",
                    "cause": "durable_state_missing", "latched": True,
                    "duplicate_notification": False, "snapshot": None}
        if self.store:
            try:
                disk = self.store.disk_version()
            except OSError as exc:
                self._persistence_uncertain = True
                raise PersistenceFailure(
                    "durable state unreadable; denying") from exc
            if disk != self.store.version:
                raise ConcurrentUpdate(
                    "stale instance: durable state changed since load")
        rs = self.state["refs"].setdefault(ref, _empty_ref())
        if rs.get("latched"):
            return {"status": "integrity_error", "latched": True,
                    "duplicate_notification": True,
                    "incident_fingerprint": rs["incident_fingerprint"],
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
        rs = self.state["refs"].setdefault(ref, _empty_ref())
        fp = fingerprint({"status": status, "cause": cause, "ref": ref})
        dup = rs.get("last_failure") == fp
        rs["last_failure"] = fp
        if latch:
            self._latch(ref, cause)
        self._persist(ref=ref, cause=cause, latch=latch)
        return {"status": status, "cause": cause, "timestamp": timestamp,
                "ref": ref, "fingerprint": fp,
                "duplicate_notification": dup,
                "latched": rs.get("latched", False),
                "incident_fingerprint": rs.get("incident_fingerprint"),
                "snapshot": copy.deepcopy(rs["last_good"])}

    def clear_latch(self, ref, clearance=None):
        """Disabled by default; see module docstring for the contract."""
        if self.clearance_verifier is None:
            raise PermissionError("latch clearance disabled by default")
        if not isinstance(ref, str) or not ref:
            raise PermissionError("bad ref")
        rs = self.state["refs"].get(ref)
        if not rs or not rs["latched"]:
            raise PermissionError("ref is not latched")
        required = {"ref", "incident_fingerprint", "nonce", "expires_at",
                    "scope", "human_id", "reason", "cleared_at"}
        if not isinstance(clearance, dict) or set(clearance) != required:
            raise PermissionError("clearance must be the exact record")
        if clearance["ref"] != ref:
            raise PermissionError("clearance ref mismatch")
        if clearance["scope"] != f"clear_latch:{ref}":
            raise PermissionError("clearance scope mismatch")
        if clearance["incident_fingerprint"] != rs["incident_fingerprint"]:
            raise PermissionError("clearance incident mismatch")
        nonce = clearance["nonce"]
        if not isinstance(nonce, str) or len(nonce) < 16:
            raise PermissionError("clearance nonce too weak")
        if nonce in rs["used_clearance_nonces"]:
            raise PermissionError("clearance replay rejected")
        for k in ("human_id", "reason"):
            if not isinstance(clearance[k], str) or not clearance[k]:
                raise PermissionError(f"clearance missing {k}")
        def _ts(v):
            try:
                t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            except Exception:
                raise PermissionError("clearance timestamp invalid")
            if t.tzinfo is None:
                raise PermissionError("clearance timestamp must be tz-aware")
            return t
        if _ts(clearance["expires_at"]) <= self._clock():
            raise PermissionError("clearance expired")
        _ts(clearance["cleared_at"])
        # Trusted out-of-band verification last; a dict alone never clears.
        if self.clearance_verifier(
                copy.deepcopy(clearance),
                {"ref": ref,
                 "incident_fingerprint": rs["incident_fingerprint"],
                 "scope": clearance["scope"]}) is not True:
            raise PermissionError("out-of-band verification failed")
        incident = rs["incident_fingerprint"]
        rs["latched"] = False
        rs["incident_fingerprint"] = None
        rs["used_clearance_nonces"] = rs["used_clearance_nonces"] + [nonce]
        if not self.store:
            return
        try:
            with self.store.locked():
                # State first, marker removal second, same lock: a crash
                # in between re-latches on restart and the consumed
                # nonce blocks replay of this clearance.
                self.store.save_locked(self.state)
                if os.path.exists(self._marker_path(ref)):
                    os.unlink(self._marker_path(ref))
                    _fsync_dir(os.path.dirname(
                        os.path.abspath(self.store.path)))
        except Exception as exc:
            rs["latched"] = True
            rs["incident_fingerprint"] = incident
            self._persistence_uncertain = True
            raise PersistenceFailure(str(exc)) from exc
