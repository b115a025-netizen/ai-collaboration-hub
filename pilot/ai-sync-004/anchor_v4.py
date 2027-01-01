"""External anchor for the ai-sync-004 integration v4 ledger.

The anchor is a small file recording the ledger's (seq, head) after
every committed append, written atomically (temp + fsync + os.replace
+ directory fsync). On startup / transaction entry the ledger is
checked against the anchor with EXACT equality: a deleted ledger, a
prefix rollback, an anchor ahead of the ledger, or a ledger ahead of
the anchor (crash between the two writes, or forged appends) all deny
fail-closed until a human reconciles externally. Nothing here repairs
or silently re-anchors.

Trust premise (documented, not solved): the anchor only helps if it is
stored somewhere the ledger's attacker / accident cannot also rewrite
-- a different directory with different permissions, another device,
a signed note, etc. If ledger and anchor live side by side with the
same write access, deleting or rolling back BOTH together is
undetectable, and without anchor_key a knowledgeable attacker can
recompute the checksum. With anchor_key (trusted bytes) the anchor is
HMAC-SHA256 authenticated; key custody is an external premise.
"""
import hashlib
import hmac
import json
import os
import tempfile

GENESIS = "0" * 64
ANCHOR_VERSION = 1


class AnchorError(Exception):
    pass


class AnchorCorrupt(AnchorError):
    pass


class AnchorWriteFailure(AnchorError):
    pass


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def _is_head(v):
    return (isinstance(v, str) and len(v) == 64
            and all(c in "0123456789abcdef" for c in v))


class AnchorStore:
    """One anchor file. Callers must serialize access (the ledger
    transaction flock does); this class takes no lock of its own
    except around its atomic replace via the caller's lock."""

    def __init__(self, path, key=None):
        if not isinstance(path, str) or not path:
            raise ValueError("anchor path required")
        if key is not None and not isinstance(key, (bytes, bytearray)):
            raise ValueError("anchor key must be bytes or None")
        self.path = path
        self.key = bytes(key) if key is not None else None

    def _mac(self, seq, head):
        payload = b"ai-sync-004-anchor-v1\n" + _canonical(
            {"version": ANCHOR_VERSION, "seq": seq, "head": head})
        if self.key is not None:
            return hmac.new(self.key, payload, hashlib.sha256).hexdigest()
        return hashlib.sha256(payload).hexdigest()

    def read(self):
        """Return (seq, head) or None if the anchor file is absent.
        Any malformed/tampered content raises AnchorCorrupt."""
        try:
            with open(self.path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AnchorCorrupt(f"anchor unreadable: {exc!r}")
        try:
            obj = json.loads(raw.decode("utf-8", "strict"))
        except Exception:
            raise AnchorCorrupt("anchor not valid JSON")
        if not isinstance(obj, dict) or set(obj) != {
                "version", "seq", "head", "mac"}:
            raise AnchorCorrupt("anchor bad shape")
        if obj["version"] != ANCHOR_VERSION or isinstance(
                obj["version"], bool):
            raise AnchorCorrupt("anchor bad version")
        if isinstance(obj["seq"], bool) or not isinstance(obj["seq"], int) \
                or obj["seq"] < 0:
            raise AnchorCorrupt("anchor bad seq")
        if not _is_head(obj["head"]):
            raise AnchorCorrupt("anchor bad head")
        if obj["seq"] == 0 and obj["head"] != GENESIS:
            raise AnchorCorrupt("anchor seq 0 must be genesis head")
        if obj["seq"] > 0 and obj["head"] == GENESIS:
            raise AnchorCorrupt("anchor seq > 0 cannot be genesis head")
        if not isinstance(obj["mac"], str) or not hmac.compare_digest(
                obj["mac"], self._mac(obj["seq"], obj["head"])):
            raise AnchorCorrupt("anchor mac mismatch (tampered?)")
        return obj["seq"], obj["head"]

    def write(self, seq, head):
        """Atomically record (seq, head). Raises AnchorWriteFailure;
        the previous anchor (if any) is left intact on failure."""
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0 \
                or not _is_head(head):
            raise AnchorError("bad anchor value")
        obj = {"version": ANCHOR_VERSION, "seq": seq, "head": head,
               "mac": self._mac(seq, head)}
        raw = _canonical(obj) + b"\n"
        directory = os.path.dirname(os.path.abspath(self.path))
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=directory, prefix=".anchor-",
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
            raise AnchorWriteFailure(f"anchor write failed: {exc!r}")
        finally:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
