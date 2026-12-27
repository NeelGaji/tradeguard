"""Local provider contract tests; do not require Ollama or a model download."""
import copy
import json
import os
import unittest
from unittest.mock import patch

from analysis_report import configured_model, review_notes
from llm_review import DEFAULT_LOCAL_MODEL, OllamaReviewer, model_input
from releases import evaluate
def sample_local(context):
    gates = context["gate_options"]
    plan = {"review_test_id": "repeat_seed"}
    if len(gates) > 1:
        plan["first_gate"] = next(iter(gates))
    for gate, options in gates.items():
        plan[gate] = {"hypothesis_id": next(iter(options["hypotheses"])),
                      "metric_id": options["metric_ids"][0],
                      "test_id": next(iter(options["tests"]))}
    return plan


def response(plan):
    return {"done": True, "done_reason": "stop", "message": {
        "role": "assistant", "content": json.dumps(plan)},
        "prompt_eval_count": 100, "eval_count": 20}


class LocalReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blocked, _ = evaluate("duplicate-fill", 10, 42)
        cls.clean, _ = evaluate("clean", 10, 42)

    def transport(self, payload):
        self.assertEqual(payload["model"], DEFAULT_LOCAL_MODEL)
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["options"], {"temperature": 0, "num_ctx": 4096, "num_predict": 1024})
        self.assertEqual(payload["keep_alive"], "1m")
        self.assertNotIn("tools", payload)
        context = json.loads(payload["messages"][1]["content"])
        self.assertNotIn("sample_differences", context)
        self.assertNotIn("market_context", json.dumps(context))
        plan = sample_local(context)
        self.assertEqual(set(payload["format"]["required"]), set(plan))
        return response(plan)

    def test_both_candidates_and_metadata(self):
        reviewer = OllamaReviewer(transport=self.transport)
        for report, expected in ((self.clean, "REVIEW_REQUIRED"), (self.blocked, "BLOCKED")):
            notes = review_notes(report, reviewer)
            self.assertEqual(notes["model_metadata"]["provider"], "ollama")
            self.assertEqual(notes["model_metadata"]["input_tokens"], 100)
            self.assertEqual(report["decision"], expected)
            self.assertEqual(len(notes["structured_analysis"]["findings"]), sum(not v for v in report["gates"].values()))

    def test_invalid_or_truncated_output_falls_back(self):
        facts = review_notes(self.blocked)["evidence"]
        valid = sample_local(model_input(facts))
        invalid = copy.deepcopy(valid)
        gate = next(iter(model_input(facts)["gate_options"]))
        invalid[gate]["metric_id"] = "fabricated"
        missing = copy.deepcopy(valid)
        del missing[gate]
        for bad in (response(invalid), response(missing), response({**valid, 'decision': 'APPROVED'}), {"done": False}, {**response(valid), "done_reason": "length"},
                    {"done": True, "done_reason": "stop", "message": {"role": "assistant", "content": "not-json"}}):
            with self.subTest(bad=bad):
                notes = review_notes(self.blocked, OllamaReviewer(transport=lambda _: bad))
                self.assertEqual(notes["source"], "deterministic")
                self.assertIn("model_error", notes)
                self.assertEqual(self.blocked["decision"], "BLOCKED")

    def test_local_provider_config_and_no_cloud_model(self):
        with patch.dict(os.environ, {"TRADEGUARD_PROVIDER": "ollama", "OPENAI_API_KEY": "unused-secret"}, clear=True):
            model = configured_model()
            self.assertIsInstance(model, OllamaReviewer)
            self.assertEqual(model.model, DEFAULT_LOCAL_MODEL)
        def unexpected(_):
            self.fail("Cloud model name should be rejected before transport")
        notes = review_notes(self.blocked, OllamaReviewer("model:cloud", transport=unexpected))
        self.assertEqual(notes["source"], "deterministic")

    def test_connection_failure_is_safe(self):
        def fail(_):
            raise ConnectionError("private diagnostic")
        notes = review_notes(self.blocked, OllamaReviewer(transport=fail))
        self.assertEqual(notes["source"], "deterministic")
        self.assertNotIn("private diagnostic", json.dumps(notes))
