import unittest, json
from monitor_reliability import Monitor, validate_snapshot
C='a'*40; S='b'*40; D='c'*40
def snap(entries=None,truncated=False,commit=C):
    return {'commit':commit,'truncated':truncated,'entries':entries if entries is not None else [{'path':'a.md','sha':S}]}
class T(unittest.TestCase):
    def setUp(self): self.m=Monitor()
    def test_changed_then_unchanged(self):
        self.assertEqual(self.m.process(200,json.dumps(snap()),'t',C)['status'],'changed')
        self.assertEqual(self.m.process(200,json.dumps(snap()),'t',C)['status'],'unchanged')
    def test_404_403_429_timeout(self):
        for code in (404,403,429,None,500):
            self.assertEqual(Monitor().process(code,'','t',C)['status'],'access_error')
    def test_malformed_and_markdown(self):
        self.assertEqual(self.m.process(200,'{bad','t',C)['status'],'parse_error')
        self.assertEqual(self.m.process(200,'# Title','t',C)['status'],'parse_error')
    def test_truncated_duplicate_bad_sha(self):
        self.assertEqual(self.m.process(200,json.dumps(snap(truncated=True)),'t',C)['status'],'integrity_error')
        dup=[{'path':'a.md','sha':S},{'path':'a.md','sha':S}]
        self.assertEqual(self.m.process(200,json.dumps(snap(dup)),'t',C)['status'],'integrity_error')
        self.assertIn('bad_sha',validate_snapshot(snap([{'path':'a.md','sha':'XYZ'}])))
    def test_failure_preserves_last_good_and_recovery(self):
        self.m.process(200,json.dumps(snap()),'t',C)
        r=self.m.process(404,'','t',C); self.assertEqual(r['snapshot'],snap())
        r2=self.m.process(404,'','t',C); self.assertTrue(r2['duplicate_notification'])
        r3=self.m.process(200,json.dumps(snap()),'t',C); self.assertTrue(r3['recovered']); self.assertEqual(r3['status'],'unchanged')
    def test_failed_never_unchanged(self):
        self.assertNotEqual(Monitor().process(403,'','t',C)['status'],'unchanged')
    # --- self-attack regression tests (2026-12-26) ---
    def test_different_failure_not_duplicate(self):
        m=Monitor(); m.process(404,'','t',C)
        self.assertFalse(m.process(429,'','t',C)['duplicate_notification'])
        m=Monitor(); m.process(403,'','t',C)
        self.assertFalse(m.process(None,'','t',C)['duplicate_notification'])
        m=Monitor(); m.process(200,json.dumps(snap(truncated=True)),'t',C)
        r=m.process(200,json.dumps(snap([{'path':'a.md','sha':'XYZ'}])),'t',C)
        self.assertFalse(r['duplicate_notification'])
    def test_commit_pinning(self):
        r=self.m.process(200,json.dumps(snap(commit=D)),'t',C)
        self.assertEqual(r['status'],'integrity_error')
        self.assertIn('commit_mismatch',r['diagnostic']['errors'])
        self.assertIsNone(r['snapshot'])
    def test_last_good_not_aliasable(self):
        r=self.m.process(200,json.dumps(snap()),'t',C)
        r['snapshot']['entries'][0]['sha']=D
        self.assertEqual(self.m.process(200,json.dumps(snap()),'t',C)['status'],'unchanged')
    def test_bad_types_do_not_raise(self):
        bad={'commit':C,'truncated':False,'entries':[{'path':'a.md','sha':S,'x':{1,2}}]}
        self.assertEqual(self.m.process(200,bad,'t',C)['status'],'integrity_error')
        self.assertEqual(self.m.process(200,bad,'t',C)['status'],'integrity_error')
        self.assertEqual(Monitor().process(404,'','t',C,ref={'x'})['status'],'integrity_error')
        self.assertEqual(Monitor().process('200','','t',C)['status'],'access_error')
        self.assertEqual(Monitor().process(True,'','t',C)['status'],'access_error')
    def test_empty_entries_rejected(self):
        self.m.process(200,json.dumps(snap()),'t',C)
        r=self.m.process(200,json.dumps(snap([])),'t',C)
        self.assertEqual(r['status'],'integrity_error'); self.assertEqual(r['snapshot'],snap())
    def test_entry_order_insensitive(self):
        e=[{'path':'a.md','sha':S},{'path':'b.md','sha':D}]
        self.m.process(200,json.dumps(snap(e)),'t',C)
        self.assertEqual(self.m.process(200,json.dumps(snap(e[::-1])),'t',C)['status'],'unchanged')
    def test_path_variants_rejected(self):
        errs=validate_snapshot(snap([{'path':'./a.md','sha':S},{'path':'a//b.md','sha':S},{'path':'a.md/','sha':S}]))
        self.assertEqual(errs.count('bad_path'),3)
if __name__=='__main__': unittest.main()
