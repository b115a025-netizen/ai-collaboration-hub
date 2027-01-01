"""ai-sync-004 integration v5: multi-file artifact manifest (local only).

Binds every artifact file by (path, size, SHA-256) and computes one
domain-separated fingerprint over the canonical (path-sorted) manifest,
so manifest order never changes the fingerprint. Validation is
fail-closed and all-or-nothing: one bad/mismatched file denies the
whole manifest; there is no partial permission. No function here
performs any network or GitHub write.

Path rules (stricter than, and consistent with, validator_v5_rev2):
exact ``str`` type, ASCII printable without space, no backslash or
colon, no empty/``.``/``..`` segment, no leading/trailing slash, no
``.git`` segment (any case), no segment ending in ``.``, no leading
``-``. Duplicate paths are rejected, including case-insensitive
duplicates and file/directory prefix conflicts (``a`` plus ``a/b``),
which cannot both exist in one tree.

Types are exact: ``size`` must be ``type(x) is int`` (bool/float/str
rejected), file contents must be ``type(x) is bytes`` (bytearray is
rejected because it can mutate between hashing and use; callers must
snapshot to ``bytes`` first). Limits: file count, per-file size and
total size, all checked before any fingerprint is trusted.

Note on naming: v4/validator manifest entries use ``length``; v5 uses
``size``. The adapter in conditional_write_v5.py converts explicitly
and re-verifies against the actual bytes, so the rename cannot smuggle
a mismatch.
"""
import hashlib
import json
import re

MANIFEST_VERSION = 5
MAX_FILES = 100
MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 10 * 1024 * 1024
MAX_PATH_LEN = 512
# Hard ceilings: caller-supplied tighter limits are allowed, looser are not.
HARD_MAX_FILES = 1000
HARD_MAX_FILE_BYTES = 64 * 1024 * 1024
HARD_MAX_TOTAL_BYTES = 128 * 1024 * 1024

SHA256_RE = re.compile(r"[0-9a-f]{64}")
HEAD_RE = re.compile(r"[0-9a-f]{40}")
_DOMAIN = b"ai-sync-004/manifest/v5\n"
_ENTRY_KEYS = {"path", "size", "sha256"}


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True).encode("ascii")


def valid_path(p):
    """True iff p is an acceptable relative artifact path."""
    if type(p) is not str or not (0 < len(p) <= MAX_PATH_LEN):
        return False
    if p.startswith("/") or p.endswith("/") or p.startswith("-"):
        return False
    if "\\" in p or ":" in p:
        return False
    # ASCII printable, no space: excludes control chars, DEL,
    # non-ASCII homoglyphs and whitespace tricks.
    if not all(32 < ord(c) < 127 for c in p):
        return False
    for seg in p.split("/"):
        if seg in ("", ".", ".."):
            return False
        if seg.lower() == ".git":
            return False
        if seg.endswith("."):
            return False
    return True


def _check_limits(max_files, max_file_bytes, max_total_bytes):
    for v, hard in ((max_files, HARD_MAX_FILES),
                    (max_file_bytes, HARD_MAX_FILE_BYTES),
                    (max_total_bytes, HARD_MAX_TOTAL_BYTES)):
        if type(v) is not int or not (1 <= v <= hard):
            return False
    # max_total_bytes may be tighter than max_file_bytes; the total
    # check then binds first. That is a valid stricter configuration.
    return True


def _path_conflicts(paths):
    """Duplicate (exact or case-insensitive) or prefix conflict."""
    seen = set()
    lowered = set()
    for p in paths:
        if p in seen or p.lower() in lowered:
            return True
        seen.add(p)
        lowered.add(p.lower())
    for p in paths:
        parts = p.split("/")
        for i in range(1, len(parts)):
            if "/".join(parts[:i]) in seen:
                return True
            if "/".join(parts[:i]).lower() in lowered:
                return True
    return False


def canonical_manifest(entries):
    """Path-sorted copy of already-validated entries."""
    return sorted((dict(e) for e in entries), key=lambda e: e["path"])


def manifest_fingerprint(entries):
    """Domain-separated fingerprint of the canonical manifest.

    Caller must have validated entries; order of `entries` is
    irrelevant because canonicalization sorts by path first.
    """
    payload = {"version": MANIFEST_VERSION,
               "files": canonical_manifest(entries)}
    return hashlib.sha256(_DOMAIN + _canonical(payload)).hexdigest()


def build_manifest(files, *, max_files=MAX_FILES,
                   max_file_bytes=MAX_FILE_BYTES,
                   max_total_bytes=MAX_TOTAL_BYTES):
    """Build a canonical manifest from {path: bytes}.

    Returns (entries, fingerprint, errors). On any error entries and
    fingerprint are None: all-or-nothing, never a partial manifest.
    Never raises.
    """
    try:
        if not _check_limits(max_files, max_file_bytes, max_total_bytes):
            return None, None, ["bad_limits"]
        if type(files) is not dict or not files:
            return None, None, ["bad_files"]
        if len(files) > max_files:
            return None, None, ["too_many_files"]
        entries = []
        total = 0
        for path, data in files.items():
            if not valid_path(path):
                return None, None, ["bad_path"]
            if type(data) is not bytes:
                return None, None, ["file_not_bytes"]
            if len(data) > max_file_bytes:
                return None, None, ["file_too_large"]
            total += len(data)
            if total > max_total_bytes:
                return None, None, ["total_too_large"]
            entries.append({"path": path, "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest()})
        if _path_conflicts([e["path"] for e in entries]):
            return None, None, ["path_conflict"]
        entries = canonical_manifest(entries)
        return entries, manifest_fingerprint(entries), []
    except Exception:
        return None, None, ["manifest_internal_error"]


def validate_manifest(manifest, files, *, permitted_paths=None,
                      max_files=MAX_FILES,
                      max_file_bytes=MAX_FILE_BYTES,
                      max_total_bytes=MAX_TOTAL_BYTES):
    """Validate a supplied manifest against the actual bytes.

    Returns (canonical_entries, fingerprint, errors); on any error the
    first two are None. Input order is normalized away. The file set
    must match the manifest exactly (no missing, no extra), every
    size/SHA-256 must match the bytes, and if permitted_paths is given
    (exact set/frozenset of valid paths) every manifest path must be
    in it. Never raises.
    """
    try:
        if not _check_limits(max_files, max_file_bytes, max_total_bytes):
            return None, None, ["bad_limits"]
        if type(manifest) is not list or not manifest:
            return None, None, ["bad_manifest"]
        if len(manifest) > max_files:
            return None, None, ["too_many_files"]
        entries = []
        total = 0
        for entry in manifest:
            if type(entry) is not dict or set(entry) != _ENTRY_KEYS:
                return None, None, ["bad_manifest_entry"]
            if not valid_path(entry["path"]):
                return None, None, ["bad_manifest_path"]
            if type(entry["size"]) is not int \
                    or not (0 <= entry["size"] <= max_file_bytes):
                return None, None, ["bad_manifest_size"]
            if type(entry["sha256"]) is not str \
                    or not SHA256_RE.fullmatch(entry["sha256"]):
                return None, None, ["bad_manifest_sha256"]
            total += entry["size"]
            if total > max_total_bytes:
                return None, None, ["total_too_large"]
            entries.append({"path": entry["path"], "size": entry["size"],
                            "sha256": entry["sha256"]})
        if _path_conflicts([e["path"] for e in entries]):
            return None, None, ["path_conflict"]
        if type(files) is not dict:
            return None, None, ["artifact_bytes_required"]
        if set(files) != {e["path"] for e in entries}:
            return None, None, ["manifest_file_set_mismatch"]
        for entry in entries:
            data = files[entry["path"]]
            if type(data) is not bytes:
                return None, None, ["file_not_bytes"]
            if len(data) != entry["size"] or \
                    hashlib.sha256(data).hexdigest() != entry["sha256"]:
                return None, None, ["manifest_bytes_mismatch"]
        if permitted_paths is not None:
            if type(permitted_paths) not in (set, frozenset) \
                    or not all(valid_path(p) for p in permitted_paths):
                return None, None, ["bad_permitted_paths"]
            if not {e["path"] for e in entries} <= set(permitted_paths):
                return None, None, ["path_not_permitted"]
        entries = canonical_manifest(entries)
        return entries, manifest_fingerprint(entries), []
    except Exception:
        return None, None, ["manifest_internal_error"]
