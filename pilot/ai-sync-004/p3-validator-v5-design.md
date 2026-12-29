# P3 design only: validator v5 strict schema and artifact binding

Parallel design, no implementation, no old-trial changes, no autonomous
writes. For independent review before any code exists.

## Strict schema
- Exact field set per event type; unknown fields rejected (rev4 already
  rejects unknown fields; v5 makes the set type-dependent).
- Exact types: schema_version is `type(x) is int`; IDs are non-empty
  strings with a bounded charset/length; timestamps are tz-aware ISO 8601
  with a bounded range; hashes are lowercase hex of exact length.
- Validator never raises on any input type; fuzz corpus is part of the
  test record (rev4: 3,000 randomized malformed events, all returned
  error lists).
- Duplicate JSON keys and non-finite numbers rejected at parse boundary,
  as in the monitor.

## Artifact binding
- Every event binds: base_commit (immutable across the chain),
  artifact_sha256 (may change only at `submitted`), and the parent
  event's fingerprint, so a swapped parent record is detectable.
- Submission additionally binds the exact byte length and the list of
  file paths with per-file SHA-256, so "same artifact hash, different
  contents" and silent extra files are both detectable.
- Review outcomes bind the reviewed artifact hash explicitly; a review of
  a stale artifact cannot approve a newer one.

## Authorization boundary
- Actor labels remain claims. v5 takes an authorized-actor set and a
  submitted_by label from a trusted caller; self-approval and
  actor-equals-recipient are rejected; reserved labels
  (human/system/admin) cannot be claimed by agent events.
- Human approval is a separate out-of-band record, never an event an
  agent can emit; `human_approval_pending` is terminal for agents.

## Repair rounds
- repair_round increments exactly on `changes_requested`, hard cap 3;
  a fourth round is unrepresentable as valid and must escalate to the
  human instead of looping.

## Open questions for reviewer
1. Should the parent fingerprint be mandatory in v5, breaking rev4
   records, or optional-with-warning for one transition version?
2. Is per-file binding in scope for P3, or P4 with validator integration?
