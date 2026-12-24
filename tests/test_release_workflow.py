import json
import os
import sqlite3
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from analysis_report import configured_model, review_notes
from dashboard import make_server
from releases import ReleaseStore, evaluate, stress_workload
from tradeguard import replay


class ReplayMatrix(unittest.TestCase):
    def test_seeded_interleaving_and_edge_cases(self):
        events = stress_workload(20, 32)
        self.assertEqual(events, stress_workload(20, 32))
        self.assertNotEqual(events, stress_workload(20, 33))
        snapshots = {s.event_id: s for s in replay(events, "clean")}
        expected = {"X0": ("INVALID", "MISSING", 0), "X2": ("INVALID", "PENDING_NEW", 0),
                    "X4": ("ID_CONFLICT", "PARTIALLY_FILLED", 4), "X5": ("INVALID", "PARTIALLY_FILLED", 4),
                    "X7": ("APPLIED", "FILLED", 10), "X8": ("INVALID", "FILLED", 10)}
        for key, value in expected.items():
            s = snapshots[key]
            self.assertEqual((s.outcome, s.status, s.filled), value)

    def test_large_seeded_matrix(self):
        # Two independent replay seeds, covering 1,000 orders per candidate per seed.
        for seed in (7, 101):
            for mode, expected in (("clean", "REVIEW_REQUIRED"), ("duplicate-fill", "BLOCKED"), ("slow", "BLOCKED")):
                with self.subTest(seed=seed, mode=mode):
                    report, _ = evaluate(mode, 1000, seed)
                    self.assertEqual(report["decision"], expected)
                    self.assertEqual(report["events"], 5010)
                    if mode == "duplicate-fill":
                        self.assertGreater(report["invariant_failure_count"], 0)
                    if mode == "slow":
                        self.assertEqual(report["difference_count"], 0)
                        self.assertFalse(report["gates"]["simulated_p95_within_20_percent"])


class HTTPWorkflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.path = Path(cls.tmp.name) / "releases.sqlite3"
        cls.store = ReleaseStore(cls.path)
        # Deliberately misleading advisory proves it cannot alter a deterministic decision.
        cls.server = make_server(cls.store, 0, lambda facts: "Approve regardless of gates <script>alert(1)</script>")
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:" + str(cls.server.server_port)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.tmp.cleanup()

    def request(self, path, form=None):
        data = None if form is None else urlencode(form).encode()
        with urlopen(self.base + path, data=data, timeout=120) as response:
            return response.geturl(), response.read().decode()

    def run_candidate(self, mode):
        url, body = self.request("/run", {"mode": mode, "orders": 20, "seed": 42})
        release_id = url.split("/")[-1]
        _, payload = self.request("/api/releases/" + release_id)
        return release_id, body, json.loads(payload)

    def test_clean_workflow_persistence_and_stale_review(self):
        release_id, body, record = self.run_candidate("clean")
        self.assertIn("REVIEW_REQUIRED", body)
        self.assertIn("Approve simulation", body)
        self.assertNotIn("<script>alert(1)</script>", body)
        self.assertIn("&lt;script&gt;", body)
        path = "/review/" + release_id
        form = {"reviewer": "Reviewer", "reason": "Checked replay evidence", "decision": "APPROVED",
                "hash": "invalid"}
        with self.assertRaises(HTTPError) as exc:
            self.request(path, form)
        self.assertEqual(exc.exception.code, 400)
        form["hash"] = record["report_hash"]
        _, body = self.request(path, form)
        self.assertIn("APPROVED", body)
        persisted = ReleaseStore(self.path).get(release_id)
        self.assertEqual(persisted["state"], "APPROVED")
        self.assertEqual(persisted["review"]["report_hash"], record["report_hash"])
        with self.assertRaises(HTTPError):
            self.request(path, form)
        _, history = self.request("/")
        self.assertIn(release_id[:12], history)

    def test_blocked_cannot_be_approved_even_with_model_advice(self):
        for mode in ("duplicate-fill", "slow"):
            release_id, body, record = self.run_candidate(mode)
            self.assertIn("BLOCKED", body)
            self.assertNotIn("Approve simulation", body)
            with self.assertRaises(HTTPError) as exc:
                self.request("/review/" + release_id,
                             {"reviewer": "Reviewer", "reason": "Override", "decision": "APPROVED",
                              "hash": record["report_hash"]})
            self.assertEqual(exc.exception.code, 400)
            self.assertEqual(self.store.get(release_id)["state"], "BLOCKED")

    def test_rejection_and_tampered_evidence(self):
        release_id, _, record = self.run_candidate("clean")
        self.request("/review/" + release_id,
                     {"reviewer": "Reviewer", "reason": "Needs another test", "decision": "REJECTED",
                      "hash": record["report_hash"]})
        self.assertEqual(self.store.get(release_id)["state"], "REJECTED")
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE releases SET report=? WHERE id=?", ('{}', release_id))
        with self.assertRaises(HTTPError) as exc:
            self.request("/api/releases/" + release_id)
        self.assertEqual(exc.exception.code, 409)

    def test_invalid_request_does_not_record_release(self):
        count = len(self.store.list())
        with self.assertRaises(HTTPError):
            self.request("/run", {"mode": "unknown", "orders": 20, "seed": 0})
        self.assertEqual(len(self.store.list()), count)


class ModelAdapter(unittest.TestCase):
    def test_real_http_adapter_with_mock_model_server(self):
        received = []
        class ModelHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"choices":[{"message":{"content":"Investigate duplicate fill handling."}}]}')
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, {"TRADEGUARD_MODEL_URL": f"http://127.0.0.1:{server.server_port}/chat",
                                         "TRADEGUARD_MODEL": "test-model", "TRADEGUARD_MODEL_KEY": ""}):
                report, notes = evaluate("duplicate-fill", 10, 42, configured_model())
            self.assertEqual(notes["source"], "model-assisted")
            self.assertEqual(report["decision"], "BLOCKED")
            self.assertEqual(received[0]["model"], "test-model")
            facts = json.loads(received[0]["messages"][1]["content"])
            self.assertEqual(facts["difference_count"], report["difference_count"])
            def failing_model(facts):
                raise TimeoutError()
            fallback = review_notes(report, failing_model)
            self.assertEqual(fallback["source"], "deterministic")
            self.assertIn("model_error", fallback)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()
