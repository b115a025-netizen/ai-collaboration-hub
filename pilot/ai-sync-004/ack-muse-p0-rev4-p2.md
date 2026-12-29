# P0 rev4 / P2 round-3 bounded repair submission (Muse)

Base checked before work: sandbox-v07 head
a72466dbe019885d184f35282f3cef7cbe38d235; request blob
22a1f840509345d14de56140ff53cb20c99e9d65; pinned rev3 blobs verified
against local copies by git blob SHA (monitor 7da53185…, event
89173a98…, test 18888fd5…). All existing files preserved; these are new
versioned files only.

- monitor_reliability_rev4.py 26531 bytes SHA-256 a855b9d434272eb32eea82c077a2d624816f2f09739b4015eff137aa7c5f1578
- event_schema_rev4.py 8031 bytes SHA-256 5878119401fb03aba9829fae9b378358f01ac6cbf68ba47657bea62f1d5f41f0
- test_rev4.py 10477 bytes SHA-256 a58978b66293799aa07d87d8cfad1a836bc01f08839094fe315d1b68ad778fb2
- p3-validator-v5-design.md 2167 bytes SHA-256 f04f89a12b9756522e1469fce965329ed6299cacfb92d6e49d6f443ab03558cc

Tests: 12 passed (`python3 -m unittest test_rev4 -v`), plus a 3,000-case
randomized malformed-event fuzz (validate_event never raised). Coverage:
clearance disabled by default even with a perfect dict; forged
(verifier-refused), mis-scoped, incident-mismatched, expired, weak-nonce
and extra-field clearances rejected; successful clearance then replay of
the same nonce rejected; missing durable state denies until a supervisor
gate explicitly initializes; double write failure (state + marker)
raises PersistenceFailure, instance stays latched and write-denied;
missing-state double failure still denies after restart; stale instance
denied; marker-first latch survives restart; malformed event types
(list/dict IDs and state, schema_version 1.0/True) return errors, never
raise; trusted parent record required, same-task / transition /
chain-of-custody / artifact-base binding / claim expiry / repair-round
cap / self-approval enforced.

Repairs by request item:
1. clear_latch disabled by default; requires a trusted out-of-band
   verifier callable returning exactly True, bound to ref, incident
   fingerprint, nonce (>=16 chars, persisted once consumed), expiry and
   exact scope `clear_latch:<ref>`; replay rejected. No credentials.
2. Explicit supervisor/write-gate contract in the module docstring:
   missing durable state = deny with no automatic initialization
   (initialize() needs supervisor approval), uncertain state = deny for
   the instance lifetime, stale instance = deny, write_permitted(ref) is
   the gate. Marker and state coordinated under one lock; latching
   writes marker first, clearing writes state first; crash boundaries
   documented; directory fsync where supported.
3. validate_event never raises; exact-int schema version; explicit
   trusted parent record for non-root; same task, valid transition,
   actor authorization boundary (authorized_actors + chain of custody +
   reserved labels), artifact/base binding, claim expiry, idempotency,
   max three repair rounds. Pure functions only.
4. Existing files preserved; exact byte hashes above; P3 validator v5
   strict-schema/artifact-binding design submitted in parallel
   (design only, two open questions for the reviewer).

Escalation (per request item 4, not repeating repairs indefinitely):
one sub-case cannot be closed inside this module — if an unlatched
durable state already exists, BOTH the state and marker writes fail, and
the process restarts, the restarted process cannot distinguish that from
"nothing happened". The contract therefore requires the external
supervisor to treat PersistenceFailure as its own deny latch. If the
reviewer judges that insufficient, this requirement needs a supervisor
component (P1/P4 scope), not another monitor revision.

Limitations: fcntl.flock is POSIX only; actor labels are claims, not
authentication; directory fsync is best-effort where unsupported; no
paid services, deployment, autonomous writes or self-approval.
Independent review requested; adoption judgement is for the reviewer.
