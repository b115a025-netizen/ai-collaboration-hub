import unittest
from scenario_v1 import run_scenario

class ScenarioV1Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls): cls.m = run_scenario()
    def test_outcome_sequence(self):
        self.assertEqual([o[1] for o in self.m.outcomes],
            ["recorded", "duplicate", "no_work", "denied", "denied",
             "recorded", "human_approval_pending", "rejected"])
    def test_metrics_exact(self):
        m = self.m
        self.assertEqual((m.ticks, m.recorded, m.records), (6, 2, 2))
        self.assertEqual(m.duplicate_prevented, 1)
        self.assertEqual(m.no_work, 1)
        self.assertEqual(m.denied_by_stage, {"detect": 1, "permit": 1})
    def test_human_intervention_counting(self):
        # Only re-attestation inside ticks; setup and pending final
        # approval are counted separately, never merged.
        self.assertEqual(self.m.human_interventions_during_ticks, 1)
        self.assertEqual(self.m.setup_external_gates, 1)
        self.assertEqual(self.m.human_gates_pending, 1)
    def test_review_reply_and_forgery(self):
        self.assertEqual(self.m.review_reply_accepted, 1)
        self.assertEqual(self.m.forged_review_rejected, 1)
    def test_no_duplicate_records(self):
        # 6 ticks produced exactly 2 records; duplicate/no_work/denied
        # ticks created none.
        self.assertEqual(self.m.records, self.m.recorded)

if __name__ == "__main__":
    unittest.main()
