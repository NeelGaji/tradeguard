import hashlib
import json
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen
from zipfile import ZipFile

from analysis_report import evidence
from dashboard import make_server
from historical_data import read_lobster
from market_replay import Quote, evaluate_market, market_events
from releases import ReleaseStore


def fixture(path, *, date="2012-06-21", messages=None, books=None):
    """Synthetic schema fixture, never represented as historical market data."""
    if messages is None:
        messages = [f"34200.{i:09d},1,{i},30,1000000,1" for i in range(60)]
    if books is None:
        books = [f"1000100,{40 + i % 3 * 20},1000000,{30 + i % 5 * 10}" for i in range(len(messages))]
    prefix = f"TEST_{date}_34200000_57600000"
    with ZipFile(path, "w") as archive:
        archive.writestr(prefix + "_message_1.csv", "\n".join(messages) + "\n")
        archive.writestr(prefix + "_orderbook_1.csv", "\n".join(books) + "\n")


class HistoricalImporter(unittest.TestCase):
    def test_source_pair_window_precision_and_timezone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.zip"
            fixture(path)
            quotes, meta = read_lobster(path, offset=3, count=5)
            self.assertEqual(quotes[0], Quote("2012-06-21T13:30:00.000000003+00:00", "TEST", 1000000, 1000100, 60, 40))
            self.assertEqual(meta["archive_rows"], 60)
            self.assertEqual(meta["archive_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual((meta["offset"], meta["count"]), (3, 5))
            self.assertEqual((quotes, meta), read_lobster(path, offset=3, count=5))
            fixture(path, date="2012-01-03")
            quotes, _ = read_lobster(path, count=1)
            self.assertEqual(quotes[0].timestamp, "2012-01-03T14:30:00.000000000+00:00")

    def test_reject_invalid_and_misaligned_archives(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.zip"
            messages = ["34200.000000002,1,1,30,1000000,1",
                        "34200.000000001,1,2,30,1000000,1"]
            fixture(path, messages=messages)
            with self.assertRaisesRegex(ValueError, "Nonchronological"):
                read_lobster(path, count=1)
            fixture(path, messages=messages[:1], books=["1000100,40,1000000,30"] * 2)
            with self.assertRaisesRegex(ValueError, "alignment"):
                read_lobster(path, count=1)
            fixture(path, messages=messages[:1], books=["9999999999,0,1000000,30"])
            with self.assertRaisesRegex(ValueError, "top of book"):
                read_lobster(path, count=1)
            fixture(path, messages=["34200,7,0,0,-1,-1", "34201,1,1,30,1000000,1"])
            with self.assertRaisesRegex(ValueError, "halt"):
                read_lobster(path, offset=1, count=1)
            fixture(path)
            with self.assertRaisesRegex(ValueError, "exceeds available"):
                read_lobster(path, offset=50, count=20)
            path.write_bytes(b"not a zip")
            with self.assertRaisesRegex(ValueError, "Invalid LOBSTER"):
                read_lobster(path, count=1)

    def test_historical_unchanged_quotes_do_not_replenish(self):
        quotes = [Quote(f"2012-06-21T13:30:{i:02d}.000000000+00:00", "TEST", 1000000, 1000100, 10, 10)
                  for i in range(20)]
        events, ctx = market_events(quotes, 10, 42, historical=True)
        for side in ("BUY", "SELL"):
            used = sum(e.quantity for e, c in zip(events, ctx)
                       if e.kind == "FILL" and c["side"] == side and not c["retransmission"]
                       and c["fill_price_ticks"] is not None)
            self.assertLessEqual(used, 10)
        new_times = [c["timestamp"] for e, c in zip(events, ctx) if e.kind == "NEW"]
        self.assertEqual(new_times, [quotes[i].timestamp for i in range(0, 20, 2)])
        self.assertEqual((events, ctx), market_events(quotes, 10, 42, historical=True))


class HistoricalIntegration(unittest.TestCase):
    def test_dashboard_to_java_and_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.zip"
            fixture(path)
            store = ReleaseStore(Path(tmp) / "test.sqlite3")
            server = make_server(store, 0, lambda facts: "Advisory only", historical_archive=path)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{server.server_port}"
            try:
                with urlopen(base) as response:
                    self.assertIn("Historical LOBSTER Level 1", response.read().decode())
                form = {"mode": "drop-ack", "profile": "historical-lobster", "orders": 10,
                        "seed": 42, "offset": 5, "count": 40}
                with urlopen(base + "/run", data=urlencode(form).encode(), timeout=60) as response:
                    release_id = response.geturl().split("/")[-1]
                    html = response.read().decode()
                self.assertIn("BLOCKED", html)
                self.assertNotIn("Approve simulation", html)
                with urlopen(base + "/api/releases/" + release_id) as response:
                    record = json.load(response)
                report = record["report"]
                self.assertEqual(report["identity"]["historical_data"]["offset"], 5)
                self.assertEqual(report["market"]["quotes"], 40)
                self.assertGreater(report["difference_count"], 0)
                self.assertEqual(record["notes"]["source"], "model-assisted")
                self.assertNotIn("market_context", evidence(report)["sample_differences"][0])
                self.assertEqual(store.get(release_id)["state"], "BLOCKED")
                form["count"] = 1000
                with self.assertRaises(HTTPError) as raised:
                    urlopen(base + "/run", data=urlencode(form).encode(), timeout=60)
                self.assertEqual(raised.exception.code, 400)
                self.assertEqual(len(store.list()), 1)
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

    def test_clean_replay_provenance_and_reproducibility(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.zip"
            fixture(path)
            kwargs = dict(lobster_zip=path, historical_offset=5, historical_count=40)
            first = evaluate_market("clean", 10, 42, **kwargs)
            second = evaluate_market("clean", 10, 42, **kwargs)
            self.assertEqual(first["decision"], "REVIEW_REQUIRED")
            self.assertEqual(first["identity"], second["identity"])
            self.assertEqual(first["events"], second["events"])
            self.assertGreater(first["market"]["simulated_fill_events"], 0)
            with self.assertRaisesRegex(ValueError, "either"):
                evaluate_market("clean", 10, 42, csv_path=path, **kwargs)


if __name__ == "__main__":
    unittest.main()
