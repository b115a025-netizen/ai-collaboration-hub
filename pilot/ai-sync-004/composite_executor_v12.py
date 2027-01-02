"""ai-sync-004 integration v12: composite post-verification (案B).

Premise (measured 2027-01-02, v10/v11): neither list_commits nor
get_commit (detail=stats) returns parents on the currently available
GitHub MCP route. v9 degraded mode required parent == expected_head,
so on the real route its post-verification would always latch
(safe, but unusable). v12 redesigns ONLY the post-verification to a
composite of what is actually observable:

  - head series from list_commits (newest first),
  - changed-file list from get_commit files,
  - tree / file state pinned to a commit SHA (path, size, git blob
    SHA-1, and SHA256 computed from fetched content),
  - message fingerprint trailer (author/committer are NOT evidence).

Parent absence is never filled in by estimation. Series adjacency
(post series[1] == expected_head) is treated as evidence, NOT as a
parent proof: list ordering is not a parent relation (merge commits,
history rewrite, timestamp ordering can all break the equivalence).
This verification is strictly weaker than v9's parent check; the
design doc enumerates what can slip through. TOCTOU is still not
closed; a competitor commit in the residual window is detected
after the fact and latched, never auto-retried or auto-rolled back.

Simulation only: the bundled transport is in-memory and exposes no
parents field at all, mirroring the measured route. No real GitHub
write exists in this package. Self-test passage is not adoption or
formal approval; independent review is pending.
"""
import copy
import hashlib
import json
import os
import re
import threading
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

HEAD_RE = re.compile(r"[0-9a-f]{40}")
SHA256_RE = re.compile(r"[0-9a-f]{64}")
BLOB_RE = re.compile(r"[0-9a-f]{40}")
_LABEL_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_TRAILER_RE = re.compile(r"Plan-Fingerprint: ([0-9a-f]{64})")

MAX_FILES = 64
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 4_000_000
MAX_TREE_ENTRIES = 10_000
MAX_SERIES = 50
SERIES_WINDOW = 5  # commits observed pre-write (incl. expected head)
MAX_LATCH_TTL = timedelta(hours=24)


class AmbiguousTransportError(Exception):
    """Unconditional write failed; may or may not have landed."""


@dataclass
class CompositeResult:
    status: str
    reasons: tuple = ()
    plan_fingerprint: object = None
    new_head: object = None
    # 1 = one write call landed/attempted, 0 = provably none,
    # None = unknown (ambiguous transport failure).
    writes_attempted: object = 0
    latch_id: object = None
    mode: str = "degraded_composite_no_parent"


# ------------------------------------------------------------------
# validation helpers (strict types; bool is never an int here)
# ------------------------------------------------------------------

def _is_head(v):
    return type(v) is str and HEAD_RE.fullmatch(v) is not None


def _valid_label(v):
    return type(v) is str and _LABEL_RE.fullmatch(v) is not None


def valid_path(p):
    if type(p) is not str or not p or len(p) > 512:
        return False
    if p != unicodedata.normalize("NFC", p):
        return False
    if "\\" in p or p.startswith("/") or p.endswith("/"):
        return False
    if any(ord(c) < 0x20 or ord(c) == 0x7f for c in p):
        return False
    parts = p.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _validate_files(files):
    """Return {path: bytes} or None. Create-new only."""
    if type(files) is not dict or not files or len(files) > MAX_FILES:
        return None
    out = {}
    total = 0
    for path, content in files.items():
        if not valid_path(path) or path in out:
            return None
        if type(content) is str:
            content = content.encode("utf-8")
        if type(content) is not bytes or len(content) > MAX_FILE_BYTES:
            return None
        total += len(content)
        if total > MAX_TOTAL_BYTES:
            return None
        out[path] = content
    return out


def manifest_of(files):
    return {
        p: {"size": len(c), "sha256": hashlib.sha256(c).hexdigest()}
        for p, c in sorted(files.items())
    }


def plan_fingerprint(expected_head, files):
    canon = json.dumps(
        {"expected_head": expected_head, "manifest": manifest_of(files)},
        sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canon).hexdigest()


def extract_fingerprint(message):
    """Strict trailer extraction.

    Exactly one trailer line, as the final line of the message,
    exact format. Anything else (zero, multiple, mid-message,
    substring, wrong case) returns None. A copied trailer is
    indistinguishable from a genuine one; see design doc limits.
    """
    if type(message) is not str or not message or len(message) > 4096:
        return None
    if "\r" in message:
        return None
    lines = message.split("\n")
    hits = [ln for ln in lines if "Plan-Fingerprint" in ln]
    if len(hits) != 1:
        return None
    m = _TRAILER_RE.fullmatch(lines[-1])
    if m is None or hits[0] is not lines[-1]:
        return None
    return m.group(1)


# ------------------------------------------------------------------
# observable-state validation (transport returns are untrusted)
# ------------------------------------------------------------------

def _valid_series(series):
    """list_commits shape: [{sha, message, author_login}, ...]."""
    if type(series) is not list or not series or len(series) > MAX_SERIES:
        return None
    out = []
    seen = set()
    for entry in series:
        if type(entry) is not dict:
            return None
        if set(entry) != {"sha", "message", "author_login"}:
            return None
        if not _is_head(entry["sha"]) or entry["sha"] in seen:
            return None
        if type(entry["message"]) is not str or len(entry["message"]) > 4096:
            return None
        if type(entry["author_login"]) is not str or \
                len(entry["author_login"]) > 128:
            return None
        seen.add(entry["sha"])
        out.append(dict(entry))
    return out


def _valid_commit_files(resp, sha):
    """get_commit shape. Completeness must be proven, not assumed:
    the adapter must set files_complete to exactly True after
    fetching every page; missing/False/other means unverifiable."""
    if type(resp) is not dict:
        return None
    if set(resp) != {"sha", "files", "files_complete"}:
        return None
    if resp["sha"] != sha or resp["files_complete"] is not True:
        return None
    files = resp["files"]
    if type(files) is not list or len(files) > MAX_TREE_ENTRIES:
        return None
    out = []
    seen = set()
    for entry in files:
        if type(entry) is not dict:
            return None
        if set(entry) != {"filename", "status"}:
            return None
        if not valid_path(entry["filename"]):
            return None
        if entry["status"] not in ("added", "modified", "removed",
                                    "renamed", "copied", "changed",
                                    "unchanged"):
            return None
        if entry["filename"] in seen:
            return None
        seen.add(entry["filename"])
        out.append((entry["filename"], entry["status"]))
    return out


def _valid_tree(resp, sha):
    """Tree pinned to a commit: {commit, entries:{path:{size, blob,
    sha256}}}. sha256 is computed by the adapter from fetched
    content; blob SHA-1 alone never substitutes for it. An entry
    without a valid sha256 makes the whole tree unverifiable."""
    if type(resp) is not dict or set(resp) != {"commit", "entries"}:
        return None
    if resp["commit"] != sha:
        return None
    entries = resp["entries"]
    if type(entries) is not dict or len(entries) > MAX_TREE_ENTRIES:
        return None
    out = {}
    for path, meta in entries.items():
        if not valid_path(path) or type(meta) is not dict:
            return None
        if set(meta) != {"size", "blob", "sha256"}:
            return None
        if type(meta["size"]) is not int or meta["size"] < 0:
            return None
        if type(meta["blob"]) is not str or \
                BLOB_RE.fullmatch(meta["blob"]) is None:
            return None
        if type(meta["sha256"]) is not str or \
                SHA256_RE.fullmatch(meta["sha256"]) is None:
            return None
        out[path] = dict(meta)
    return out


def _tree_diff(pre, post):
    added = {p: post[p] for p in post if p not in pre}
    removed = {p for p in pre if p not in post}
    modified = {p for p in pre if p in post and pre[p] != post[p]}
    return added, removed, modified


# ------------------------------------------------------------------
# executor
# ------------------------------------------------------------------

class CompositeExecutor:
    """Degraded executor with composite (parentless) post-verify.

    Latch state is held in memory and, if latch_path is given,
    persisted as JSON via atomic replace + fsync. A corrupt or
    unreadable latch file denies everything (fail-closed); a
    deleted latch file cannot be detected from inside (documented
    limit, same class as v4 journal+anchor deletion).
    """

    def __init__(self, latch_path=None, clock=None):
        self._lock = threading.RLock()
        self._latch_path = latch_path
        self._clock = clock  # callable -> aware datetime, or None
        self._latch = None    # {"latch_id", "plan_fingerprint", ...}
        self._used_attestations = set()
        self._latch_counter = 0
        self._latch_corrupt = False
        if latch_path is not None:
            self._load_latch()

    # -- latch persistence -------------------------------------------
    def _load_latch(self):
        try:
            with open(self._latch_path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return
        except OSError:
            self._latch_corrupt = True
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            self._latch_corrupt = True
            return
        if type(data) is not dict or set(data) != {
                "latch", "used_attestations", "latch_counter"}:
            self._latch_corrupt = True
            return
        latch = data["latch"]
        if latch is not None:
            if type(latch) is not dict or set(latch) != {
                    "latch_id", "plan_fingerprint", "submitter",
                    "reason"}:
                self._latch_corrupt = True
                return
            if not _valid_label(latch["latch_id"]) or \
                    type(latch["plan_fingerprint"]) is not str or \
                    SHA256_RE.fullmatch(latch["plan_fingerprint"]) is None or \
                    not _valid_label(latch["submitter"]) or \
                    type(latch["reason"]) is not str:
                self._latch_corrupt = True
                return
        used = data["used_attestations"]
        if type(used) is not list or \
                not all(_valid_label(u) for u in used):
            self._latch_corrupt = True
            return
        if type(data["latch_counter"]) is not int or \
                data["latch_counter"] < 0:
            self._latch_corrupt = True
            return
        self._latch = latch
        self._used_attestations = set(used)
        self._latch_counter = data["latch_counter"]

    def _persist_latch(self):
        if self._latch_path is None:
            return True
        data = json.dumps({
            "latch": self._latch,
            "used_attestations": sorted(self._used_attestations),
            "latch_counter": self._latch_counter,
        }, sort_keys=True).encode("utf-8")
        tmp = self._latch_path + ".tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self._latch_path)
            dir_fd = os.open(os.path.dirname(
                os.path.abspath(self._latch_path)), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            return False
        return True

    def _now(self):
        if self._clock is None:
            return datetime.now(timezone.utc)
        try:
            now = self._clock()
        except Exception:
            return None
        if type(now) is not datetime or now.tzinfo is None:
            return None
        return now

    def _set_latch(self, fingerprint, submitter, reason):
        self._latch_counter += 1
        latch_id = "latch-v12-%d" % self._latch_counter
        self._latch = {"latch_id": latch_id,
                       "plan_fingerprint": fingerprint,
                       "submitter": submitter, "reason": reason}
        # Persistence failure keeps the in-memory latch; restart
        # loss in that case is a documented limit.
        self._persist_latch()
        return latch_id

    # -- transport reads (all untrusted, never raise out) ------------
    @staticmethod
    def _read_series(transport, limit=SERIES_WINDOW):
        try:
            return _valid_series(transport.list_commits(limit))
        except Exception:
            return None

    @staticmethod
    def _read_tree(transport, sha):
        try:
            return _valid_tree(transport.tree_snapshot(sha), sha)
        except Exception:
            return None

    @staticmethod
    def _read_commit_files(transport, sha):
        try:
            return _valid_commit_files(transport.get_commit_files(sha), sha)
        except Exception:
            return None

    # -- main entry ----------------------------------------------------
    def execute(self, files, expected_head, *, transport, submitter,
                approver):
        with self._lock:
            try:
                return self._execute(files, expected_head, transport,
                                     submitter, approver)
            except Exception:
                # Last-resort fail-closed: never leak, never retry.
                fp = None
                try:
                    norm = _validate_files(files)
                    if norm is not None and _is_head(expected_head):
                        fp = plan_fingerprint(expected_head, norm)
                except Exception:
                    pass
                latch_id = None
                if fp is not None and _valid_label(submitter) and \
                        self._latch is None:
                    latch_id = self._set_latch(fp, submitter,
                                               "internal_error")
                return CompositeResult("latched_internal_error",
                                       ("internal_error",), fp,
                                       writes_attempted=None,
                                       latch_id=latch_id)

    def _execute(self, files, expected_head, transport, submitter,
                 approver):
        norm = _validate_files(files)
        if norm is None or not _is_head(expected_head) or \
                not _valid_label(submitter) or \
                not _valid_label(approver) or submitter == approver:
            return CompositeResult("denied_invalid_input",
                                   ("invalid_input",))
        fp = plan_fingerprint(expected_head, norm)
        if self._latch_corrupt:
            return CompositeResult("denied_latch_corrupt",
                                   ("latch_state_corrupt",), fp)
        if self._latch is not None:
            return CompositeResult("denied_latched",
                                   ("open_latch",), fp,
                                   latch_id=self._latch["latch_id"])
        try:
            supports_cas = transport.supports_cas
        except Exception:
            supports_cas = None
        if supports_cas is not False:
            # CAS-capable (or unknown) transport: use v6, not degraded.
            return CompositeResult("denied_use_cas_executor",
                                   ("transport_cas_capability_not_false",),
                                   fp)

        # (1) Gate observation. Series is read again after the tree
        # so a head move during the tree read cannot mix snapshots.
        pre_series = self._read_series(transport)
        if pre_series is None or pre_series[0]["sha"] != expected_head:
            return CompositeResult("denied_pre_write",
                                   ("gate_head_mismatch_or_unreadable",),
                                   fp)
        pre_tree = self._read_tree(transport, expected_head)
        if pre_tree is None or \
                self._read_series(transport) != pre_series:
            return CompositeResult("denied_pre_write",
                                   ("gate_tree_unreadable_or_moved",), fp)
        if any(p in pre_tree for p in norm):
            return CompositeResult("denied_pre_write",
                                   ("target_path_exists",), fp)

        # (2) Re-observe immediately before writing. Any drift:
        # zero writes, no latch (we wrote nothing), new plan +
        # new approval required.
        series2 = self._read_series(transport)
        tree2 = self._read_tree(transport, expected_head)
        series3 = self._read_series(transport)
        if series2 != pre_series or tree2 != pre_tree or \
                series3 != pre_series:
            return CompositeResult("denied_pre_write_head_moved",
                                   ("pre_write_state_moved",), fp)

        # (3) Exactly one unconditional write. No retry, ever.
        message = "ai-sync-004 composite submission\n\n" \
                  "Plan-Fingerprint: " + fp
        try:
            new_head = transport.unconditional_create(
                dict(norm), message)
        except Exception:
            latch_id = self._set_latch(fp, submitter,
                                       "transport_ambiguous")
            return CompositeResult("latched_transport_ambiguous",
                                   ("write_outcome_unknown",), fp,
                                   writes_attempted=None,
                                   latch_id=latch_id)
        if not _is_head(new_head) or new_head == expected_head:
            latch_id = self._set_latch(fp, submitter, "bad_returned_head")
            return CompositeResult("latched_post_verify_mismatch",
                                   ("bad_returned_head",), fp,
                                   writes_attempted=1,
                                   latch_id=latch_id)

        # (4) Composite post-verification. Every leg must hold;
        # any mismatch or unverifiable leg latches.
        reasons = self._post_verify(transport, norm, expected_head,
                                    new_head, pre_series, pre_tree, fp)
        if reasons:
            latch_id = self._set_latch(fp, submitter,
                                       "post_verify_mismatch")
            return CompositeResult("latched_post_verify_mismatch",
                                   tuple(reasons), fp,
                                   new_head=new_head,
                                   writes_attempted=1,
                                   latch_id=latch_id)
        return CompositeResult("committed_composite", (), fp,
                               new_head=new_head, writes_attempted=1)

    def _post_verify(self, transport, files, expected_head, new_head,
                     pre_series, pre_tree, fp):
        reasons = []
        manifest = manifest_of(files)

        # One extra entry so the pre-write tail fits below the new
        # head even when history exceeds the observation window.
        post_series = self._read_series(transport, SERIES_WINDOW + 1)
        if post_series is None:
            return ["post_series_unreadable"]
        # Leg A: returned head is the observed head.
        if post_series[0]["sha"] != new_head:
            reasons.append("head_not_returned_head")
        # Leg B: expected head is the next entry in the observed
        # series, and the observed tail below it is unchanged.
        # Evidence only -- NOT a parent proof (see module docstring).
        if len(post_series) < 2 or post_series[1]["sha"] != expected_head:
            reasons.append("series_adjacency_mismatch")
        else:
            tail = post_series[1:1 + len(pre_series)]
            if tail != pre_series:
                reasons.append("series_tail_changed")
        # Leg C: fingerprint trailer on the head commit message.
        # Author/committer deliberately not consulted.
        if extract_fingerprint(post_series[0]["message"]) != fp:
            reasons.append("fingerprint_trailer_mismatch")
        # Leg D: changed-file set exactly the manifest, all added.
        changed = self._read_commit_files(transport, new_head)
        if changed is None:
            reasons.append("commit_files_unverifiable")
        elif sorted(changed) != sorted(
                (p, "added") for p in manifest):
            reasons.append("changed_file_set_mismatch")
        # Leg E: tree diff exactly the manifest additions with
        # size+SHA256 match; nothing removed or modified.
        post_tree = self._read_tree(transport, new_head)
        if post_tree is None:
            reasons.append("post_tree_unverifiable")
        else:
            added, removed, modified = _tree_diff(pre_tree, post_tree)
            if removed:
                reasons.append("tree_removed_paths")
            if modified:
                reasons.append("tree_modified_paths")
            if set(added) != set(manifest):
                reasons.append("tree_added_set_mismatch")
            else:
                for path, meta in manifest.items():
                    got = added[path]
                    if got["size"] != meta["size"] or \
                            got["sha256"] != meta["sha256"]:
                        reasons.append("tree_content_mismatch")
                        break
        # Leg F: head/series still unchanged after the reads above
        # (mixed-snapshot guard).
        series_again = self._read_series(transport, SERIES_WINDOW + 1)
        if series_again != post_series:
            reasons.append("head_moved_during_verify")
        return reasons

    # -- latch clearing ------------------------------------------------
    def clear_latch(self, attestation, *, verifier):
        """Human attestation only. The latched plan stays terminal;
        clearing only permits future, newly approved plans."""
        with self._lock:
            if self._latch_corrupt or self._latch is None:
                return CompositeResult("denied_no_open_latch",
                                       ("no_open_latch",))
            latch = self._latch
            now = self._now()
            ok = type(attestation) is dict and set(attestation) == {
                "attestation_id", "latch_id", "plan_fingerprint",
                "decision", "attester", "issued_at", "expires_at"}
            if ok:
                issued = attestation["issued_at"]
                expires = attestation["expires_at"]
                ok = (
                    _valid_label(attestation["attestation_id"])
                    and attestation["attestation_id"]
                        not in self._used_attestations
                    and attestation["latch_id"] == latch["latch_id"]
                    and attestation["plan_fingerprint"]
                        == latch["plan_fingerprint"]
                    and attestation["decision"] == "resume_degraded"
                    and _valid_label(attestation["attester"])
                    and attestation["attester"] != latch["submitter"]
                    and type(issued) is datetime
                    and issued.tzinfo is not None
                    and type(expires) is datetime
                    and expires.tzinfo is not None
                    and now is not None
                    and issued <= now < expires
                    and expires - issued <= MAX_LATCH_TTL
                )
            if ok:
                try:
                    ok = verifier(attestation) is True
                except Exception:
                    ok = False
            if not ok:
                return CompositeResult("denied_latch_clear",
                                       ("attestation_rejected",),
                                       latch["plan_fingerprint"],
                                       latch_id=latch["latch_id"])
            self._used_attestations.add(attestation["attestation_id"])
            self._latch = None
            if not self._persist_latch():
                # In-memory cleared but not durable: fail closed by
                # restoring the latch rather than risking divergence.
                self._latch = latch
                return CompositeResult("denied_latch_clear",
                                       ("latch_persist_failed",),
                                       latch["plan_fingerprint"],
                                       latch_id=latch["latch_id"])
            return CompositeResult("latch_cleared", (),
                                   latch["plan_fingerprint"],
                                   latch_id=latch["latch_id"])


# ------------------------------------------------------------------
# simulation transport (mirrors the measured route: NO parents)
# ------------------------------------------------------------------

def _blob_sha1(content):
    header = b"blob " + str(len(content)).encode() + b"\x00"
    return hashlib.sha1(header + content).hexdigest()


class SimulatedCompositeRepo:
    """In-memory unconditional transport. SIMULATION ONLY.

    Exposes exactly the observable surface measured in v10/v11:
    list_commits (sha/message/author_login, newest first),
    get_commit_files (filename/status + completeness flag),
    tree_snapshot pinned to a commit. There is deliberately no
    parents field anywhere. ``race_hook`` runs inside create before
    applying. ``fail_mode`` in {None, "before_commit_raise",
    "after_commit_raise", "extra_file", "delete_other",
    "modify_other", "missing_file", "lie_success",
    "no_attribution", "wrong_fingerprint", "incomplete_files",
    "modify_target_status"}.
    """

    supports_cas = False

    def __init__(self, head, files=None, author_login="sim-user"):
        if not _is_head(head):
            raise ValueError("bad initial head")
        self._lock = threading.RLock()
        self._author = author_login
        self._counter = 0
        self.create_calls = 0
        self.fail_mode = None
        self.race_hook = None
        # commits: list newest-first of dicts; trees by sha.
        self._commits = [{"sha": head, "message": "initial",
                          "author_login": author_login}]
        self._trees = {head: dict(files or {})}
        self._changed = {head: []}

    @property
    def head(self):
        return self._commits[0]["sha"]

    def _advance(self, new_files, message, changed):
        self._counter += 1
        digest = hashlib.sha256(
            (self.head + message + str(self._counter)).encode()
        ).hexdigest()[:40]
        self._commits.insert(0, {"sha": digest, "message": message,
                                 "author_login": self._author})
        self._trees[digest] = new_files
        self._changed[digest] = changed
        return digest

    # observable reads ------------------------------------------------
    def list_commits(self, limit):
        with self._lock:
            return copy.deepcopy(self._commits[:limit])

    def get_commit_files(self, sha):
        with self._lock:
            if sha not in self._changed:
                raise KeyError(sha)
            return {"sha": sha,
                    "files": [{"filename": p, "status": s}
                              for p, s in self._changed[sha]],
                    "files_complete":
                        self.fail_mode != "incomplete_files"}

    def tree_snapshot(self, sha):
        with self._lock:
            if sha not in self._trees:
                raise KeyError(sha)
            return {"commit": sha, "entries": {
                p: {"size": len(c), "blob": _blob_sha1(c),
                    "sha256": hashlib.sha256(c).hexdigest()}
                for p, c in self._trees[sha].items()}}

    # writes ------------------------------------------------------------
    def unconditional_create(self, files, message):
        with self._lock:
            self.create_calls += 1
            if self.race_hook is not None:
                hook, self.race_hook = self.race_hook, None
                hook(self)
            if self.fail_mode == "before_commit_raise":
                raise AmbiguousTransportError("simulated pre-commit")
            if self.fail_mode == "lie_success":
                return "f" * 40
            current = dict(self._trees[self.head])
            changed = []
            items = sorted(files.items())
            if self.fail_mode == "missing_file":
                items = items[:1]
            for path, content in items:
                status = "modified" if path in current else "added"
                if self.fail_mode == "modify_target_status":
                    status = "modified"
                current[path] = content
                changed.append((path, status))
            if self.fail_mode == "extra_file":
                current["pilot/ai-sync-004/extra.txt"] = b"extra\n"
                changed.append(("pilot/ai-sync-004/extra.txt", "added"))
            if self.fail_mode == "delete_other":
                for path in sorted(current):
                    if path not in files:
                        del current[path]
                        changed.append((path, "removed"))
                        break
            if self.fail_mode == "modify_other":
                for path in sorted(current):
                    if path not in files:
                        current[path] = b"tampered\n"
                        changed.append((path, "modified"))
                        break
            msg = message
            if self.fail_mode == "no_attribution":
                msg = "ai-sync-004 composite submission"
            if self.fail_mode == "wrong_fingerprint":
                msg = "submission\n\nPlan-Fingerprint: " + "0" * 64
            new_head = self._advance(current, msg, changed)
            if self.fail_mode == "after_commit_raise":
                raise AmbiguousTransportError("simulated post-commit")
            return new_head

    def external_commit(self, path, content, message="external"):
        """Another actor landing a commit (competitor)."""
        with self._lock:
            current = dict(self._trees[self.head])
            status = "modified" if path in current else "added"
            current[path] = content
            return self._advance(current, message, [(path, status)])
