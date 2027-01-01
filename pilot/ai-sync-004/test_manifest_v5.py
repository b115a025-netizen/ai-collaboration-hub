"""Tests for manifest_v5 (multi-file manifest, fail-closed)."""
import hashlib
import unittest

from manifest_v5 import build_manifest, manifest_fingerprint, \
    validate_manifest, valid_path

FILES = {"pilot/x/a.py": b"print(1)\n", "pilot/x/b.md": b"# hi\n",
         "pilot/x/sub/c.json": b"{}\n"}


class BuildTests(unittest.TestCase):
    def test_build_canonical_and_bound(self):
        entries, fp, errors = build_manifest(FILES)
        self.assertEqual(errors, [])
        self.assertEqual([e["path"] for e in entries],
                         sorted(FILES))
        for e in entries:
            self.assertEqual(e["size"], len(FILES[e["path"]]))
            self.assertEqual(
                e["sha256"],
                hashlib.sha256(FILES[e["path"]]).hexdigest())
        self.assertEqual(fp, manifest_fingerprint(entries))

    def test_order_does_not_change_fingerprint(self):
        shuffled = dict(reversed(list(FILES.items())))
        _e1, fp1, _ = build_manifest(FILES)
        entries2, fp2, _ = build_manifest(shuffled)
        self.assertEqual(fp1, fp2)
        # Manifest supplied in reverse order validates to same fp.
        _e, fp3, errors = validate_manifest(
            list(reversed(entries2)), FILES)
        self.assertEqual(errors, [])
        self.assertEqual(fp3, fp1)

    def test_empty_and_non_dict_deny(self):
        for bad in ({}, [], None, "x", 1, True):
            entries, fp, errors = build_manifest(bad)
            self.assertIsNone(entries)
            self.assertIsNone(fp)
            self.assertTrue(errors)

    def test_bad_paths_deny(self):
        bad_paths = ["", "/abs.py", "../up.py", "a/../b.py", "a/./b.py",
                     "a//b.py", "a/", ".", "..", "a\\b.py", "C:/x.py",
                     "a b.py", "a\tb.py", "a\x00b.py", "a\x7fb.py",
                     "日本語.py", ".git/config", "x/.GIT/config",
                     "-rf.py", "a./b.py", "x" * 513]
        for p in bad_paths:
            self.assertFalse(valid_path(p), p)
            entries, _fp, errors = build_manifest({p: b"x"})
            self.assertIsNone(entries, p)
            self.assertTrue(errors, p)

    def test_path_conflicts_deny(self):
        for files in ({"A.py": b"1", "a.py": b"2"},
                      {"a": b"1", "a/b.py": b"2"},
                      {"Dir/x.py": b"1", "dir": b"2"}):
            entries, _fp, errors = build_manifest(files)
            self.assertIsNone(entries, files)
            self.assertEqual(errors, ["path_conflict"])

    def test_non_bytes_deny(self):
        for data in (bytearray(b"x"), "x", None, 1, True, [120]):
            entries, _fp, errors = build_manifest({"a.py": data})
            self.assertIsNone(entries)
            self.assertEqual(errors, ["file_not_bytes"])

    def test_limits_deny(self):
        entries, _fp, errors = build_manifest(FILES, max_files=2)
        self.assertEqual(errors, ["too_many_files"])
        entries, _fp, errors = build_manifest(
            {"a.py": b"12345"}, max_file_bytes=4)
        self.assertEqual(errors, ["file_too_large"])
        entries, _fp, errors = build_manifest(
            {"a.py": b"123", "b.py": b"456"}, max_total_bytes=5)
        self.assertEqual(errors, ["total_too_large"])
        for bad in (True, 0, -1, 1.0, "3", 10 ** 9):
            entries, _fp, errors = build_manifest(FILES, max_files=bad)
            self.assertEqual(errors, ["bad_limits"], bad)


class ValidateTests(unittest.TestCase):
    def setUp(self):
        self.entries, self.fp, _ = build_manifest(FILES)

    def test_one_mismatch_denies_whole(self):
        tampered = dict(FILES)
        tampered["pilot/x/b.md"] = b"# bye\n"
        entries, fp, errors = validate_manifest(self.entries, tampered)
        self.assertIsNone(entries)
        self.assertIsNone(fp)
        self.assertEqual(errors, ["manifest_bytes_mismatch"])

    def test_extra_or_missing_file_denies(self):
        extra = dict(FILES)
        extra["pilot/x/extra.py"] = b"x"
        self.assertTrue(validate_manifest(self.entries, extra)[2])
        missing = dict(FILES)
        del missing["pilot/x/b.md"]
        self.assertTrue(validate_manifest(self.entries, missing)[2])

    def test_duplicate_path_swap_denies(self):
        dup = self.entries + [dict(self.entries[0])]
        entries, _fp, errors = validate_manifest(dup, FILES)
        self.assertIsNone(entries)
        self.assertTrue(errors)

    def test_type_slips_deny(self):
        for mutate in (
                lambda e: e.update(size=True),
                lambda e: e.update(size=1.0),
                lambda e: e.update(size="9"),
                lambda e: e.update(size=-1),
                lambda e: e.update(sha256="A" * 64),
                lambda e: e.update(sha256=0),
                lambda e: e.update(extra=1),
                lambda e: e.pop("size")):
            entries = [dict(e) for e in self.entries]
            mutate(entries[0])
            result, _fp, errors = validate_manifest(entries, FILES)
            self.assertIsNone(result)
            self.assertTrue(errors)

    def test_permitted_paths_subset(self):
        ok = validate_manifest(self.entries, FILES,
                               permitted_paths=set(FILES))
        self.assertEqual(ok[2], [])
        denied = validate_manifest(
            self.entries, FILES,
            permitted_paths={"pilot/x/a.py"})
        self.assertEqual(denied[2], ["path_not_permitted"])
        for bad in (list(FILES), "../x", {"../x"}, {1}):
            self.assertTrue(validate_manifest(
                self.entries, FILES, permitted_paths=bad)[2])


if __name__ == "__main__":
    unittest.main()
