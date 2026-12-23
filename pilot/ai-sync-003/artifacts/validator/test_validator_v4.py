#!/usr/bin/env python3
import copy, unittest
from datetime import datetime, timezone, timedelta
from validator import validate, can_operate, definition_sha

TRUSTED={"human":{"human:keita"},"system":{"system:validator"},"agents":{"chatgpt","muse"}}
APPROVED={"chat-001":{"task_id":"t1","deliverable_sha":"sha-v1","operation":"complete"}}

def task(tid="t1",**kw):
    t={"task_id":tid,"issuer":"chatgpt","assignee":"muse","reviewer":"chatgpt",
       "created_at":"2026-12-24T09:00:00+09:00","deadline":"2026-12-27T09:00:00+09:00",
       "depends_on":[],"output_paths":[f"pilot/ai-task-002/tasks/{tid}/deliverables/out.md"],
       "verification_code":"VC-1","budget_yen":0,"max_repair_rounds":3}
    t.update(kw)
    if "definition_sha" not in kw: t["definition_sha"]=definition_sha(t)
    return t

def ev(seq,typ,actor,parent,tid="t1",hour=10,**kw):
    e={"event_id":f"{tid}-e{seq}","task_id":tid,"seq":seq,"type":typ,"actor":actor,
       "parent_event_id":parent,"created_at":f"2026-12-24T{hour:02d}:00:00+09:00","verification_code":"VC-1"}
    e.update(kw); return e

def happy():
    evs=[ev(1,"proposed","chatgpt",None,hour=9),ev(2,"accepted","muse","t1-e1"),
         ev(3,"in_progress","muse","t1-e2",hour=11),
         ev(4,"delivered","muse","t1-e3",hour=12,deliverable_sha="sha-v1"),
         ev(5,"under_review","chatgpt","t1-e4",hour=13,deliverable_sha="sha-v1"),
         ev(6,"awaiting_final_approval","chatgpt","t1-e5",hour=14,deliverable_sha="sha-v1"),
         ev(7,"completed","human:keita","t1-e6",hour=15,approval_ref="chat-001",deliverable_sha="sha-v1")]
    return {"tasks":[task()],"events":evs}

class T(unittest.TestCase):
    def refs(self,d):
        try: return {t["task_id"]:t.get("definition_sha") for t in d.get("tasks",[]) if isinstance(t,dict)}
        except Exception: return {}
    def ok(self,d,approved=None): self.assertEqual(validate(d,approved=approved or APPROVED,trusted=TRUSTED,definition_refs=self.refs(d)),[])
    def bad(self,d,needle,approved=None):
        errs=validate(d,approved=approved or APPROVED,trusted=TRUSTED,definition_refs=self.refs(d))
        self.assertTrue(any(needle in e for e in errs),errs)
    # --- original 20 cases, adapted to final-approval flow ---
    def test_happy(self): self.ok(happy())
    def test_invalid_transition(self):
        d=happy(); d["events"][1]["type"]="delivered"; self.bad(d,"invalid transition")
    def test_branch(self):
        d=happy(); e=ev(3,"in_progress","muse","t1-e2"); e["event_id"]="t1-e3b"; d["events"].append(e); self.bad(d,"branch")
    def test_duplicate(self):
        d=happy(); d["events"].append(copy.deepcopy(d["events"][1])); self.bad(d,"duplicate")
    def test_deadline(self):
        d=happy(); d["events"][2]["created_at"]="2026-12-28T10:00:00+09:00"; self.bad(d,"after deadline")
    def test_approval_forgery(self):
        d=happy(); d["events"][6]["approval_ref"]="forged"; self.bad(d,"forgery")
    def test_approval_missing_ref(self):
        d=happy(); del d["events"][6]["approval_ref"]; self.bad(d,"without approval_ref")
    def test_path_traversal(self):
        d=happy(); d["tasks"][0]["output_paths"]=["pilot/ai-task-002/../../main.md"]; self.bad(d,"outside area")
    def test_path_outside(self):
        d=happy(); d["tasks"][0]["output_paths"]=["pilot/other/out.md"]; self.bad(d,"outside area")
    def test_actor_violation(self):
        d=happy(); d["events"][1]["actor"]="chatgpt"; self.bad(d,"may not issue")
    def test_verification_mismatch(self):
        d=happy(); d["events"][0]["verification_code"]="XX"; self.bad(d,"verification_code mismatch")
    def test_daily_limit(self):
        self.bad({"tasks":[task(f"t{i}") for i in range(4)],"events":[]},"daily limit")
    def test_concurrency_limit(self):
        tasks=[task(f"t{i}") for i in range(3)]; evs=[]
        for i in range(3):
            tid=f"t{i}"; evs+=[ev(1,"proposed","chatgpt",None,tid,hour=9),ev(2,"accepted","muse",f"{tid}-e1",tid)]
        self.bad({"tasks":tasks,"events":evs},"concurrency limit")
    def test_proposed_limit(self):
        tasks=[task(f"t{i}",created_at=f"2026-12-2{4+i//3}T09:00:00+09:00") for i in range(4)]
        evs=[ev(1,"proposed","chatgpt",None,f"t{i}",hour=9) for i in range(4)]
        self.bad({"tasks":tasks,"events":evs},"proposed limit")
    def test_circular(self):
        self.bad({"tasks":[task("t1",depends_on=["t2"]),task("t2",depends_on=["t1"])],"events":[]},"circular")
    def test_dependency_not_completed(self):
        d={"tasks":[task("t1"),task("t2",depends_on=["t1"])],
           "events":[ev(1,"proposed","chatgpt",None,"t2",hour=9),ev(2,"accepted","muse","t2-e1","t2")]}
        self.bad(d,"before dependency")
    def test_repair_limit(self):
        evs=[ev(1,"proposed","chatgpt",None,hour=9),ev(2,"accepted","muse","t1-e1"),ev(3,"in_progress","muse","t1-e2",hour=11)]
        seq=3; hour=12
        for r in range(4):
            seq+=1; evs.append(ev(seq,"delivered","muse",f"t1-e{seq-1}",hour=hour,deliverable_sha=f"s{r}")); hour+=1
            seq+=1; evs.append(ev(seq,"under_review","chatgpt",f"t1-e{seq-1}",hour=hour)); hour+=1
            seq+=1; evs.append(ev(seq,"repair_requested","chatgpt",f"t1-e{seq-1}",hour=hour)); hour+=1
            seq+=1; evs.append(ev(seq,"in_progress","muse",f"t1-e{seq-1}",hour=hour)); hour+=1
        self.bad({"tasks":[task()],"events":evs},"repair rounds")
    def test_budget(self):
        d=happy(); d["tasks"][0]["budget_yen"]=100; self.bad(d,"budget_yen")
    def test_seq_gap(self):
        d=happy(); d["events"][2]["seq"]=9; self.bad(d,"seq gap")
    def test_orphan(self):
        d=happy(); d["events"].append(ev(9,"stopped","human:keita","nonexistent")); self.bad(d,"orphan")
    # --- new cases from independent review ---
    def test_no_completion_without_human(self):
        d=happy(); d["events"][6]["actor"]="chatgpt"; self.bad(d,"may not issue completed")
    def test_approval_reuse(self):
        d=happy(); d["tasks"].append(task("t2"))
        evs=[ev(1,"proposed","chatgpt",None,"t2",hour=9),ev(2,"accepted","muse","t2-e1","t2",hour=16),
             ev(3,"in_progress","muse","t2-e2","t2",hour=17),ev(4,"delivered","muse","t2-e3","t2",hour=18,deliverable_sha="sha-v1"),
             ev(5,"under_review","chatgpt","t2-e4","t2",hour=19),ev(6,"awaiting_final_approval","chatgpt","t2-e5","t2",hour=20),
             ev(7,"completed","human:keita","t2-e6","t2",hour=21,approval_ref="chat-001",deliverable_sha="sha-v1")]
        d["events"]+=evs; self.bad(d,"approval_ref reused")
    def test_approval_bound_other_task(self):
        d=happy(); self.bad(d,"bound to other task",
            approved={"chat-001":{"task_id":"tX","deliverable_sha":"sha-v1","operation":"complete"}})
    def test_stale_approval_after_repair(self):
        # deliverable changed to sha-v2 after repair; old approval for sha-v1 must fail
        d=happy(); d["events"][3]["deliverable_sha"]="sha-v2"
        for i in (4,5,6): d["events"][i]["deliverable_sha"]="sha-v2"
        self.bad(d,"stale/altered")
    def test_self_declared_human_rejected(self):
        d=happy(); d["events"][6]["actor"]="human"; self.bad(d,"may not issue completed")
    def test_self_declared_reviewer_rejected(self):
        d=happy(); d["events"][4]["actor"]="reviewer"; self.bad(d,"may not issue under_review")
    def test_duplicate_task_id(self):
        self.bad({"tasks":[task(),task()],"events":[]},"duplicate task_id")
    def test_event_before_creation(self):
        d=happy(); d["events"][0]["created_at"]="2026-12-24T08:00:00+09:00"; self.bad(d,"before task creation")
    def test_time_reversal(self):
        d=happy(); d["events"][3]["created_at"]="2026-12-24T10:30:00+09:00"; self.bad(d,"time reversal")
    def test_missing_budget(self):
        d=happy(); del d["tasks"][0]["budget_yen"]; self.bad(d,"missing budget_yen")
    def test_bad_structure(self):
        self.assertTrue(validate("nope"))
        self.assertTrue(validate({"tasks":{},"events":[]}))
        self.assertTrue(validate({"tasks":[42],"events":[None]}))
        d=happy(); d["events"][0]["seq"]="1"; self.bad(d,"seq must be int")
    def test_can_operate_trial_deadline(self):
        jst=timezone(timedelta(hours=9))
        ok,_=can_operate(datetime(2026,12,26,9,tzinfo=jst),datetime(2026,12,27,9,tzinfo=jst))
        self.assertTrue(ok)
        ok,why=can_operate(datetime(2026,12,28,9,tzinfo=jst),datetime(2026,12,27,9,tzinfo=jst))
        self.assertFalse(ok)
    def test_temporal_concurrency(self):
        # 3 active briefly, then one stops: final count ok, temporal must fail
        tasks=[task(f"t{i}") for i in range(3)]; evs=[]
        for i in range(3):
            tid=f"t{i}"; evs+=[ev(1,"proposed","chatgpt",None,tid,hour=9),ev(2,"accepted","muse",f"{tid}-e1",tid)]
        evs.append(ev(3,"stopped","human:keita","t2-e2","t2",hour=11))
        self.bad({"tasks":tasks,"events":evs},"concurrency limit")
    def test_dependency_completed_late(self):
        # t2 accepted at 10:00, t1 completes at 15:00 -> invalid even though eventually completed
        d=happy(); d["tasks"].append(task("t2",depends_on=["t1"]))
        d["events"]+=[ev(1,"proposed","chatgpt",None,"t2",hour=9),ev(2,"accepted","muse","t2-e1","t2")]
        self.bad(d,"before dependency")
    def test_task_specific_repair_limit(self):
        d={"tasks":[task(max_repair_rounds=1)],"events":[
            ev(1,"proposed","chatgpt",None,hour=9),ev(2,"accepted","muse","t1-e1"),ev(3,"in_progress","muse","t1-e2",hour=11),
            ev(4,"delivered","muse","t1-e3",hour=12,deliverable_sha="s1"),ev(5,"under_review","chatgpt","t1-e4",hour=13),
            ev(6,"repair_requested","chatgpt","t1-e5",hour=14),ev(7,"in_progress","muse","t1-e6",hour=15),
            ev(8,"delivered","muse","t1-e7",hour=16,deliverable_sha="s2"),ev(9,"under_review","chatgpt","t1-e8",hour=17),
            ev(10,"repair_requested","chatgpt","t1-e9",hour=18)]}
        self.bad(d,"exceed task limit 1")
    def test_jst_daily_limit(self):
        # 2026-12-24T16:00Z = 2026-12-25 01:00 JST; four tasks same JST day
        tasks=[task(f"t{i}",created_at="2026-12-24T16:00:00+00:00") for i in range(4)]
        self.bad({"tasks":tasks,"events":[]},"daily limit exceeded 2026-12-25")
    def test_definition_tamper(self):
        d=happy(); self.ok(d)
        d["tasks"][0]["assignee"]="someone-else"; self.bad(d,"definition tampered")
    def test_deliverable_tamper_in_review(self):
        d=happy(); d["events"][4]["deliverable_sha"]="sha-evil"; self.bad(d,"altered deliverable")


    def test_proposed_temporal(self):
        tasks=[task(f"t{i}",created_at=f"2026-12-2{4+i//3}T09:00:00+09:00") for i in range(4)]
        evs=[ev(1,"proposed","chatgpt",None,f"t{i}",hour=9) for i in range(4)]
        evs.append(ev(2,"rejected","muse","t3-e1","t3",hour=10))
        self.bad({"tasks":tasks,"events":evs},"proposed limit")
    def test_eventless_task(self):
        self.bad({"tasks":[task()],"events":[]},"no events")
    def test_self_review(self):
        d=happy(); d["tasks"][0]["reviewer"]="muse"; self.bad(d,"self-review")
    def test_untrusted_agent(self):
        d=happy(); d["tasks"][0]["issuer"]="unknown-ai"; self.bad(d,"not in trusted agents")
    def test_bad_types_no_exception(self):
        d=happy(); d["events"][1]["actor"]=["muse"]; self.bad(d,"actor must be string")
        d=happy(); d["tasks"][0]["created_at"]="2026-12-24T09:00:00"; self.bad(d,"bad datetime")
        d=happy(); d["events"][6]["approval_ref"]=["x"]; self.bad(d,"approval_ref must be string")
        self.assertTrue(validate(happy(),approved={"chat-001":"oops"},trusted=TRUSTED))
    def test_bool_not_int(self):
        d=happy(); d["tasks"][0]["budget_yen"]=False; self.bad(d,"budget_yen")
        d=happy(); d["events"][0]["seq"]=True; self.bad(d,"seq must be int")
    def test_duplicate_output_path(self):
        d=happy(); d["tasks"].append(task("t2",output_paths=d["tasks"][0]["output_paths"]))
        d["events"].append(ev(1,"proposed","chatgpt",None,"t2",hour=9)); self.bad(d,"multiple tasks")
    def test_task_id_traversal(self):
        d={"tasks":[task("../../etc")],"events":[]}; self.bad(d,"task_id format")
    def test_trusted_string_rejected(self):
        errs=validate(happy(),approved=APPROVED,trusted={"human":"human:keita","system":set(),"agents":{"chatgpt","muse"}})
        self.assertTrue(any("trusted.human" in e for e in errs),errs)


    def test_definition_sha_required(self):
        d=happy(); del d["tasks"][0]["definition_sha"]; self.bad(d,"missing definition_sha")
    def test_definition_ref_mismatch(self):
        d=happy(); errs=validate(d,approved=APPROVED,trusted=TRUSTED,definition_refs={"t1":"0"*64})
        self.assertTrue(any("external reference" in e for e in errs),errs)
    def test_agents_required(self):
        d=happy(); errs=validate(d,approved=APPROVED,trusted={"human":{"human:keita"},"system":set(),"agents":set()},definition_refs=self.refs(d))
        self.assertTrue(any("agents list required" in e for e in errs),errs)
    def test_output_path_task_specific(self):
        d=happy(); d["tasks"][0]["output_paths"]=["pilot/ai-task-002/tasks/other/out.md"]
        d["tasks"][0]["definition_sha"]=definition_sha(d["tasks"][0]); self.bad(d,"outside area")
    def test_review_requires_sha(self):
        d=happy(); del d["events"][4]["deliverable_sha"]; self.bad(d,"requires deliverable_sha")
    def test_completed_requires_sha(self):
        d=happy(); del d["events"][6]["deliverable_sha"]; self.bad(d,"completed requires deliverable_sha")

if __name__=="__main__": unittest.main(verbosity=2)
