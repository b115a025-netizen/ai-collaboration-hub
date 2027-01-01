"""Tests for dryrun_v4 over the real 41f43d3 listing snapshot."""
import copy
import json
import os
import unittest

from dryrun_v4 import dry_run

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "dryrun-input-41f43d3.json")) as fh:
    LISTING = json.load(fh)


class DryRunTests(unittest.TestCase):
    def test_real_listing_ok_and_numeric(self):
        r = dry_run(copy.deepcopy(LISTING))
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["files"], 47)
        self.assertEqual(r["unique_paths"], 47)
        self.assertEqual(r["total_bytes"], 396015)
        self.assertEqual(r["by_kind"], {"ack": 10, "doc": 3,
                                        "request": 5, "source": 17,
                                        "test": 12})
        self.assertEqual(r["writes_performed"], 0)
        self.assertEqual(r["records_committed"], 0)
        self.assertFalse(r["contents_verified"])

    def test_duplicate_and_outside_prefix_rejected(self):
        bad = copy.deepcopy(LISTING)
        bad["entries"].append(dict(bad["entries"][0]))
        bad["entries"].append({"path": "pilot/other/x.py", "size": 1,
                               "sha": "a" * 40})
        bad["entries"].append({"path": "pilot/ai-sync-004/../evil.py",
                               "size": 1, "sha": "b" * 40})
        r = dry_run(bad)
        self.assertFalse(r["ok"])
        self.assertTrue(any(e.startswith("duplicate_path")
                            for e in r["errors"]))
        self.assertTrue(any(e.startswith("outside_prefix")
                            for e in r["errors"]))

    def test_bad_sha_and_size_rejected(self):
        bad = copy.deepcopy(LISTING)
        bad["entries"][0]["sha"] = "XYZ"
        bad["entries"][1]["size"] = True
        r = dry_run(bad)
        self.assertFalse(r["ok"])
        self.assertEqual(len(r["errors"]), 2)
