"""Deterministic repair experiment. Submitted JSON is data, never executable."""
import csv
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

TASK_COMMIT = "d60e55a74631bbccc4e140d785b9cbb98e99d25f"
TASK_PATH = "tasks/task-0006.json"
P1 = "sandbox/task-0006/rev1.json"
P2 = "sandbox/task-0006/rev2.json"
REPAIR = "tasks/task-0006-repair.json"
BRANCH = "refs/heads/sandbox-v07"

def require(ok, message):
    if not ok:
        raise ValueError(message)

def git(*args):
    return subprocess.check_output(["git", *args], timeout=15)

def sha(raw):
    return hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw).hexdigest()

def pairs(items):
    out = {}
    for k, v in items:
        require(k not in out, "duplicate JSON key")
        out[k] = v
    return out

def parse(raw):
    require(len(raw) <= 65536, "oversized JSON")
    result = json.loads(raw.decode("utf-8"), object_pairs_hook=pairs)
    require(type(result) is dict, "not an object")
    return result

def expected(task, raw, revision, previous=None):
    require(sha(raw) == task["input_blob_sha"], "input hash mismatch")
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"), newline="")))
    chosen = [r for r in rows if r["status"] == "accepted" and r["group"] == "lotus"]
    obj = dict(task_id=task["task_id"], revision=revision, verification_code=task["verification_code"],
               input_commit=task["input_commit"], input_blob_sha=task["input_blob_sha"],
               accepted_lotus_count=len(chosen), accepted_lotus_units=sum(int(r["units"]) for r in chosen),
               accepted_lotus_total_yen=sum(int(r["units"])*int(r["unit_yen"]) for r in chosen), status="submitted")
    if revision == 2:
        obj["previous_blob_sha"] = previous
    return obj

def mismatches(got, want):
    result = []
    for k in sorted(set(got) | set(want)):
        if k not in got:
            result.append({"field": k, "reason": "missing"})
        elif k not in want:
            result.append({"field": k, "reason": "unexpected"})
        elif type(got[k]) is not type(want[k]) or got[k] != want[k]:
            result.append({"field": k, "reason": "value_or_type_mismatch"})
    return result

def changes(base, head):
    require(all(re.fullmatch("[0-9a-f]{40}", x) and x != "0"*40 for x in (base, head)), "invalid commit")
    p = git("diff", "--name-status", "--no-renames", "-z", base, head, "--").decode().split("\0")
    require(p.pop() == "" and len(p) % 2 == 0, "invalid diff")
    return list(zip(p[::2], p[1::2]))

def validate():
    require(os.environ.get("GITHUB_REF") == BRANCH, "wrong branch")
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    head = git("rev-parse", "HEAD").decode().strip()
    require(event["after"] == head and not event.get("forced"), "wrong or forced push")
    diff = changes(event["before"], head)
    require(diff in [[("A", P1)], [("A", P2)]], "only one new revision file allowed")
    revision = 1 if diff[0][1] == P1 else 2
    task = parse(git("show", TASK_COMMIT + ":" + TASK_PATH))
    require(task["max_repair_attempts"] == 1, "invalid retry limit")
    raw = git("show", task["input_commit"] + ":" + task["input_path"])
    rev1raw = git("show", head + ":" + P1)
    first = parse(rev1raw)
    first_errors = mismatches(first, expected(task, raw, 1))
    require(first_errors == [{"field":"accepted_lotus_total_yen","reason":"value_or_type_mismatch"}], "unexpected initial control")
    if revision == 1:
        request = {"task_id":task["task_id"], "status":"revision_requested", "failed_revision":1,
                   "failed_commit":head, "failed_blob_sha":sha(rev1raw), "errors":first_errors,
                   "next_revision":2, "max_repair_attempts":1, "repair_path":P2}
        print("REPAIR_REQUEST_JSON=" + json.dumps(request, sort_keys=True))
        return 1
    # No replacement of rev1, repair instruction must already exist before rev2 push.
    previous = git("show", event["before"] + ":" + P1)
    require(previous == rev1raw, "initial revision changed")
    repair = parse(git("show", event["before"] + ":" + REPAIR))
    require(repair.get("failed_blob_sha") == sha(rev1raw) and repair.get("next_revision") == 2 and
            repair.get("max_repair_attempts") == 1 and repair.get("repair_path") == P2 and
            repair.get("task_id") == task["task_id"] and repair.get("status") == "revision_requested", "repair instruction mismatch")
    require(git("show", repair["failed_commit"] + ":" + P1) == rev1raw, "failed source mismatch")
    errors = mismatches(parse(git("show", head + ":" + P2)), expected(task, raw, 2, sha(rev1raw)))
    print("REPAIR_RESULT_JSON=" + json.dumps({"task_id":task["task_id"],"revision":2,
          "status":"passed" if not errors else "stopped", "errors":errors, "remaining_repairs":0}, sort_keys=True))
    return 1 if errors else 0

class Tests(unittest.TestCase):
    def setUp(self):
        self.raw = b"group,units,unit_yen,status\nlotus,1,880,accepted\nlotus,2,315,accepted\niris,4,1,accepted\nlotus,9,1,pending\n"
        self.task = dict(task_id="t", verification_code="x", input_commit="c", input_blob_sha=sha(self.raw))
        self.want = expected(self.task, self.raw, 1)
    def test_calculation(self):
        self.assertEqual((self.want["accepted_lotus_count"], self.want["accepted_lotus_units"], self.want["accepted_lotus_total_yen"]), (2,3,1510))
    def test_correct(self):
        self.assertEqual(mismatches(self.want,self.want),[])
    def test_wrong(self):
        self.assertEqual(mismatches(dict(self.want,accepted_lotus_total_yen=1511),self.want),[{"field":"accepted_lotus_total_yen","reason":"value_or_type_mismatch"}])
    def test_type(self):
        self.assertTrue(mismatches(dict(self.want,revision=True),self.want))
    def test_hash(self):
        with self.assertRaises(ValueError):
            expected(self.task,self.raw+b"\n",1)
    def test_duplicate(self):
        with self.assertRaises(ValueError):
            parse(b'{"a":1,"a":2}')
    def test_revision(self):
        self.assertEqual(expected(self.task,self.raw,2,"abc")["previous_blob_sha"],"abc")

if __name__ == "__main__":
    if sys.argv[1:] == ["--self-test"]:
        unittest.main(argv=[sys.argv[0]],verbosity=2)
    else:
        try:
            sys.exit(validate())
        except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
            print("STOP:", str(exc), file=sys.stderr)
            sys.exit(1)
