import unittest

from tradeguard import Event, compare, replay, workload


class ReleaseGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.events = workload(10)
        cls.baseline = replay(cls.events, "clean")

    def test_clean_candidate_requires_human_review(self):
        report = compare(self.baseline, replay(self.events, "clean"), "clean")
        self.assertEqual(report["decision"], "REVIEW_REQUIRED")
        self.assertTrue(all(report["gates"].values()))

    def test_duplicate_fill_blocks_release(self):
        report = compare(self.baseline, replay(self.events, "duplicate-fill"), "duplicate-fill")
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertGreater(report["difference_count"], 0)
        self.assertFalse(report["gates"]["invariants_pass"])
        self.assertTrue(any("Duplicate event" in f["reason"] for f in report["invariant_failures"]))

    def test_simulated_latency_blocks_release(self):
        report = compare(self.baseline, replay(self.events, "slow"), "slow")
        self.assertEqual(report["decision"], "BLOCKED")
        self.assertTrue(report["gates"]["behavior_unchanged"])
        self.assertFalse(report["gates"]["simulated_p95_within_20_percent"])

    def test_lifecycle_and_duplicate(self):
        canceled = [s for s in self.baseline if s.order_id == "O00000"]
        self.assertEqual(canceled[3].outcome, "DUPLICATE")
        self.assertEqual(canceled[3].filled, 30)
        self.assertEqual(canceled[-1].status, "CANCELED")
        cancel_rejected = [s for s in self.baseline if s.order_id == "O00001"]
        self.assertEqual(cancel_rejected[-2].status, "PARTIALLY_FILLED")
        self.assertEqual(cancel_rejected[-1].status, "FILLED")
        filled_before_cancel = [s for s in self.baseline if s.order_id == "O00002"]
        self.assertEqual(filled_before_cancel[-1].status, "FILLED")
        self.assertEqual(filled_before_cancel[-1].outcome, "INVALID")

    def test_conflicting_event_id_and_overfill(self):
        snapshots = replay([Event("1", "A", "NEW", 100), Event("2", "A", "ACK"),
                            Event("3", "A", "FILL", 30), Event("3", "A", "FILL", 40),
                            Event("4", "A", "FILL", 80)], "clean")
        self.assertEqual(snapshots[-2].outcome, "ID_CONFLICT")
        self.assertEqual(snapshots[-1].outcome, "INVALID")
        self.assertEqual(snapshots[-1].filled, 30)

    def test_workload_deterministic(self):
        self.assertEqual(workload(10), workload(10))


if __name__ == "__main__":
    unittest.main()
