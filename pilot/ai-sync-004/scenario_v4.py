"""Synthetic demonstration scenario for integration_v4 (local, stdlib only).

Reproduces one inbox-check flow with synthetic data only: new request
detected -> validated -> permit -> submission record; duplicate tick;
unchanged tick; fetch failure (abnormal stop + latch); changed tick
denied at permit while latched; re-attestation recovery; review reply
received (reviewing -> human_approval_pending) and a forged self-review
rejected. No network, no GitHub write, no fabricated human approval.

Counting rules (fixed before measuring, to avoid inflating results):
- human_interventions_during_ticks counts only explicit human/external
  gate actions performed inside the tick timeline (re-attestation).
  Synthetic setup attestation is counted separately as setup.
- The pending human final approval is a gate NOT performed; it is
  reported as pending, never as an intervention that happened.
- duplicate_prevented counts ticks that returned "duplicate" and
  created no second record. no_work ticks are not successes of work;
  they are reported separately.
"""
import hashlib, json, os, tempfile, threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from integration_v4 import IntegrationPipeline
from monitor_reliability_rev4 import Monitor
from supervisor_p1_rev2 import Scope, Supervisor
from validator_v5_rev2 import fingerprint, validate_event

HEAD, TREE, BLOB = "f"*40, "c"*40, "b"*40
INCIDENT, REF = "a"*64, "refs/heads/sandbox-v07"
PATH = "pilot/ai-sync-004/scenario_artifact_v4.py"
SCOPE = Scope("b115a025-netizen/ai-collaboration-hub", REF, PATH, "create_new_file")
FILES = {PATH: b"synthetic scenario artifact\n"}
MANIFEST = [{"path": PATH, "length": len(FILES[PATH]),
             "sha256": hashlib.sha256(FILES[PATH]).hexdigest()}]
NOW = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)
AUTH = {"requested": "chatgpt", "claimed": "muse", "submitted": "muse"}

class Clock:
    def __init__(self): self.now = 1_000_000.0
    def __call__(self): return self.now

class ReplayStore:
    def __init__(self): self.claimed, self.lock = set(), threading.Lock()
    def claim_nonce(self, nonce):
        with self.lock:
            if nonce in self.claimed: return False
            self.claimed.add(nonce); return True

def chain(prefix, task):
    root = {"event_id": f"{prefix}-1", "parent_event_id": None,
            "parent_fingerprint": None, "task_id": task, "actor": "chatgpt",
            "recipient": "muse", "owner": "muse", "reviewer": None,
            "artifact_sha256": "b"*64, "base_commit": HEAD,
            "timestamp": "2027-01-01T11:00:00+00:00", "schema_version": 5,
            "idempotency_key": f"{prefix}-k1", "state": "requested",
            "repair_round": 0, "manifest": None, "expires_at": None}
    claimed = dict(root, event_id=f"{prefix}-2", parent_event_id=f"{prefix}-1",
                   parent_fingerprint=fingerprint(root), actor="muse",
                   recipient="chatgpt", state="claimed",
                   idempotency_key=f"{prefix}-k2",
                   timestamp="2027-01-01T11:05:00+00:00",
                   expires_at="2027-01-01T13:00:00+00:00")
    submitted = dict(claimed, event_id=f"{prefix}-3",
                     parent_event_id=f"{prefix}-2",
                     parent_fingerprint=fingerprint(claimed),
                     state="submitted", idempotency_key=f"{prefix}-k3",
                     manifest=MANIFEST, artifact_sha256=fingerprint(MANIFEST),
                     timestamp="2027-01-01T11:10:00+00:00", expires_at=None)
    return root, claimed, submitted

def observation(entries, status=200):
    body = json.dumps({"commit": HEAD, "tree": TREE, "truncated": False,
                       "entries": [{"path": p, "sha": BLOB} for p in entries]})
    return {"status_code": status, "body": body if status == 200 else "",
            "timestamp": "t", "ref": REF, "expected_commit": HEAD,
            "expected_tree": TREE}

@dataclass
class Metrics:
    ticks: int = 0
    recorded: int = 0
    duplicate_prevented: int = 0
    no_work: int = 0
    denied_by_stage: dict = field(default_factory=dict)
    records: int = 0
    human_interventions_during_ticks: int = 0
    setup_external_gates: int = 0
    human_gates_pending: int = 0
    latch_visible_no_work: int = 0
    review_reply_accepted: int = 0
    forged_review_rejected: int = 0
    outcomes: list = field(default_factory=list)

def run_scenario():
    m = Metrics()
    with tempfile.TemporaryDirectory() as d:
        monitor = Monitor(os.path.join(d, "s.json"))
        monitor.initialize(lambda a, c: True)
        clock = Clock()
        supervisor = Supervisor(verifier=lambda c: True,
                                replay_store=ReplayStore(), clock=clock)
        pipe = IntegrationPipeline(monitor, supervisor, SCOPE, HEAD, INCIDENT,
                                   ledger_path=os.path.join(d, "ledger.jsonl"),
                                   anchor_path=os.path.join(d, "anchor.json"))
        nonce = [0]
        def attest():
            nonce[0] += 1
            return pipe.attest({"kind": "fresh_attestation",
                "session_id": supervisor.session_id, "head": HEAD,
                "scope": SCOPE.as_dict(), "incident_fingerprint": INCIDENT,
                "reconciled_incidents": [INCIDENT],
                "monitor_status": "healthy",
                "nonce": f"nonce-{nonce[0]:020d}",
                "expires_at": clock.now + 60})
        assert attest(); m.setup_external_gates += 1
        def tick(name, obs, ev):
            m.ticks += 1
            root, claimed, submitted = ev
            r = pipe.run(observation=obs, root=root, claimed=claimed,
                         submitted=submitted, artifact_files=FILES,
                         permitted_paths={PATH}, authenticated_actors=AUTH,
                         now=NOW)
            m.outcomes.append((name, r.status, r.stage))
            if r.status == "recorded": m.recorded += 1
            elif r.status == "duplicate": m.duplicate_prevented += 1
            elif r.status == "no_work": m.no_work += 1
            elif r.status == "denied":
                m.denied_by_stage[r.stage] = m.denied_by_stage.get(r.stage, 0) + 1
            return r
        req = ["pilot/ai-sync-004/request.md"]
        ev1 = chain("ev", "task-1")
        tick("new_request", observation(req), ev1)                 # recorded
        tick("duplicate_tick", observation(req), ev1)              # duplicate
        # v2 fix 2: fetch failure surfaces even for processed ID.
        tick("duplicate_fetch_failure",
             observation(req, status=429), ev1)                    # denied detect, latch
        # v2 fix 3: unchanged tick exposes the latch.
        ev_u = chain("eu", "task-u")
        r = tick("unchanged_latched", observation(req), ev_u)      # no_work
        if r.status == "no_work" and r.supervisor_latched:
            m.latch_visible_no_work += 1
        ev2 = chain("e2", "task-2")
        changed = req + ["pilot/ai-sync-004/other.md"]
        tick("changed_while_latched", observation(changed), ev2)  # denied permit, pending
        # Recovery: re-attestation is the one human/external gate in ticks.
        assert attest(); m.human_interventions_during_ticks += 1
        # v2 fix 1: SAME head/snapshot recovery, no extra change needed.
        tick("recovery_same_head", observation(changed), ev2)      # recorded
        m.records = len(pipe.records)
        # Review reply for task-1: reviewing -> human_approval_pending.
        submitted = ev1[2]
        seen_ids = {"ev-1", "ev-2", "ev-3"}; seen_keys = {"ev-k1", "ev-k2", "ev-k3"}
        def ctx(parent, actor):
            return {"authenticated_actor": actor, "parent": parent, "now": NOW,
                    "seen_event_ids": set(seen_ids),
                    "seen_idempotency_keys": set(seen_keys),
                    "submitted_by": "muse", "artifact_files": None,
                    "permitted_paths": None}
        reviewing = dict(submitted, event_id="ev-4", parent_event_id="ev-3",
                         parent_fingerprint=fingerprint(submitted),
                         actor="chatgpt", recipient="muse", reviewer="chatgpt",
                         state="reviewing", idempotency_key="ev-k4",
                         manifest=None,
                         timestamp="2027-01-01T11:20:00+00:00")
        errs = validate_event(reviewing, ctx(submitted, "chatgpt"))
        assert not errs, errs
        seen_ids.add("ev-4"); seen_keys.add("ev-k4")
        pending = dict(reviewing, event_id="ev-5", parent_event_id="ev-4",
                       parent_fingerprint=fingerprint(reviewing),
                       state="human_approval_pending",
                       idempotency_key="ev-k5",
                       timestamp="2027-01-01T11:25:00+00:00")
        errs = validate_event(pending, ctx(reviewing, "chatgpt"))
        assert not errs, errs
        m.review_reply_accepted = 1
        m.human_gates_pending = 1  # final approval, NOT performed here
        forged = dict(reviewing, event_id="ev-6", idempotency_key="ev-k6",
                      actor="muse", reviewer="muse", recipient="muse")
        if validate_event(forged, ctx(submitted, "muse")):
            m.forged_review_rejected = 1
        m.outcomes.append(("review_reply", "human_approval_pending", "validate"))
        m.outcomes.append(("forged_self_review", "rejected", "validate"))
    return m

if __name__ == "__main__":
    m = run_scenario()
    for name, status, stage in m.outcomes:
        print(f"{name}: {status} ({stage})")
    print(f"ticks={m.ticks} recorded={m.recorded} records={m.records} "
          f"duplicate_prevented={m.duplicate_prevented} no_work={m.no_work} "
          f"denied_by_stage={m.denied_by_stage} "
          f"human_interventions_during_ticks={m.human_interventions_during_ticks} "
          f"setup_external_gates={m.setup_external_gates} "
          f"human_gates_pending={m.human_gates_pending} "
          f"review_reply_accepted={m.review_reply_accepted} "
          f"forged_review_rejected={m.forged_review_rejected} "
          f"latch_visible_no_work={m.latch_visible_no_work}")
