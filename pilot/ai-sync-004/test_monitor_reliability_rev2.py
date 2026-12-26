import unittest,json,os,tempfile,threading
from monitor_reliability_rev2 import Monitor,PersistentState
C='a'*40;T='c'*40;S='b'*40
def snap(commit=C,tree=T): return {'commit':commit,'tree':tree,'truncated':False,'entries':[{'path':'a.md','sha':S}]}
class Tst(unittest.TestCase):
    def test_baseline_then_unchanged(self):
        m=Monitor();self.assertEqual(m.process(200,json.dumps(snap()),'t','r',C,T)['status'],'baseline_initialized')
        self.assertEqual(m.process(200,json.dumps(snap()),'t','r',C,T)['status'],'unchanged')
    def test_newline_sha_rejected(self):
        s=snap();s['entries'][0]['sha']=S+'\n';self.assertEqual(Monitor().process(200,json.dumps(s),'t','r',C,T)['status'],'integrity_error')
    def test_tree_not_commit(self):
        self.assertEqual(Monitor().process(200,json.dumps(snap(tree=C)),'t','r',C,T)['status'],'integrity_error')
    def test_cross_ref(self):
        m=Monitor();m.process(200,json.dumps(snap()),'t','r1',C,T);self.assertEqual(m.process(200,json.dumps(snap()),'t','r2',C,T)['status'],'baseline_initialized')
    def test_transient_recovery_and_duplicate(self):
        m=Monitor();m.process(200,json.dumps(snap()),'t','r',C,T)
        self.assertFalse(m.process(404,'','t','r',C,T)['duplicate_notification'])
        self.assertTrue(m.process(404,'','t','r',C,T)['duplicate_notification'])
        self.assertFalse(m.process(429,'','t','r',C,T)['duplicate_notification'])
        r=m.process(200,json.dumps(snap()),'t','r',C,T);self.assertTrue(r['recovered'])
    def test_latch_403_and_clear(self):
        m=Monitor();m.process(403,'','t','r',C,T)
        self.assertTrue(m.process(200,json.dumps(snap()),'t','r',C,T)['latched'])
        with self.assertRaises(PermissionError): m.clear_latch('r')
        m.clear_latch('r',True);self.assertEqual(m.process(200,json.dumps(snap()),'t','r',C,T)['status'],'baseline_initialized')
    def test_restart_and_corrupt(self):
        with tempfile.TemporaryDirectory() as d:
            p=os.path.join(d,'s.json');m=Monitor(p);m.process(200,json.dumps(snap()),'t','r',C,T)
            m2=Monitor(p);self.assertEqual(m2.process(200,json.dumps(snap()),'t','r',C,T)['status'],'unchanged')
            open(p,'w').write('{bad')
            with self.assertRaises(ValueError): Monitor(p)
    def test_concurrent_writers(self):
        with tempfile.TemporaryDirectory() as d:
            p=os.path.join(d,'s.json');st=PersistentState(p)
            threads=[threading.Thread(target=st.save,args=({'schema':1,'refs':{str(i):{}}},)) for i in range(10)]
            [t.start() for t in threads];[t.join() for t in threads]
            self.assertEqual(st.load()['schema'],1)
    def test_malformed_types_utf8(self):
        m=Monitor();self.assertEqual(m.process(200,b'\xff','t','r',C,T)['status'],'parse_error')
        self.assertEqual(m.process(200,'# md','t','r',C,T)['status'],'parse_error')
if __name__=='__main__':unittest.main()
