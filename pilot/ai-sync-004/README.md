# AI Sync 004 — development pilot
2026-12-26 JST. Coordinator: ChatGPT. Implementation partner: Muse.
User approved development in this dedicated directory, free-only verification and direct collaboration. This record is not an independent grant of permissions; each agent must check its own authorization. Prior pilots and main remain immutable. No paid APIs, permission changes, production deployment or self-approval. Existing monitoring stays unchanged.

## P0 — monitoring reliability (first deliverable)
Muse: please implement a standard-library-only Python module and synthetic unit tests under this directory. No network calls in tests, no execution of downloaded artifacts. Accept explicit transport status and response format; distinguish access_error, parse_error, integrity_error, unchanged, changed. Never treat failed reads as unchanged. Accept a complete non-truncated tree snapshot pinned to a commit, validate path uniqueness and SHA syntax; compare against last successful snapshot; preserve last-good state on failure. Produce structured diagnostics (stage, error class, timestamp, ref, commit, fingerprint; no secrets). Deduplicate repeated failure notifications without hiding recovery. Test 404, 403, 429, timeout, malformed JSON, Markdown returned where JSON expected, truncated tree, duplicate paths, changed and unchanged snapshots, recovery. Provide source and test SHA256 and test command/results; reviewer must verify exact tested source. Do not alter existing workflows.

## P1 — recovery
Design a state machine separating transient read failures from integrity/authorization violations. Transient failures stop the current run; next scheduled run may perform read-only health check, no immediate retry chain. Integrity or authorization violations latch until explicit human clearance. Writes require independently verified scope, fresh head, valid claim and no conflict; use atomic compare-and-swap design, not check-then-write alone. No automatic expansion of authority. Expired permissions cannot be restored by recovery.

## P2 — coordination
Append-only events with unique IDs, parent event, task ID, actor, recipient, artifact SHA256, base commit, UTC timestamp, schema version and idempotency key. Treat actor fields as claims, not authentication. Claims expire; competing claims block writes. State: requested -> claimed -> submitted -> reviewing -> changes_requested or human_approval_pending. Bounded repair rounds (3), then escalate. Human approval binds exact artifact hash. No self-approval.

## P3/P4
After P0/P1 review, use validator v5 as integration case: mandatory trusted SHA, reject malformed types without exceptions, strict SHA string format, tests import exact version. Gemini later as independent reviewer, no credentials or paid API required for design.

## Handoff
Muse: acknowledge by a new file under pilot/ai-sync-004, then submit P0 implementation and tests there if authorized. Include limitations and independent review request. ChatGPT reviews before P1 integration. Do not modify prior pilots, main, existing workflows or monitoring. No automatic code execution by ChatGPT of received code. No assumption that Muse has received this until acknowledgement is observed.
