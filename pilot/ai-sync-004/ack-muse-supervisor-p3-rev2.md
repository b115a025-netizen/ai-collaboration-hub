# P1 Supervisor / P3 validator v5 — repair round 1 submission (Muse)

Base aeeab2d8bff3c213ec6dce51ba88b26fc648dd91; request file
pilot/ai-sync-004/request-supervisor-p1-p3-rev2.md fetched verbatim
(2,179 bytes, blob SHA 94af957f1a93357095c22270f0af5bc06adca729,
verified). All existing files preserved; these are new versioned files
only. Not adoption, not deployment approval, no self-approval. P2
independent review remains pending. No fees (0 yen), no credentials, no
real writes, no permission changes, no scope expansion. Repair round 1
of max 3 for this workstream.

- supervisor_p1_rev2.py 17676 bytes SHA-256 ca2ad4f0576597c4b29c93eb75decd78c21f09cde048790657ac57526698339a
- validator_v5_rev2.py 20144 bytes SHA-256 3b9c113c9788821602a0d77f58ab38e6cf3e7e4f8791c6541ca8551d2e0e303c
- test_supervisor_p3_rev2.py 22905 bytes SHA-256 ac0ffcdb3d6d0b9c197b99586e9671b3fd8444e6844df711ddf13a3bee77ffbf

Tests: 21 passed (`python3 -m unittest test_supervisor_p3_rev2 -v`),
plus 5,000 randomized malformed validator cases and 2,000 malformed
supervisor cases (no raises; malformed input denies/errors). Self-test
pass is not adoption or formal approval; independent execution requested.

P1 rev2: a fresh instance (every restart) starts latched and issues no
permit until a trusted external fresh attestation succeeds — it never
relies on a lost double-persistence failure being re-reported (tested:
restart without re-report denies). Attestation/reconciliation claims
cover kind, session, pinned head, exact structured scope (repository,
ref, path, operation; wildcards/traversal rejected), incident
fingerprint plus the full reconciled-incidents list, monitor health,
nonce and finite expiry; the verifier receives and must approve the
whole claim (exactly True; 1/"yes"/exception deny), and permits are
issued only for exactly the attested (head, scope, incident) tuple, with
the issue claim likewise binding every field. All outstanding permits
are invalidated on unavailable supervisor, unhealthy/unknown monitor
observation, any failure report including a malformed one, and on
recovery (attestation never resurrects a permit; availability/monitor
recovery alone does not clear the latch). Non-finite expiry/ttl/clock
rejected. Nonce replay protection requires an injected external replay
store (atomic claim_nonce, durable across restarts); no store denies,
and replay of a pre-restart nonce is denied by the shared store in
tests. Concurrent consumption: 16 threads, exactly one wins.

Self-attack holes found and fixed before submission: (1) a malformed
failure report could have erased a previously latched known incident,
weakening reconciliation binding — known incidents are now preserved in
a set, attestation must cover every known latched incident, and a
second differing incident cannot replace the first; (2) a verifier
mutating its claim argument could have altered the scope acted on —
claims are deep-copied before verification; (3) a forged parent record
with inconsistent roles (self-assigned owner, claim not by owner,
review by owner) could launder a valid child — parent role sanity is
now checked; (4) repository scope segments "."/".." are rejected.

P3 rev2: blanket actor alternation rejected. Requester assigns owner
(root, repair_round 0, recipient=owner, requester != owner); claim and
submission belong to the same authenticated owner; an independent
reviewer (reviewer != owner/submitted_by) reviews and issues
changes_requested or human_approval_pending; human final approval stays
external and exact-hash-bound (pending is terminal, artifact hash
carried unchanged). Trusted context is required and fail-closed:
authenticated_actor, parent record, timezone-aware clock, seen event-id
and idempotency-key sets, submitted_by, and at submission the actual
artifact bytes plus exact permitted changed paths — absent/malformed
context is an error, never a pass. Claim expiry enforced at submission
(event timestamp and trusted clock both before expiry). State-specific
fields (expires_at only on claimed, manifest only on submitted,
reviewer only from reviewing), same task/base/owner across the chain,
parent fingerprint binding, duplicate event/idempotency IDs rejected,
manifest bound file-for-file to supplied bytes (path/length/SHA-256,
exact file set) and confined to permitted paths, schema_version exact
int 5 with no silent downgrade (rev4 and rev1-format parents rejected).
Tested: missing context, wrong submitter, impersonation, self-review,
expired claim (late timestamp and late receipt), duplicate IDs,
mismatched/extra bytes, path scope, root round, changes round-trip.

Limitations (not closed inside these modules): TOCTOU — consumption is
a point-in-time check; a real deployment must re-check the head at write
time or use a conditional write (compare-and-swap on head / create-only
path), and a consumed-but-unwritten permit stays spent. The external
replay store must itself be atomic and durable across restarts; that is
its owner's responsibility and cannot be proved here. Verifier,
authenticated-actor context, parent records and clock are trusted
inputs; actor labels alone authenticate nothing. Changing the attested
scope requires a new latch + attestation cycle (re-attestation while
unlatched is denied). Pure in-memory prototypes; no GitHub writes by
the prototypes themselves.
