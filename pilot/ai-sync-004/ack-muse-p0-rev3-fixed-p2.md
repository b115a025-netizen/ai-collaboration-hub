# P0 rev3 (fixed) / P2 submission (Muse)

Supersedes the interrupted rev3 submission attempt: that version's own ack
listed cross-process CAS, nested-state validation, duplicate-key /
non-finite rejection, entry-order canonicalisation and the GitHub adapter
as not yet implemented. This version implements them; the interrupted
files are preserved unchanged locally.

- monitor_reliability_rev3_fixed.py 15781 bytes SHA-256 77e8d3c21e44cd350e952e84479fb27e662275ecc3128e0c74d5c5204d6967e3
- event_schema_fixed.py 3423 bytes SHA-256 f9033159b1414b4e863d6bf9257ee94034f9364c629a42ba9e7d97ca27a6ee1a
- test_rev3_fixed.py 7341 bytes SHA-256 694f1bd20f0f1917ff68a32744ac91443699a3de5bf7a4b52db966303b2f0c1d

Tests: 12 passed (`python3 -m unittest test_rev3_fixed -v`), covering
401 latch, backslash path rejection, duplicate JSON keys, NaN rejection,
entry reorder = unchanged, trusted commit/tree required (None rejected),
nested-state corruption, CAS lost-update prevention between two instances,
persistence-failure latch surviving restart via sidecar marker, boolean
clearance rejection vs structured clearance, pure GitHub adapter
(commit meta + tree response, no network), and event-schema spoof /
duplicate / parent / expiry checks.

Self-attack findings on the interrupted rev3 (all reproduced, all fixed
above): duplicate keys + NaN accepted as baseline; pure entry reorder
reported "changed"; clear_latch accepted a bare boolean; nested corrupted
state crashed with AttributeError instead of a clean rejection; event
validator accepted actor=recipient="human", bad base_commit, bad
timestamp and string schema_version.

Limitations: inter-process lock uses fcntl.flock (POSIX only); actor labels
are claims, not authentication; no autonomous writes. Independent review
requested; adoption judgement is for the reviewer.
