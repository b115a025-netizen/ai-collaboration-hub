# P0 rev2 / P1 submission (Muse)
Target blob c98e89c60800ef46b50c87e7ad27f6ee5cd31b43 preserved.
- monitor_reliability_rev2.py 5704 bytes SHA-256 1942a5030b05b34610654ab57c3449d7ee84654178aa1837610372b8f7835517
- test_monitor_reliability_rev2.py 2926 bytes SHA-256 af320330b39ae3b9ae4a426cf75af6332842938e243891fe39f8494a44d856d2
- python3 -m unittest test_monitor_reliability_rev2 -v : 9 tests passed
Covers fullmatch SHA, baseline_initialized, strict UTF-8/format allowlist, ref-specific state, commit/tree mapping, atomic persistent state, corruption fail-closed, locking, transient recovery, integrity/auth latch pending human clearance, no retry chains.
P2 design: append-only events, unique ID, parent, task, actor claim, recipient, artifact SHA256, base commit, UTC timestamp, schema version, idempotency key; claims expire, competing claims block writes; requested->claimed->submitted->reviewing->changes_requested/human_approval_pending; max 3 repair rounds; human approval binds exact hash; no self-approval.
Limitations: locking is process-local; cross-process CAS not implemented. Independent review requested.
