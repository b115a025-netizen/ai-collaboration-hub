"""AI Collaboration Hub v0.6: read-only, allowlisted data verification."""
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

RULES = {
    "deliverables/task-0003-rev1.json": (
        "6f2ba075b397e2cdd0048da52ad61f62251626f0", "task-0003", "rejected", None, "rejected"
    ),
    "deliverables/task-0005-rev1.json": (
        "9599918ab73c12f5b75246ba268301c6c9ebd15f", "task-0005", "accepted", "cedar", "accepted_cedar"
    ),
}
MAX_BYTES = 65536


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(["git", *args], timeout=15)


def blob_sha(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "Duplicate JSON key")
        result[key] = value
    return result


def parse(data):
    require(len(data) <= MAX_BYTES, "Oversized JSON")
    obj = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
    require(type(obj) is dict, "Expected JSON object")
    return obj


def expected(task, raw, status, group, prefix):
    source = task["inputs"][0]
    require(blob_sha(raw) == source["git_blob_sha"], "Input SHA mismatch")
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8"), newline="")))
    chosen = [r for r in rows if r["status"] == status and (group is None or r["group"] == group)]
    result = {
        "task_id": task["task_id"], "revision": task["revision"],
        "verification_code": task["verification_code"], "input_commit": task["input_commit"],
        "input_blob_sha": source["git_blob_sha"], "status": task["output"]["status_value"],
        prefix + "_count": len(chosen),
        prefix + "_total_yen": sum(int(r["units"]) * int(r["unit_yen"]) for r in chosen),
    }
    if prefix + "_units" in task["output"]["required_fields"]:
        result[prefix + "_units"] = sum(int(r["units"]) for r in chosen)
    require(set(result) == set(task["output"]["required_fields"]), "Rule/task schema mismatch")
    return result


def check_result(data, want):
    got = parse(data)
    require(set(got) == set(want), "Missing or extra output field")
    for key, value in want.items():
        require(type(got[key]) is type(value) and got[key] == value, "Mismatch: " + key)


def check_scope(changes):
    touched = [(s, p) for s, p in changes if p.startswith("deliverables/")]
    if touched:
        require(len(changes) == 1, "Submission push must change exactly one file")
        status, path = touched[0]
        require(status == "A" and path in RULES, "Only an allowlisted new deliverable is permitted")
    return bool(touched)


def changes_between(before, head):
    require(bool(re.fullmatch(r"[0-9a-f]{40}", before)) and before != "0" * 40, "Invalid push base")
    require(bool(re.fullmatch(r"[0-9a-f]{40}", head)), "Invalid push head")
    parts = git("diff", "--name-status", "--no-renames", "-z", before, head, "--").decode("utf-8").split("\0")
    if parts[-1] == "":
        parts.pop()
    require(len(parts) % 2 == 0, "Unexpected diff format")
    return list(zip(parts[::2], parts[1::2]))


def validate_repository():
    head = git("rev-parse", "HEAD").decode().strip()
    if os.environ.get("GITHUB_EVENT_NAME") == "push":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        require(event["after"] == head, "Push head mismatch")
        checked = check_scope(changes_between(event["before"], head))
        print("Submission scope:", "PASS" if checked else "not a submission push")
    else:
        print("Submission scope: not evaluated (no push event)")
    files = set(git("ls-tree", "-r", "--name-only", "HEAD", "--", "deliverables/").decode().splitlines())
    require(files <= set(RULES), "Unknown deliverable path")
    require("deliverables/task-0003-rev1.json" in files, "Previously accepted deliverable missing")
    for path in sorted(files):
        commit, task_id, status, group, prefix = RULES[path]
        task = parse(git("show", commit + ":tasks/" + task_id + ".json"))
        require(task["task_id"] == task_id and task["output"]["path"] == path, "Pinned task mismatch")
        raw = git("show", task["input_commit"] + ":" + task["inputs"][0]["path"])
        want = expected(task, raw, status, group, prefix)
        check_result(git("show", "HEAD:" + path), want)
        print("PASS", path)
    print("Verified submissions:", len(files))


class Tests(unittest.TestCase):
    def setUp(self):
        self.raw = b"record_id,group,units,unit_yen,status\nR1,cedar,3,170,accepted\nR2,iris,2,460,pending\nR3,cedar,5,125,accepted\n"
        self.want = {"task_id": "test", "revision": 1, "verification_code": "code", "input_commit": "abc", "input_blob_sha": blob_sha(self.raw), "status": "submitted", "accepted_cedar_count": 2, "accepted_cedar_total_yen": 1135, "accepted_cedar_units": 8}
        self.task = {"task_id": "test", "revision": 1, "verification_code": "code", "input_commit": "abc", "inputs": [{"git_blob_sha": blob_sha(self.raw)}], "output": {"status_value": "submitted", "required_fields": list(self.want)}}
        self.path = "deliverables/task-0005-rev1.json"

    def test_calculation(self):
        self.assertEqual(expected(self.task, self.raw, "accepted", "cedar", "accepted_cedar"), self.want)

    def test_normal(self):
        check_result(json.dumps(self.want).encode(), self.want)

    def test_wrong_values_and_types(self):
        for key, value in [("accepted_cedar_total_yen", 1136), ("revision", True), ("input_blob_sha", "wrong"), ("status", "approved"), ("verification_code", "wrong")]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                check_result(json.dumps(dict(self.want, **{key: value})).encode(), self.want)

    def test_missing_extra(self):
        for obj in [dict(self.want, extra=1), {k: v for k, v in self.want.items() if k != "status"}]:
            with self.assertRaises(ValueError):
                check_result(json.dumps(obj).encode(), self.want)

    def test_duplicate_key(self):
        with self.assertRaises(ValueError):
            parse(b'{"a":1,"a":2}')

    def test_tampered_input(self):
        with self.assertRaises(ValueError):
            expected(self.task, self.raw + b"\n", "accepted", "cedar", "accepted_cedar")

    def test_scope_normal(self):
        self.assertTrue(check_scope([("A", self.path)]))
        self.assertFalse(check_scope([("A", "reviews/example.md")]))

    def test_scope_reject(self):
        for changes in [[("M", self.path)], [("D", self.path)], [("A", "deliverables/unknown.json")], [("A", self.path), ("M", "PROTOCOL.md")]]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                check_scope(changes)

    def test_oversized(self):
        with self.assertRaises(ValueError):
            parse(b" " * (MAX_BYTES + 1))


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--self-test"]:
            unittest.main(argv=[sys.argv[0]], verbosity=2)
        elif not sys.argv[1:]:
            validate_repository()
        else:
            raise ValueError("Unknown arguments")
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        print("FAIL:", str(exc), file=sys.stderr)
        sys.exit(1)
