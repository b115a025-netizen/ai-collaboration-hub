"""Read-only queue selection gate for the v0.9 sandbox. Never executes task code."""
import hashlib
import json
import re
import subprocess
import sys
import unittest

QCOMMIT = "5968b2f70029f0656eec23c4a9b1135f7d649a7f"
QSHA = "d94ec0191f1a01f561bfdf5cd2e2ae7acae562c4"
ALLOWED = {"sum_yen_by_status"}

def require(ok, msg):
    if not ok:
        raise ValueError(msg)

def pairs(items):
    out = {}
    for key, val in items:
        require(key not in out, "duplicate JSON key")
        out[key] = val
    return out

def parse(raw):
    require(len(raw) <= 65536, "oversized input")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    require(type(obj) is dict, "expected object")
    return obj

def sha(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

def read_ref(ref, path_pattern):
    commit, path, digest = (ref[k] for k in ("commit", "path", "git_blob_sha"))
    require(bool(re.fullmatch(r"[0-9a-f]{40}", commit)), "invalid commit")
    require(bool(re.fullmatch(path_pattern, path)), "unexpected path")
    require(bool(re.fullmatch(r"[0-9a-f]{40}", digest)), "invalid hash")
    raw = subprocess.check_output(["git", "show", commit + ":" + path], timeout=15)
    require(sha(raw) == digest, "blob mismatch")
    return raw

def key(entry):
    require(bool(re.fullmatch(r"task-[0-9]{4}", entry["task_id"])), "invalid task id")
    require(type(entry["revision"]) is int and 1 <= entry["revision"] <= 100, "invalid revision")
    return (entry["task_id"], entry["revision"])

def select(queue, ledger):
    require(queue["schema_version"] == ledger["schema_version"] == "0.9", "unsupported schema")
    require(queue["mode"] == "read_only" and type(queue["max_selected_tasks"]) is int and queue["max_selected_tasks"] == 1, "invalid limits")
    require(set(queue["allowed_operations"]) == ALLOWED, "operation policy mismatch")
    require(type(queue["entries"]) is list and len(queue["entries"]) <= 50, "invalid queue length")
    require(type(ledger["closed"]) is list and len(ledger["closed"]) <= 500, "invalid ledger length")
    closed = {key(e) for e in ledger["closed"]}
    seen_ids, eligible, skipped = set(), {}, []
    for e in queue["entries"]:
        k = key(e)
        eid = e["entry_id"]
        require(bool(re.fullmatch(r"e[0-9]{2,4}", eid)) and eid not in seen_ids, "duplicate or invalid entry id")
        seen_ids.add(eid)
        if k in closed or e["state"] == "closed":
            reason = "closed"
        elif e["assignee"] != "muse":
            reason = "other_assignee"
        elif e["state"] != "requested":
            reason = "not_requested"
        elif e["operation"] not in ALLOWED:
            reason = "operation_not_allowed"
        elif k in eligible:
            old = {a:b for a,b in eligible[k].items() if a != "entry_id"}
            new = {a:b for a,b in e.items() if a != "entry_id"}
            require(old == new, "conflicting duplicate task")
            reason = "duplicate"
        else:
            require(type(e.get("task_ref")) is dict, "missing task ref")
            eligible[k] = e
            continue
        skipped.append({"entry_id":eid,"reason":reason})
    candidates = list(eligible.values())
    for e in candidates[1:]:
        skipped.append({"entry_id":e["entry_id"],"reason":"run_limit"})
    return candidates[:1], skipped

def validate_task(entry, task):
    require(key(entry) == key(task) and entry["assignee"] == task["assignee"] == "muse", "task identity mismatch")
    require(entry["operation"] == task["operation"] and task["operation"] in ALLOWED, "operation mismatch")
    require(task["schema_version"] == "0.9", "task schema mismatch")
    c = task["constraints"]
    require(c == dict(read_only=True,budget_yen=0,no_code_execution=True,no_remote_writes=True,no_other_repositories=True,max_tasks=1), "task policy mismatch")

def run():
    queue = parse(read_ref(dict(commit=QCOMMIT,path="queue/inbox-v09.json",git_blob_sha=QSHA),r"queue/inbox-v09\.json"))
    ledger = parse(read_ref(queue["ledger_ref"],r"queue/closed-v09\.json"))
    chosen, skipped = select(queue, ledger)
    for entry in chosen:
        require(entry["task_ref"]["path"] == "tasks/" + entry["task_id"] + ".json", "task path mismatch")
        task = parse(read_ref(entry["task_ref"],r"tasks/task-[0-9]{4}\.json"))
        validate_task(entry,task)
        read_ref(task["input"],r"fixtures/task-0002/records\.csv")
    print("QUEUE_RESULT_JSON="+json.dumps(dict(selected=[e["entry_id"] for e in chosen],excluded=skipped),sort_keys=True))

class Tests(unittest.TestCase):
    def setUp(self):
        self.e = dict(entry_id="e01",task_id="task-0008",revision=1,assignee="muse",state="requested",operation="sum_yen_by_status",task_ref={"path":"a"})
        self.q = dict(schema_version="0.9",mode="read_only",max_selected_tasks=1,allowed_operations=["sum_yen_by_status"],entries=[self.e])
        self.l = dict(schema_version="0.9",closed=[])
    def test_normal(self):
        self.assertEqual(select(self.q,self.l)[0],[self.e])
    def test_stale(self):
        self.l["closed"]=[dict(task_id="task-0008",revision=1)]
        self.assertEqual(select(self.q,self.l),([],[dict(entry_id="e01",reason="closed")]))
    def test_duplicate(self):
        self.q["entries"].append(dict(self.e,entry_id="e02"))
        self.assertEqual(select(self.q,self.l)[1],[dict(entry_id="e02",reason="duplicate")])
    def test_conflict(self):
        self.q["entries"].append(dict(self.e,entry_id="e02",task_ref={"path":"b"}))
        with self.assertRaises(ValueError):
            select(self.q,self.l)
    def test_other_assignee(self):
        self.e["assignee"]="chatgpt"
        self.assertEqual(select(self.q,self.l)[1][0]["reason"],"other_assignee")
    def test_forbidden_operation(self):
        self.e["operation"]="unknown"
        self.assertEqual(select(self.q,self.l)[1][0]["reason"],"operation_not_allowed")
    def test_run_limit(self):
        self.q["entries"].append(dict(self.e,entry_id="e02",task_id="task-0009"))
        self.assertEqual(select(self.q,self.l)[1][0]["reason"],"run_limit")
    def test_policy_override(self):
        self.q["allowed_operations"].append("unknown")
        with self.assertRaises(ValueError):
            select(self.q,self.l)
    def test_duplicate_json_key(self):
        with self.assertRaises(ValueError):
            parse(b'{"a":1,"a":2}')

if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        unittest.main(argv=[sys.argv[0]],verbosity=2)
    else:
        try:
            run()
        except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
            print("STOP:", str(exc), file=sys.stderr)
            sys.exit(1)
