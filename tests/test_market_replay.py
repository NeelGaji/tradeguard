import json
import tempfile
import threading
import unittest
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

from dashboard import make_server
from market_replay import (MARKET_MODES, PROFILES, evaluate_market, market_events, read_quotes,
                           synthetic_quotes)
from releases import ReleaseStore
from tradeguard import ENGINE


class MarketReplayTests(unittest.TestCase):
    def test_seeded_profiles_and_quote_capacity(self):
        for profile in PROFILES:
            quotes = synthetic_quotes(profile, 108, 7)
            self.assertEqual(quotes, synthetic_quotes(profile, 108, 7))
            events, context = market_events(quotes, 100, 7)
            self.assertEqual((events, context), market_events(quotes, 100, 7))
            self.assertEqual(len(events), len(context))
            self.assertEqual([c["timestamp"] for c in context], sorted((c["timestamp"] for c in context),
                             key=datetime.fromisoformat))
            lookup = {(q.timestamp, q.symbol): q for q in quotes}
            used = defaultdict(int)
            for event, detail in zip(events, context):
                if event.kind != "FILL" or detail["retransmission"] or detail["fill_price_ticks"] is None:
                    continue
                key = (detail["timestamp"], detail["symbol"], detail["side"])
                quote = lookup[key[:2]]
                used[key] += event.quantity
                if detail["side"] == "BUY":
                    self.assertLessEqual(used[key], quote.ask_size)
                    self.assertLessEqual(detail["fill_price_ticks"], detail["limit_ticks"])
                else:
                    self.assertLessEqual(used[key], quote.bid_size)
                    self.assertGreaterEqual(detail["fill_price_ticks"], detail["limit_ticks"])

    def test_market_fault_matrix(self):
        total = 0
        for profile in PROFILES:
            for mode in MARKET_MODES:
                with self.subTest(profile=profile, mode=mode):
                    report = evaluate_market(mode, 1000, 42, profile)
                    total += report["events"]
                    self.assertEqual(report["decision"], "REVIEW_REQUIRED" if mode == "clean" else "BLOCKED")
                    self.assertTrue(report["identity"]["baseline_build"]["classes_sha256"])
                    if mode == "late-fill":
                        self.assertTrue(any("Terminal order changed" in f["reason"] for f in report["invariant_failures"]))
                    if mode == "drop-ack":
                        self.assertTrue(any(d["changes"].get("outcome", {}).get("candidate") == "DROPPED" for d in report["differences"]))
                    if mode == "slow":
                        self.assertEqual(report["difference_count"], 0)
        print(f"Market replay matrix: {total:,} candidate event comparisons")

    def test_csv_ingestion_and_independent_candidate_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "quotes.csv"
            header = "timestamp,symbol,bid,ask,bid_size,ask_size\n"
            path.write_text(header + "2025-01-02T14:30:00Z,ABC,100.01,100.02,20,20\n"
                            "2025-01-02T14:30:01Z,ABC,100.00,100.01,10,20\n")
            quotes = read_quotes(path)
            self.assertEqual(quotes[0].bid, 1000100)
            source = Path(tmp) / "ExecutionEngine.java"
            source.write_text(ENGINE.read_text().replace('order.status = Status.NEW;', 'order.status = Status.REJECTED;', 1))
            report = evaluate_market("clean", 2, 42, csv_path=path, candidate_source=source)
            self.assertEqual(report["decision"], "BLOCKED")
            self.assertEqual(report["identity"]["quote_source"], "user-supplied CSV")
            self.assertNotEqual(report["identity"]["baseline_build"], report["identity"]["candidate_build"])
            self.assertGreater(report["difference_count"], 0)
            for invalid in ("2025-01-02T14:30:00,ABC,100,101,10,10\n",
                            "2025-01-02T14:30:00Z,ABC,101,100,10,10\n",
                            "2025-01-02T14:30:00Z,ABC,NaN,100,10,10\n",
                            "2025-01-02T14:30:00Z,ABC,100,101,-1,10\n"):
                path.write_text(header + invalid)
                with self.assertRaises(ValueError):
                    read_quotes(path)

    def test_market_dashboard_integration(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = ReleaseStore(Path(tmp) / "db.sqlite3")
            server = make_server(store, 0, lambda facts: "Advisory only")
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                form = urlencode({"mode": "late-fill", "profile": "illiquid", "orders": 25, "seed": 5}).encode()
                with urlopen(base + "/run", data=form, timeout=60) as response:
                    release_id = response.geturl().split("/")[-1]
                    page = response.read().decode()
                self.assertIn("Market replay", page)
                self.assertIn("BLOCKED", page)
                self.assertNotIn("Approve simulation", page)
                with urlopen(base + "/api/releases/" + release_id) as response:
                    record = json.load(response)
                self.assertEqual(record["report"]["identity"]["profile"], "illiquid")
                self.assertEqual(record["notes"]["source"], "model-assisted")
                self.assertEqual(store.get(release_id)["state"], "BLOCKED")
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
