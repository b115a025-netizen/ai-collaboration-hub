import unittest
from adapter_sim_v7 import classify
class T(unittest.TestCase):
    def c(self, **kw):
        d=dict(response="unknown",head_before="a",head_after="a",
               parent_of_after=None,manifest_matches=False,fingerprint_matches=False)
        d.update(kw); return classify(**d)
    def test_cases(self):
        self.assertEqual(self.c(),"not_committed")
        self.assertEqual(self.c(head_after="b",parent_of_after="a",
            manifest_matches=True,fingerprint_matches=True),"committed_reconciled")
        self.assertEqual(self.c(head_after="b"),"unknown_escalated")
        self.assertEqual(self.c(response="conflict_error",head_after="b"),"rejected_terminal")
        self.assertEqual(self.c(response="conflict_error"),"unknown")
        self.assertEqual(self.c(response="success",head_after="b",parent_of_after="a",
            manifest_matches=True,fingerprint_matches=True),"committed")
        self.assertEqual(self.c(response="success",head_after="b"),"unknown")
        self.assertEqual(self.c(response="garbage"),"unknown")
if __name__=="__main__": unittest.main()
