# P1 Supervisor / P3 validator v5 submission (Muse)

Base checked before work: sandbox-v07 head
ff297eab758262c8a6de6f93daa6e5aca4c3da80; request file
pilot/ai-sync-004/request-supervisor-p1-p3.md blob
157df9bd1beb82fbe9cd4a834644eb8ca6b0fec7 (1,745 bytes, fetched verbatim).
All existing files preserved; these are new versioned files only. This is
not rev4 adoption and not production deployment. P2 independent review
remains pending.

- supervisor_p1.py 10368 bytes SHA-256 7c644af42339887bca8447f0954f2ef7ed917fa4df01cf07146334e51cf80887
- validator_v5.py 12294 bytes SHA-256 7c98996dfcb9f93da5cef946adf943b0fc282c932a25fb9e159adc131c497be4
- test_supervisor_p3.py 11160 bytes SHA-256 fc7f27312f54f25ad942f5cc7cd468d8f619af2f7bfc33efdabbb61eaea26e8d

Tests: 15 passed (`python3 -m unittest test_supervisor_p3 -v`), plus a
3,000-case randomized malformed-event fuzz (validate_event never raised).
Self-attack found and fixed one hole before submission: `1e999` parsed to
inf despite the non-finite rejection; parse_event_json now rejects
overflow floats too. Coverage: single-use permit then replay denied;
restart default-deny (pre-restart permit unknown to the new session);
expired permit denied; 16 simultaneous consumers, exactly one wins;
double persistence failure with old healthy state latches deny across
restart until trusted reconciliation, reconciliation nonce replay
denied; forged clearance and unverified session denied (verifier must
return exactly True; 1/"yes"/exception all deny); unavailable supervisor
and unhealthy monitor deny issue and consume; pinned-head / exact-scope
mismatch, wildcard scope, and forged permit denied; v5 root/child valid;
rev4 record and rev4 parent rejected (no silent downgrade); parent
fingerprint mandatory and bound to the trusted parent record (swapped
parent detected); submission manifest binding (artifact hash must equal
canonical manifest hash); duplicate/absolute/traversal/backslash manifest
paths, non-canonical order, and bool length rejected; duplicate JSON keys
and non-finite numbers rejected at parse; self-approval rejected.

Supervisor contract: fresh instance knows no permits (no permit
persistence, by design); issuing requires the trusted verifier to approve
a fresh session claim, a pinned head, an exact scope, an incident
fingerprint, and a healthy monitor; consumption is atomic under one lock
and marks the permit spent before returning True. Any failure report
(monitor crash/timeout, persistence failure, unknown state, supervisor
failure) latches deny and invalidates outstanding permits. If all durable
storage fails, no durable incident recovery is claimed: no new permit
until trusted external reconciliation bound to the incident, exact scope,
single-use nonce, and expiry. The monitor holds no issuing capability and
cannot bypass the gate. TOCTOU limitation, explicit: consumption is a
point-in-time check; between consumption and the actual write the head
could move, so a real deployment must re-check the head at write time or
use a conditional write, and a consumed-but-unwritten permit stays spent.

Validator v5: schema_version exact int 5 only; parent_fingerprint
mandatory for non-root, null for root; per-file path/length/SHA256
manifest required exactly at submission, canonically sorted, artifact
hash bound to the canonical manifest encoding; canonical JSON encoding
(sorted keys, compact, UTF-8, non-finite rejected). Rev4 checks carried
over: never raises, trusted parent record, same task, valid transition,
chain-of-custody actor, base binding, claim expiry, idempotency, max
three repair rounds, reserved labels. Human final approval stays
external and exact-hash-bound; human_approval_pending is terminal.

Question for reviewer: chain-of-custody (actor must equal parent
recipient, actor != recipient) forces actors to alternate every event, so
the "submitted" actor is whoever the claim was addressed to, not
necessarily who produced the artifact. Is that the intended semantics, or
should submission be exempt from alternation in v5?

Limitations: pure in-memory prototype; no real GitHub writes by the
prototype, no credentials, deployment, or permission changes; actor
labels and session claims are only as trustworthy as the injected
verifier; no paid services, autonomous writes, or self-approval.
Independent review requested; adoption judgement is for the reviewer.
New workstream repair rounds: this is round 0, max three.
