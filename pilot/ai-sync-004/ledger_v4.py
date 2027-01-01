"""Persistent append-only ledger for ai-sync-004 integration v4.

Stdlib only, local file. Design (fail-closed):

- Entries are append-only JSON lines with a hash chain:
  hash = H(prev_hash || canonical(seq, type, data)). With a trusted
  ledger_key, H is HMAC-SHA256; without a key it is plain SHA-256,
  which detects accidental corruption and naive edits but NOT a
  knowledgeable attacker with write access who recomputes the chain.
- Every mutation rewrites the file atomically (temp file in the same
  directory + fsync + os.replace + directory fsync), so a crash or
  write failure never leaves a torn ledger: either the old or the new
  complete file is present.
- A transaction holds an exclusive flock on "<path>.lock" for its
  whole duration and reloads state from disk at entry, so concurrent
  processes on the same local filesystem are serialized and see each
  other's committed entries. flock is advisory and local-filesystem
  only; it does not protect against a writer that ignores the lock,
  nor reliably on all network filesystems.
- Any load/verify failure (bad JSON, broken chain, wrong seq, unknown
  type, truncation to a non-entry boundary, anchor mismatch) raises
  LedgerCorrupt. Callers must deny and must NOT repair/overwrite.
- v4 external anchor: when anchor_path is given, every committed
  append atomically records (seq, head) in the anchor file
  (anchor_v4.AnchorStore), and every load requires EXACT equality
  with the anchor. Whole-file deletion, prefix rollback, a missing
  anchor over a non-empty ledger, a tampered anchor, and a ledger
  ahead of the anchor (crash between the two writes, or forged
  appends) all raise LedgerCorrupt and deny until a human reconciles
  externally; nothing auto-repairs or silently re-anchors. The
  anchor only helps if stored where the ledger's attacker/accident
  cannot also rewrite it; rolling back ledger AND anchor together
  (or deleting both before any entry) is undetectable. See
  anchor_v4.py. Legacy expected_head/expected_min_seq pinning is
  retained in addition.
"""
import copy
import fcntl
import hashlib
import hmac
import json
import os
import tempfile
import threading

from anchor_v4 import AnchorCorrupt, AnchorStore, AnchorWriteFailure

GENESIS = "0" * 64
ENTRY_TYPES = {"pending_registered", "pending_cleared", "processed"}


class LedgerError(Exception):
    pass


class LedgerCorrupt(LedgerError):
    pass


class LedgerWriteFailure(LedgerError):
    pass


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


class Ledger:
    """One ledger file. Not thread-safe by itself across instances;
    use transaction() which takes the file lock. A per-instance lock
    also serializes threads sharing this object."""

    def __init__(self, path, key=None, expected_head=None,
                 expected_min_seq=0, anchor_path=None, anchor_key=None):
        if not isinstance(path, str) or not path:
            raise ValueError("ledger path required")
        if key is not None and not isinstance(key, (bytes, bytearray)):
            raise ValueError("ledger key must be bytes or None")
        if expected_head is not None and not (
                isinstance(expected_head, str)
                and len(expected_head) == 64
                and all(c in "0123456789abcdef" for c in expected_head)):
            raise ValueError("expected_head must be 64 lowercase hex")
        if isinstance(expected_min_seq, bool) or not isinstance(
                expected_min_seq, int) or expected_min_seq < 0:
            raise ValueError("expected_min_seq must be int >= 0")
        self.path = path
        self.key = bytes(key) if key is not None else None
        self.expected_head = expected_head
        self.expected_min_seq = expected_min_seq
        if anchor_path is not None:
            if not isinstance(anchor_path, str) or not anchor_path:
                raise ValueError("anchor_path must be non-empty str")
            if os.path.abspath(anchor_path) == os.path.abspath(path):
                raise ValueError("anchor_path must differ from ledger path")
            self._anchor = AnchorStore(anchor_path, key=anchor_key)
        elif anchor_key is not None:
            raise ValueError("anchor_key without anchor_path")
        else:
            self._anchor = None
        self._anchor_state = None  # (seq, head) seen at load, or None
        self._thread_lock = threading.Lock()
        self._entries = None      # loaded inside transaction
        self._lock_fd = None

    # -- hashing ------------------------------------------------------
    def _entry_hash(self, prev, seq, etype, data):
        payload = prev.encode("ascii") + b"\n" + _canonical(
            {"seq": seq, "type": etype, "data": data})
        if self.key is not None:
            return hmac.new(self.key, payload, hashlib.sha256).hexdigest()
        return hashlib.sha256(payload).hexdigest()

    # -- load / verify --------------------------------------------------
    def _load(self):
        """Return verified entries list. Missing file = empty ledger
        (subject to anchor checks). Anything else malformed raises."""
        try:
            with open(self.path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            raw = b""
        except OSError as exc:
            raise LedgerCorrupt(f"ledger unreadable: {exc!r}")
        entries = []
        if raw:
            if not raw.endswith(b"\n"):
                raise LedgerCorrupt("ledger truncated (no final newline)")
            prev = GENESIS
            for i, line in enumerate(raw.split(b"\n")[:-1], start=1):
                try:
                    entry = json.loads(line.decode("utf-8", "strict"))
                except Exception:
                    raise LedgerCorrupt(f"ledger line {i} not valid JSON")
                if not isinstance(entry, dict) or set(entry) != {
                        "seq", "type", "data", "prev", "hash"}:
                    raise LedgerCorrupt(f"ledger line {i} bad shape")
                if entry["seq"] != i or isinstance(entry["seq"], bool):
                    raise LedgerCorrupt(f"ledger line {i} bad seq")
                if entry["type"] not in ENTRY_TYPES:
                    raise LedgerCorrupt(f"ledger line {i} unknown type")
                if not isinstance(entry["data"], dict):
                    raise LedgerCorrupt(f"ledger line {i} data not object")
                if entry["prev"] != prev:
                    raise LedgerCorrupt(f"ledger line {i} prev mismatch")
                expect = self._entry_hash(prev, i, entry["type"],
                                          entry["data"])
                if not hmac.compare_digest(str(entry["hash"]), expect):
                    raise LedgerCorrupt(f"ledger line {i} hash mismatch")
                prev = entry["hash"]
                entries.append(entry)
        head = entries[-1]["hash"] if entries else GENESIS
        if len(entries) < self.expected_min_seq:
            raise LedgerCorrupt("ledger shorter than anchored min seq "
                                "(deleted or truncated?)")
        if self.expected_head is not None and not hmac.compare_digest(
                head, self.expected_head):
            raise LedgerCorrupt("ledger head != anchored expected head")
        if self._anchor is not None:
            try:
                anchored = self._anchor.read()
            except AnchorCorrupt as exc:
                raise LedgerCorrupt(f"anchor corrupt: {exc}")
            self._anchor_state = anchored
            if anchored is None:
                if entries:
                    raise LedgerCorrupt(
                        "anchor missing over non-empty ledger "
                        "(anchor deleted?)")
                # Fresh pair (no ledger entries, no anchor yet): the
                # genesis anchor is written on first append. Deleting
                # both files in this state is undetectable (limit).
            elif anchored != (len(entries), head):
                raise LedgerCorrupt(
                    f"ledger (seq={len(entries)}) != anchor "
                    f"(seq={anchored[0]}): deleted, rolled back, "
                    "ahead of anchor, or anchor tampered")
        return entries

    def head(self):
        entries = self._entries if self._entries is not None else self._load()
        return entries[-1]["hash"] if entries else GENESIS

    # -- atomic write ---------------------------------------------------
    def _atomic_write(self, entries):
        raw = b"".join(_canonical(e) + b"\n" for e in entries)
        directory = os.path.dirname(os.path.abspath(self.path))
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ledger-",
                                       suffix=".tmp")
            with os.fdopen(fd, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            tmp = None
            dfd = os.open(directory, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise LedgerWriteFailure(f"ledger write failed: {exc!r}")
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    # -- transaction ------------------------------------------------------
    def transaction(self):
        return _Transaction(self)

    def _begin(self):
        self._thread_lock.acquire()
        try:
            lock_path = self.path + ".lock"
            # If the lock file is unlinked/recreated while we wait,
            # flock on the old inode would not exclude a holder of
            # the new inode. Verify identity after locking; retry.
            for _ in range(10):
                self._lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR,
                                        0o600)
                fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
                try:
                    st_path = os.stat(lock_path)
                except OSError:
                    st_path = None
                st_fd = os.fstat(self._lock_fd)
                if st_path is not None and (st_path.st_ino, st_path.st_dev) \
                        == (st_fd.st_ino, st_fd.st_dev):
                    break
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
                self._lock_fd = None
            else:
                raise LedgerCorrupt("ledger lock file unstable")
            self._entries = self._load()   # reload under lock
        except LedgerError:
            self._end()
            raise
        except OSError as exc:
            # Missing directory, permission, etc.: fail closed as
            # corruption/unavailability, never leak a raw exception
            # into a caller that might proceed without the ledger.
            self._end()
            raise LedgerCorrupt(f"ledger unavailable: {exc!r}")
        except BaseException:
            self._end()
            raise

    def _end(self):
        self._entries = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
                os.close(self._lock_fd)
            except OSError:
                pass
            self._lock_fd = None
        if self._thread_lock.locked():
            self._thread_lock.release()

    def append(self, etype, data):
        """Append one entry inside a transaction. On write failure the
        in-memory view is NOT advanced and LedgerWriteFailure raises:
        the caller must deny and must not claim the entry recorded."""
        if self._entries is None:
            raise LedgerError("append outside transaction")
        if etype not in ENTRY_TYPES or not isinstance(data, dict):
            raise LedgerError("bad entry")
        data = copy.deepcopy(data)
        # Data must round-trip through canonical JSON exactly, or the
        # hash verified on reload would differ from what we computed.
        if json.loads(_canonical(data).decode("ascii")) != data:
            raise LedgerError("entry data not JSON-canonical")
        prev = self._entries[-1]["hash"] if self._entries else GENESIS
        seq = len(self._entries) + 1
        entry = {"seq": seq, "type": etype, "data": data, "prev": prev,
                 "hash": self._entry_hash(prev, seq, etype, data)}
        self._atomic_write(self._entries + [entry])
        self._entries.append(entry)
        if self._anchor is not None:
            try:
                self._anchor.write(seq, entry["hash"])
            except AnchorWriteFailure as exc:
                # Ledger advanced but anchor did not: report failure
                # (caller denies, instance latches) and every later
                # load denies on exact-match until a human reconciles.
                # Never claim the entry cleanly recorded.
                raise LedgerWriteFailure(
                    f"anchor update failed after ledger append: {exc}")
            self._anchor_state = (seq, entry["hash"])
        return copy.deepcopy(entry)

    def entries(self):
        if self._entries is None:
            raise LedgerError("entries outside transaction")
        return copy.deepcopy(self._entries)

    def anchor_state(self):
        return self._anchor_state

    def verify_only(self):
        """Load+verify under lock without mutating. Returns entries."""
        with self.transaction():
            return self.entries()


class _Transaction:
    def __init__(self, ledger):
        self.ledger = ledger

    def __enter__(self):
        self.ledger._begin()
        return self.ledger

    def __exit__(self, exc_type, exc, tb):
        self.ledger._end()
        return False
