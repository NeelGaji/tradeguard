import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from dashboard import make_server
from market_replay import evaluate_market
from performance import performance_gates
from releases import ReleaseStore


def metric(p95, rate):
    return {"p50_ns": p95/2, "p95_ns": p95, "p99_ns": p95*2, "events_per_second": rate,
            "heap_delta_bytes": 10, "gc_count": 0, "gc_millis": 0}


class PerformanceTests(unittest.TestCase):
    def test_gate_math_and_noise(self):
        baseline = [metric(1000, 100000)] * 3
        gates, _ = performance_gates(baseline, [metric(1100,95000)]*3)
        self.assertTrue(all(gates.values()))
        gates, _ = performance_gates(baseline, [metric(2500,50000)]*3)
        self.assertFalse(gates["measured_p95_within_threshold"])
        self.assertFalse(gates["measured_throughput_within_threshold"])
        gates, _ = performance_gates(baseline,[metric(1000,100000),metric(1000,100000),metric(3000,50000)])
        self.assertFalse(gates["benchmark_stable"])

    def test_real_jvm_slow_fixture(self):
        report = evaluate_market("slow", 100, 42, "normal", benchmark=True)
        self.assertEqual(report["decision"], "BLOCKED")
        perf = report["performance"]
        self.assertEqual(len(perf["baseline_forks"]),3)
        self.assertEqual(len(perf["candidate_forks"]),3)
        for sample in perf["baseline_forks"]+perf["candidate_forks"]:
            self.assertEqual(sample["events"], report["events"]*perf["measurement_replays"])
            self.assertLessEqual(sample["p50_ns"],sample["p95_ns"])
            self.assertLessEqual(sample["p95_ns"],sample["p99_ns"])
            self.assertGreater(sample["events_per_second"],0)
        self.assertFalse(report["gates"]["measured_p95_within_threshold"])
        self.assertFalse(report["gates"]["measured_throughput_within_threshold"])

    def test_dashboard_measured_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReleaseStore(Path(tmp)/"db.sqlite3")
            server = make_server(store,0,lambda facts: "Measured data present" if "measured_performance" in facts else "Missing")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                data = urlencode({"mode":"clean","profile":"normal","orders":100,"seed":42,"benchmark":"yes"}).encode()
                with urlopen(base+"/run",data=data,timeout=120) as response:
                    page = response.read().decode()
                    release_id = response.geturl().split("/")[-1]
                self.assertIn("Measured JVM performance",page)
                self.assertIn("Measured data present",page)
                with urlopen(base+"/api/releases/"+release_id) as response:
                    record = json.load(response)
                self.assertIn("performance",record["report"])
                self.assertIn("benchmark_stable",record["report"]["gates"])
                self.assertEqual(record["report"]["decision"], "REVIEW_REQUIRED" if all(record["report"]["gates"].values()) else "BLOCKED")
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
