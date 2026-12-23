#!/usr/bin/env python3
"""AI Collaboration Hub Phase 2 safety validator v2 (stdlib only, read-only).

Flow: proposed -> accepted -> in_progress -> delivered -> under_review
      -> awaiting_final_approval -> completed (human approval required)
Repair loops (repair_requested -> in_progress) are allowed before final
approval, so AI submission/review/repair needs no human intervention.
History validation (validate) is separate from new-operation permission
(can_operate), which uses current time and the overall trial deadline.
"""
from __future__ import annotations
import hashlib, json, re, sys
from datetime import datetime, timezone, timedelta
from pathlib import PurePosixPath

JST = timezone(timedelta(hours=9))
TERMINAL = {"completed","rejected","expired","stopped"}
ACTIVE = {"accepted","in_progress","delivered","under_review","awaiting_final_approval","repair_requested"}
TRANSITIONS = {
    "proposed": {"accepted","rejected","expired","stopped"},
    "accepted": {"in_progress","stopped","expired"},
    "in_progress": {"delivered","stopped","expired"},
    "delivered": {"under_review","stopped","expired"},
    "under_review": {"awaiting_final_approval","repair_requested","stopped","expired"},
    "awaiting_final_approval": {"completed","repair_requested","stopped","expired"},
    "repair_requested": {"in_progress","stopped","expired"},
}
ACTOR_RULES = {
    "proposed": {"issuer","human"},
    "accepted": {"assignee"},
    "in_progress": {"assignee"},
    "delivered": {"assignee"},
    "under_review": {"reviewer"},
    "awaiting_final_approval": {"reviewer"},
    "completed": {"human"},
    "repair_requested": {"reviewer","human"},
    "rejected": {"assignee","human"},
    "expired": {"system","human"},
    "stopped": {"human","system"},
}
LIMITS = {"per_day":3,"concurrent":2,"proposed":3,"repair_rounds":3}
AREA = "pilot/ai-task-002"
TASK_REQUIRED = ("task_id","issuer","assignee","reviewer","created_at","deadline",
                 "depends_on","output_paths","verification_code","budget_yen","max_repair_rounds")
EVENT_REQUIRED = ("event_id","task_id","seq","type","actor","parent_event_id","created_at","verification_code")

def parse_dt(s):
    if not isinstance(s,str): raise ValueError("datetime must be str")
    dt=datetime.fromisoformat(s.replace("Z","+00:00"))
    if dt.tzinfo is None: raise ValueError("datetime must have timezone")
    return dt

def definition_sha(task):
    body = {k:v for k,v in task.items() if k != "definition_sha"}
    return hashlib.sha256(json.dumps(body,sort_keys=True,ensure_ascii=False).encode()).hexdigest()

def can_operate(now, trial_deadline, task_deadline=None):
    """Permission for a NEW operation. Separate from history validation."""
    if now > trial_deadline: return False, "trial deadline exceeded; no new writes (incl. stop records)"
    if task_deadline and now > task_deadline: return False, "task deadline exceeded"
    return True, "ok"

def validate(data, approved=None, trusted=None, definition_refs=None):
    """approved: {approval_ref: {'task_id','deliverable_sha','operation'}}
       trusted: {'human': {ids}, 'system': {ids}} from local config, never repo data."""
    errors=[]
    approved = approved or {}
    trusted = trusted or {"human":set(),"system":set()}
    for k in ("human","system","agents"):
        if k in trusted and not isinstance(trusted[k],(set,list,tuple)):
            errors.append(f"trusted.{k} must be a collection of ids"); trusted=dict(trusted); trusted[k]=set()
        elif k in trusted: trusted=dict(trusted); trusted[k]=set(trusted[k])
    if not isinstance(data,dict): return ["data must be an object"]
    raw_tasks, raw_events = data.get("tasks"), data.get("events")
    if not isinstance(raw_tasks,list) or not isinstance(raw_events,list):
        return ["tasks and events must be arrays"]
    # duplicate task_id before dict conversion + type checks
    tasks={}
    for t in raw_tasks:
        if not isinstance(t,dict): errors.append("task entry must be an object"); continue
        tid=t.get("task_id")
        if not isinstance(tid,str): errors.append("task_id must be a string"); continue
        if tid in tasks: errors.append(f"duplicate task_id {tid}"); continue
        tasks[tid]=t
    per_day={}
    for tid,t in tasks.items():
        for f in TASK_REQUIRED:
            if f not in t: errors.append(f"task {tid}: missing {f}")
        if type(t.get("budget_yen")) is not int or t.get("budget_yen") != 0: errors.append(f"task {tid}: budget_yen must be 0")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", tid): errors.append(f"task {tid}: task_id format invalid")
        if t.get("assignee") == t.get("reviewer"): errors.append(f"task {tid}: assignee must differ from reviewer (self-review)")
        agents=trusted.get("agents")
        if not agents:
            errors.append(f"task {tid}: trusted agents list required and must not be empty")
        else:
            for role in ("issuer","assignee","reviewer"):
                if t.get(role) not in agents: errors.append(f"task {tid}: {role} not in trusted agents")
        mr=t.get("max_repair_rounds")
        if type(mr) is not int or mr<0 or mr>LIMITS["repair_rounds"]:
            errors.append(f"task {tid}: max_repair_rounds invalid")
        if "definition_sha" not in t:
            errors.append(f"task {tid}: missing definition_sha (required)")
        elif t["definition_sha"] != definition_sha(t):
            errors.append(f"task {tid}: definition tampered (definition_sha mismatch)")
        elif definition_refs is not None and definition_refs.get(tid) != t["definition_sha"]:
            errors.append(f"task {tid}: definition_sha does not match trusted external reference")
        if not isinstance(t.get("depends_on"),list) or not isinstance(t.get("output_paths"),list):
            errors.append(f"task {tid}: depends_on/output_paths must be arrays"); continue
        try:
            day=parse_dt(t["created_at"]).astimezone(JST).date().isoformat()
            per_day[day]=per_day.get(day,0)+1
            if parse_dt(t["deadline"]) < parse_dt(t["created_at"]):
                errors.append(f"task {tid}: deadline before created_at")
        except Exception: errors.append(f"task {tid}: bad datetime")
        if not t["output_paths"]: errors.append(f"task {tid}: output_paths must not be empty")
        for p in t["output_paths"]:
            if not isinstance(p,str): errors.append(f"task {tid}: output_path must be string"); continue
            pp=PurePosixPath(p)
            if pp.is_absolute() or ".." in pp.parts or not str(pp).startswith(f"{AREA}/tasks/{tid}/"):
                errors.append(f"task {tid}: output_path outside area: {p}")
        for d in t["depends_on"]:
            if not isinstance(d,str): errors.append(f"task {tid}: dependency must be string")
            elif d not in tasks: errors.append(f"task {tid}: unknown dependency {d}")
    for day,c in per_day.items():
        if c>LIMITS["per_day"]: errors.append(f"daily limit exceeded {day}: {c}>{LIMITS['per_day']}")
    seen_paths={}
    for tid,t in tasks.items():
        for p in t.get("output_paths",[]) if isinstance(t.get("output_paths"),list) else []:
            if isinstance(p,str):
                if p in seen_paths: errors.append(f"output_path claimed by multiple tasks: {p}")
                seen_paths[p]=tid
    # circular dependency
    color={k:0 for k in tasks}
    def dfs(u):
        color[u]=1
        for v in tasks[u].get("depends_on",[]):
            if v not in tasks: continue
            if color[v]==1: errors.append(f"circular dependency involving {v}"); return
            if color[v]==0: dfs(v)
        color[u]=2
    for k in tasks:
        if color[k]==0: dfs(k)

    by_task={}
    for e in raw_events:
        if not isinstance(e,dict): errors.append("event entry must be an object"); continue
        if not isinstance(e.get("task_id"),str): errors.append("event task_id must be string"); continue
        by_task.setdefault(e.get("task_id"),[]).append(e)
    seen_keys=set(); seen_ids=set(); used_refs=set()
    final_state={}; state_at={}  # tid -> list[(time,state)]
    completed_at={}
    for tid,evs in by_task.items():
        if tid not in tasks: errors.append(f"event for unknown task {tid}"); continue
        t=tasks[tid]; parents={}
        for e in evs:
            for f in EVENT_REQUIRED:
                if f not in e: errors.append(f"task {tid}: event missing {f}")
            if type(e.get("seq")) is not int: errors.append(f"task {tid}: seq must be int")
            for f in ("event_id","actor","type"):
                if not isinstance(e.get(f),str): errors.append(f"task {tid}: event {f} must be string")
            if e.get("parent_event_id") is not None and not isinstance(e.get("parent_event_id"),str):
                errors.append(f"task {tid}: parent_event_id must be string or null")
            key=(tid,repr(e.get("seq")),repr(e.get("actor")))
            if key in seen_keys: errors.append(f"task {tid}: duplicate idempotency key {key}")
            seen_keys.add(key)
            if repr(e.get("event_id")) in seen_ids: errors.append(f"duplicate event_id {e.get('event_id')}")
            seen_ids.add(repr(e.get("event_id")))
            parents.setdefault(e.get("parent_event_id") if isinstance(e.get("parent_event_id"),(str,type(None))) else repr(e.get("parent_event_id")),[]).append(e)
            if e.get("verification_code") != t.get("verification_code"):
                errors.append(f"task {tid}: verification_code mismatch in {e.get('event_id')}")
        for parent,kids in parents.items():
            if len(kids)>1: errors.append(f"task {tid}: branch at parent {parent}")
        state=None; repairs=0; expect=1; parent=None; visited=0
        prev_time=None; latest_sha=None
        try: task_created=parse_dt(t["created_at"]); task_deadline=parse_dt(t["deadline"])
        except Exception: task_created=task_deadline=None
        while True:
            kids=parents.get(parent,[])
            if len(kids)!=1: break
            e=kids[0]; visited+=1
            if e.get("seq")!=expect: errors.append(f"task {tid}: seq gap, expected {expect} got {e.get('seq')}")
            expect+=1
            try: et=parse_dt(e["created_at"])
            except Exception: errors.append(f"task {tid}: bad event datetime"); et=None
            if et and task_created and et<task_created:
                errors.append(f"task {tid}: event before task creation")
            if et and prev_time and et<prev_time:
                errors.append(f"task {tid}: event time reversal")
            if et and task_deadline and et>task_deadline:
                errors.append(f"task {tid}: event {e.get('event_id')} after deadline")
            prev_time=et or prev_time
            target=e.get("type")
            if state is None:
                if target!="proposed": errors.append(f"task {tid}: first event must be proposed, got {target}")
            elif target not in TRANSITIONS.get(state,set()):
                errors.append(f"task {tid}: invalid transition {state} -> {target}")
            actor=e.get("actor"); roles=set()
            if actor==t.get("issuer"): roles.add("issuer")
            if actor==t.get("assignee"): roles.add("assignee")
            if actor==t.get("reviewer"): roles.add("reviewer")
            if isinstance(actor,str) and actor in trusted.get("human",set()): roles.add("human")
            if isinstance(actor,str) and actor in trusted.get("system",set()): roles.add("system")
            if not (roles & ACTOR_RULES.get(target,set())):
                errors.append(f"task {tid}: actor {actor} may not issue {target}")
            if target=="delivered":
                if not e.get("deliverable_sha"): errors.append(f"task {tid}: delivered without deliverable_sha")
                latest_sha=e.get("deliverable_sha")
            if target in ("under_review","awaiting_final_approval"):
                if not e.get("deliverable_sha"):
                    errors.append(f"task {tid}: {target} requires deliverable_sha")
                elif e.get("deliverable_sha") != latest_sha:
                    errors.append(f"task {tid}: review references altered deliverable")
            if target=="completed":
                ref=e.get("approval_ref")
                if ref is not None and not isinstance(ref,str): errors.append(f"task {tid}: approval_ref must be string"); ref=None
                if not ref: errors.append(f"task {tid}: completed without approval_ref")
                elif ref in used_refs: errors.append(f"task {tid}: approval_ref reused: {ref}")
                else:
                    used_refs.add(ref); rec=approved.get(ref)
                    if rec is not None and not isinstance(rec,dict):
                        errors.append(f"task {tid}: approval record must be object"); rec=None
                    if rec is None: errors.append(f"task {tid}: approval_ref not in ledger (possible forgery): {ref}")
                    else:
                        if rec.get("task_id")!=tid: errors.append(f"task {tid}: approval bound to other task")
                        if rec.get("operation")!="complete": errors.append(f"task {tid}: approval operation mismatch")
                        if rec.get("deliverable_sha")!=latest_sha:
                            errors.append(f"task {tid}: approval invalid for current deliverable (stale/altered)")
                        if not e.get("deliverable_sha"):
                            errors.append(f"task {tid}: completed requires deliverable_sha")
                        elif e.get("deliverable_sha") != latest_sha:
                            errors.append(f"task {tid}: completed references altered deliverable")
            if target=="repair_requested":
                repairs+=1
                if isinstance(mr:=t.get("max_repair_rounds"),int) and repairs>mr:
                    errors.append(f"task {tid}: repair rounds {repairs} exceed task limit {mr}")
            state=target; parent=e.get("event_id")
            if et: state_at.setdefault(tid,[]).append((et,state))
            if state=="completed" and et: completed_at[tid]=et
            if state in TERMINAL: break
        if visited<len(evs): errors.append(f"task {tid}: unreachable/orphan events ({len(evs)-visited})")
        final_state[tid]=state
    # dependency: acceptance must be after dependency completion time
    for tid,t in tasks.items():
        starts=[tm for tm,s in state_at.get(tid,[]) if s=="accepted"]
        for d in t.get("depends_on",[]):
            if starts and (d not in completed_at or completed_at[d]>starts[0]):
                errors.append(f"task {tid}: started before dependency {d} completed")
    # temporal concurrency + proposed: sweep all state changes
    points=sorted({tm for v in state_at.values() for tm,_ in v})
    for tm in points:
        active=proposed=0
        for tid,v in state_at.items():
            cur=None
            for t2,s in v:
                if t2<=tm: cur=s
            if cur in ACTIVE: active+=1
            if cur=="proposed": proposed+=1
        if active>LIMITS["concurrent"]:
            errors.append(f"concurrency limit exceeded at {tm.isoformat()}: {active}>{LIMITS['concurrent']}"); break
        if proposed>LIMITS["proposed"]:
            errors.append(f"proposed limit exceeded at {tm.isoformat()}: {proposed}>{LIMITS['proposed']}"); break
    for tid in tasks:
        if tid not in by_task: errors.append(f"task {tid}: no events (proposed event required)")
    proposed_now=sum(1 for s in final_state.values() if s=="proposed")
    if proposed_now>LIMITS["proposed"]:
        errors.append(f"proposed limit exceeded: {proposed_now}>{LIMITS['proposed']}")
    return errors

if __name__=="__main__":
    try: data=json.load(open(sys.argv[1],encoding="utf-8"))
    except Exception as ex: print("INVALID"); print("-",ex); sys.exit(1)
    errs=validate(data)
    if errs: print("INVALID"); [print("-",e) for e in errs]; sys.exit(1)
    print("VALID")
