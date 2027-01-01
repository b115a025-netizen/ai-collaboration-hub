"""Read-only dry run over the REAL pilot/ai-sync-004/ listing.

Input: dryrun-input-41f43d3.json -- the directory listing (path, size,
blob sha) of pilot/ai-sync-004/ at commit
41f43d3cca55424e36ac12bf99b4507d065e98ac, fetched read-only via the
GitHub connector (get_file_contents, ref refs/heads/sandbox-v07) on
2027-01-01. File CONTENTS were not fetched and the tree sha was not
obtained, so this dry run validates the listing itself (path safety,
blob-sha format, duplicates, prefix confinement, classification,
fingerprint) and does NOT claim monitor snapshot validation, content
verification, or any write/record. It performs no network access, no
GitHub write, and no ledger/record commit: detection+validation only.
"""
import hashlib
import json
import os
import re
from collections import Counter

PREFIX = "pilot/ai-sync-004/"
SHA_RE = re.compile(r"[0-9a-f]{40}")


def _bad_path(p):
    return (not isinstance(p, str) or not p or p.startswith("/")
            or "\\" in p or p.endswith("/") or "//" in p
            or any(x in (".", "..") for x in p.split("/")))


def classify(name):
    if name.startswith("request-"):
        return "request"
    if name.startswith("ack-"):
        return "ack"
    if name.startswith("test_"):
        return "test"
    if name.endswith(".md"):
        return "doc"
    if name.endswith(".py"):
        return "source"
    return "other"


def dry_run(listing):
    """Validate a listing dict; return numeric report. Pure, no I/O."""
    errors = []
    prov = listing.get("provenance") if isinstance(listing, dict) else None
    if not isinstance(prov, dict) or not SHA_RE.fullmatch(
            str(prov.get("commit", ""))):
        errors.append("bad_provenance_commit")
    entries = listing.get("entries") if isinstance(listing, dict) else None
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "errors": errors + ["entries_missing"],
                "files": 0}
    seen, kinds, total = set(), Counter(), 0
    for e in entries:
        if not isinstance(e, dict) or set(e) != {"path", "size", "sha"}:
            errors.append("bad_entry_shape")
            continue
        p, size, sha = e["path"], e["size"], e["sha"]
        if _bad_path(p):
            errors.append(f"bad_path:{p!r}")
        elif not p.startswith(PREFIX):
            errors.append(f"outside_prefix:{p}")
        elif p in seen:
            errors.append(f"duplicate_path:{p}")
        else:
            seen.add(p)
            kinds[classify(p[len(PREFIX):])] += 1
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            errors.append(f"bad_size:{p}")
        else:
            total += size
        if not (isinstance(sha, str) and SHA_RE.fullmatch(sha)):
            errors.append(f"bad_blob_sha:{p}")
    canonical = json.dumps(
        sorted(({"path": e["path"], "size": e["size"], "sha": e["sha"]}
                for e in entries if isinstance(e, dict)
                and set(e) == {"path", "size", "sha"}),
               key=lambda e: e["path"]),
        sort_keys=True, separators=(",", ":")).encode()
    return {
        "ok": not errors,
        "errors": errors,
        "commit": prov.get("commit") if isinstance(prov, dict) else None,
        "files": len(entries),
        "unique_paths": len(seen),
        "total_bytes": total,
        "by_kind": dict(sorted(kinds.items())),
        "listing_fingerprint_sha256": hashlib.sha256(canonical).hexdigest(),
        "writes_performed": 0,
        "records_committed": 0,
        "contents_verified": False,
        "tree_sha_obtained": False,
    }


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "dryrun-input-41f43d3.json")) as fh:
        listing = json.load(fh)
    print(json.dumps(dry_run(listing), indent=1, sort_keys=True))


if __name__ == "__main__":
    main()
