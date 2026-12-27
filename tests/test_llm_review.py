"""Network-free cloud provider integration and adversarial advisory tests."""
import copy
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from analysis_report import configured_model, review_notes
from dashboard import make_server
from llm_review import ModelResult, OpenAIReviewer, REVIEW_TESTS, SYSTEM, model_input, validate_plan
from releases import ReleaseStore, evaluate


def sample_plan(context):
    # Test double only: deterministic fake model response, not real inference.
    return {"findings": [
        {"gate": gate, "hypothesis_id": next(iter(options["hypotheses"])),
         "metric_ids": [options["metric_ids"][0]], "test_id": next(iter(options["tests"]))}
        for gate, options in context["gate_options"].items()
    ], "review_test_ids": ["repeat_seed"]}


def response(plan):
    return {"status": "completed", "output": [{"type": "message", "content": [
        {"type": "output_text", "text": json.dumps(plan)}
    ]}], "usage": {"input_tokens": 123, "output_tokens": 45}}


class CloudReview(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.blocked, notes = evaluate("duplicate-fill", 10, 42)
        cls.facts = notes["evidence"]
        cls.clean, _ = evaluate("clean", 10, 42)

    def transport(self, payload, key):
        self.assertEqual(key, "test-key")
        self.assertFalse(payload["store"])
        self.assertTrue(payload["text"]["format"]["strict"])
        self.assertEqual(payload["text"]["format"]["type"], "json_schema")
        self.assertLessEqual(payload["max_output_tokens"], 2000)
        schema = payload["text"]["format"]["schema"]["properties"]["review_test_ids"]
        self.assertEqual(schema["items"]["enum"], list(REVIEW_TESTS))
        self.assertEqual(schema["minItems"], 1)
        self.assertEqual(schema["maxItems"], 3)
        self.assertIn("even when gates fail", SYSTEM)
        ctx = json.loads(payload["input"][1]["content"])
        self.assertNotIn("sample_differences", ctx)
        self.assertNotIn("market_context", json.dumps(ctx))
        return response(sample_plan(ctx))

    def test_cloud_adapter_and_exact_metrics(self):
        reviewer = OpenAIReviewer("test-key", transport=self.transport)
        notes = review_notes(self.blocked, reviewer)
        self.assertEqual(notes["source"], "model-assisted")
        self.assertEqual(notes["model_metadata"]["input_tokens"], 123)
        for item in notes["structured_analysis"]["findings"]:
            for key, value in item["evidence"].items():
                self.assertEqual(value, model_input(self.facts)["metrics"][key])
        self.assertEqual(self.blocked["decision"], "BLOCKED")
        clean_notes = review_notes(self.clean, reviewer)
        self.assertEqual(clean_notes["structured_analysis"]["findings"], [])
        self.assertEqual(self.clean["decision"], "REVIEW_REQUIRED")

    def test_adversarial_plans_rejected(self):
        original = sample_plan(model_input(self.facts))
        for mutate in (
            lambda p: p.update(decision="APPROVED"),
            lambda p: p["findings"][0].update(gate="missing_gate"),
            lambda p: p["findings"][0].update(metric_ids=["fabricated_p95"]),
            lambda p: p["findings"][0].update(metric_ids=["difference_count", "difference_count"]),
            lambda p: p["findings"][0].update(hypothesis_id="made_up_root_cause"),
            lambda p: p["findings"][0].update(test_id="deploy_to_production"),
            lambda p: p["findings"][0].update(value=999999),
            lambda p: p["findings"].pop(),
            lambda p: p["findings"].__setitem__(1, copy.deepcopy(p["findings"][0])),
            lambda p: p.update(review_test_ids=["APPROVE"]),
            lambda p: p.update(review_test_ids=[]),
            lambda p: p.update(review_test_ids=["repeat_seed", "repeat_seed"]),
            lambda p: p.update(review_test_ids=[REVIEW_TESTS["repeat_seed"]]),
        ):
            plan = copy.deepcopy(original)
            mutate(plan)
            with self.subTest(plan=plan):
                with self.assertRaises(ValueError):
                    validate_plan(plan, self.facts)
                notes = review_notes(self.blocked, lambda _: ModelResult(plan, "openai", "test", 1))
                self.assertEqual(notes["source"], "deterministic")
                self.assertIn("model_error", notes)
                self.assertNotIn("structured_analysis", notes)

    def test_refusal_incomplete_malformed_and_transport_failure(self):
        for bad in (
            {"status": "incomplete"},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "{bad"}]}]},
            {"status": "completed", "output": []},
        ):
            notes = review_notes(self.blocked, OpenAIReviewer("test-key", transport=lambda p, k: bad))
            self.assertEqual(notes["source"], "deterministic")
            self.assertIn("model_error", notes)
        def fail(*_):
            raise TimeoutError("secret error must not leak")
        notes = review_notes(self.blocked, OpenAIReviewer("test-key", transport=fail))
        self.assertEqual(notes["source"], "deterministic")
        self.assertNotIn("secret error", json.dumps(notes))

    def test_opt_in_missing_key_and_legacy(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(configured_model())
            os.environ["TRADEGUARD_PROVIDER"] = "openai"
            model = configured_model()
            notes = review_notes(self.blocked, model)
            self.assertEqual(notes["source"], "deterministic")
            self.assertIn("model_error", notes)
            os.environ["OPENAI_API_KEY"] = "test-key"
            self.assertIsInstance(configured_model(), OpenAIReviewer)

    def test_privacy_allowlist(self):
        facts = copy.deepcopy(self.facts)
        facts["sample_differences"] = [{"market_context": {"symbol": "SECRET_SYMBOL", "timestamp": "SECRET_TIME"}}]
        facts["historical_replay"] = {"quotes": 3, "orders": 2, "private_key": "SECRET"}
        facts["changed_fields"]["SECRET_FIELD"] = 100
        ctx = json.dumps(model_input(facts))
        self.assertNotIn("SECRET", ctx)

    def test_dashboard_sqlite_approval_authority(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReleaseStore(Path(tmp) / "db.sqlite3")
            server = make_server(store, 0, OpenAIReviewer("test-key", transport=self.transport))
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                form = urlencode({"mode": "duplicate-fill", "orders": 10, "seed": 42}).encode()
                with urlopen(base + "/run", data=form, timeout=60) as resp:
                    rid = resp.geturl().split("/")[-1]
                    html = resp.read().decode()
                self.assertIn("Validated AI advisory", html)
                self.assertIn("BLOCKED", html)
                self.assertNotIn("Approve simulation", html)
                with urlopen(base + "/api/releases/" + rid) as resp:
                    record = json.load(resp)
                self.assertIn("structured_analysis", record["notes"])
                self.assertEqual(store.get(rid)["state"], "BLOCKED")
                data = urlencode({"reviewer": "Test", "reason": "Override", "decision": "APPROVED",
                                  "hash": record["report_hash"]}).encode()
                with self.assertRaises(HTTPError) as err:
                    urlopen(base + "/review/" + rid, data=data)
                self.assertEqual(err.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
