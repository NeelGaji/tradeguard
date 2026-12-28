"""Network-free benchmark contract tests."""
import copy
import unittest

from benchmark_review import CASES, run_benchmark, summarize
from llm_review import ModelResult, model_input
from releases import evaluate
from test_llm_review import sample_plan


class ReviewBenchmarkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reports = {case: evaluate(case, 10, 42)[0] for case in CASES}

    def test_identical_evidence_and_separate_warmups(self):
        def fake(provider):
            return lambda facts: ModelResult(sample_plan(model_input(facts)), provider, "test", 2, 5, 3)
        original = copy.deepcopy(self.reports)
        result = run_benchmark(self.reports, {"openai": fake("openai"), "ollama": fake("ollama")}, 2)
        self.assertEqual(len(result["warmups"]), 2)
        self.assertEqual(len(result["samples"]), 12)
        self.assertEqual(len(result["summary"]), 6)
        self.assertTrue(all(r["validated"] for r in result["samples"]))
        self.assertTrue(all(r["total_valid_input_tokens"] == 10 for r in result["summary"]))
        self.assertEqual(self.reports, original)
        for case in CASES:
            rows = [r for r in result["samples"] if r["candidate"] == case]
            self.assertEqual(len({r["evidence_sha256"] for r in rows}), 1)
            self.assertEqual({r["decision"] for r in rows}, {CASES[case]})

    def test_fallback_reported_and_no_fabricated_timing(self):
        def fail(_):
            raise ConnectionError("private diagnostic")
        result = run_benchmark(self.reports, {"ollama": fail}, 1)
        self.assertTrue(all(not r["validated"] for r in result["samples"]))
        for entry in result["summary"]:
            self.assertEqual(entry["validation_rate"], 0)
            self.assertIsNone(entry["median_valid_ms"])
            self.assertIsNone(entry["total_valid_input_tokens"])

    def test_wrong_release_decision_prevents_calls(self):
        bad = copy.deepcopy(self.reports)
        bad["clean"]["decision"] = "APPROVED"
        with self.assertRaises(ValueError):
            run_benchmark(bad, {"ollama": lambda _: self.fail("Unexpected request")}, 1)

    def test_summary_excludes_failed_calls(self):
        rows = [{"provider": "ollama", "candidate": "clean", "validated": valid,
                 "elapsed_ms": ms, "input_tokens": 10, "output_tokens": 5}
                for valid, ms in [(True, 10), (True, 30), (False, 1000)]]
        result = summarize(rows)[0]
        self.assertEqual(result["median_valid_ms"], 20)
        self.assertEqual(result["p95_valid_ms"], 30)
        self.assertEqual(result["validation_rate"], 2 / 3)
        self.assertEqual(result["total_valid_input_tokens"], 20)
