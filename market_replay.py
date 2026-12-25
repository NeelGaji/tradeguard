"""Quote-driven execution simulation and isolated Java artifact replay."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from tradeguard import ENGINE, Event, compare, replay

PROFILES = ("normal", "volatile", "illiquid")
MARKET_MODES = ("clean", "duplicate-fill", "slow", "drop-ack", "late-fill")
MAX_QUOTES = 100_000


@dataclass(frozen=True)
class Quote:
    timestamp: str
    symbol: str
    bid: int  # Price expressed in units of 0.0001 USD.
    ask: int
    bid_size: int
    ask_size: int


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def price_ticks(value):
    try:
        number = Decimal(value)
        ticks = number * 10000
        if not ticks.is_finite() or not 0 < ticks <= 10**12 or ticks != ticks.to_integral_value():
            raise ValueError("Price must be positive, finite and have at most four decimal places")
        return int(ticks)
    except (InvalidOperation, TypeError) as exc:
        raise ValueError("Invalid quote price") from exc


def read_quotes(path):
    """Read chronological top-of-book snapshots from an authorized local CSV."""
    quotes = []
    previous = None
    with Path(path).open(newline="", encoding="utf-8-sig") as stream:
        reader = csv.DictReader(stream)
        required = {"timestamp", "symbol", "bid", "ask", "bid_size", "ask_size"}
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("CSV missing timestamp,symbol,bid,ask,bid_size,ask_size columns")
        for row in reader:
            if len(quotes) >= MAX_QUOTES:
                raise ValueError("CSV exceeds 100,000 quotes")
            try:
                timestamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
                if timestamp.tzinfo is None or (previous is not None and timestamp < previous):
                    raise ValueError("Quotes must have time zones and be chronological")
                symbol = row["symbol"]
                bid, ask = price_ticks(row["bid"]), price_ticks(row["ask"])
                bid_size, ask_size = int(row["bid_size"]), int(row["ask_size"])
                if not re.fullmatch(r"[A-Z0-9.\-]{1,16}", symbol) or bid > ask:
                    raise ValueError("Invalid symbol or crossed quote")
                if not 0 <= bid_size <= 10**9 or not 0 <= ask_size <= 10**9:
                    raise ValueError("Quote sizes must be nonnegative integers")
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(f"Invalid quote at CSV row {reader.line_num}: {exc}") from exc
            previous = timestamp
            quotes.append(Quote(timestamp.astimezone(timezone.utc).isoformat(), symbol, bid, ask, bid_size, ask_size))
    if not quotes:
        raise ValueError("Empty quote file")
    return quotes


def synthetic_quotes(profile, count, seed):
    if profile not in PROFILES or not 1 <= count <= MAX_QUOTES:
        raise ValueError("Invalid synthetic profile or quote count")
    rng = random.Random(seed)
    mid = 1_000_000
    start = datetime(2025, 1, 2, 14, 30, tzinfo=timezone.utc)
    volatility, spread, depth = {"normal": (200, 100, 120), "volatile": (1800, 300, 45),
                                 "illiquid": (350, 800, 8)}[profile]
    quotes = []
    for i in range(count):
        mid = max(10000, mid + rng.randint(-volatility, volatility))
        quotes.append(Quote((start + timedelta(milliseconds=i * 100)).isoformat(), "DEMO",
                            mid - spread, mid + spread, rng.randint(1, depth), rng.randint(1, depth)))
    return quotes


@dataclass
class SimOrder:
    id: str
    symbol: str
    buy: bool
    limit: int
    quantity: int
    remaining: int
    age: int = 0
    pending_cancel: bool = False


def market_events(quotes, orders, seed, *, historical=False):
    """FIFO quote-capacity model, not a venue matching engine or trading strategy."""
    if not 1 <= orders <= 1000 or len(quotes) < orders:
        raise ValueError("Require 1–1000 orders and at least one quote per order")
    rng = random.Random(seed)
    events, context, active = [], [], []
    next_id = 0
    placed = 0
    previous_depth = {}

    def emit(order, kind, quantity, quote, *, duplicate=False, price=None):
        nonlocal next_id
        event = Event(f"M{next_id:08d}", order.id, kind, quantity)
        next_id += 1
        events.append(event)
        detail = {"timestamp": quote.timestamp, "symbol": order.symbol,
                  "side": "BUY" if order.buy else "SELL", "limit_ticks": order.limit,
                  "fill_price_ticks": price, "retransmission": False}
        context.append(detail)
        if duplicate:
            events.append(event)
            context.append(dict(detail, retransmission=True))

    def cancel(order, quote):
        emit(order, "CANCEL_ACK", 0, quote)
        # A stale post-cancel notification must not change the order.
        emit(order, "FILL", 1, quote)

    for index, quote in enumerate(quotes):
        # Historical arrivals span the selected window, rather than clustering
        # at its start. Scheduling uses row indices, never future prices.
        if placed < orders and (not historical or index >= placed * len(quotes) // orders):
            buy = bool(rng.randrange(2))
            aggressive = placed % 3 != 0
            limit = (quote.ask if aggressive else quote.bid) if buy else (quote.bid if aggressive else quote.ask)
            qty = rng.randint(25, 150)
            order = SimOrder(f"O{placed:05d}", quote.symbol, buy, limit, qty, qty)
            placed += 1
            emit(order, "NEW", qty, quote)
            emit(order, "ACK", 0, quote)
            active.append(order)
        bid_depth, ask_depth = quote.bid_size, quote.ask_size
        if historical and quote.symbol in previous_depth:
            old_bid, old_ask, old_bid_size, old_ask_size, remaining_bid, remaining_ask = previous_depth[quote.symbol]
            # At an unchanged price, identical snapshots are not fresh liquidity.
            # Only observed size increases restore consumed capacity; a decrease
            # reduces it. A price change starts a new displayed level.
            if quote.bid == old_bid:
                bid_depth = min(quote.bid_size, max(0, remaining_bid + quote.bid_size - old_bid_size))
            if quote.ask == old_ask:
                ask_depth = min(quote.ask_size, max(0, remaining_ask + quote.ask_size - old_ask_size))
        for order in active[:]:
            if order.symbol != quote.symbol:
                continue
            order.age += 1
            # A pending cancellation can race with a fill on the next quote.
            eligible = quote.ask <= order.limit if order.buy else quote.bid >= order.limit
            depth = ask_depth if order.buy else bid_depth
            if eligible and depth:
                fill = min(order.remaining, depth, 30)
                price = quote.ask if order.buy else quote.bid
                emit(order, "FILL", fill, quote,
                     duplicate=(order.remaining > fill and order.age == 1), price=price)
                order.remaining -= fill
                if order.buy:
                    ask_depth -= fill
                else:
                    bid_depth -= fill
            if order.remaining == 0:
                if order.pending_cancel:
                    emit(order, "CANCEL_ACK", 0, quote)  # late acknowledgement
                active.remove(order)
            elif order.pending_cancel:
                cancel(order, quote)
                active.remove(order)
            elif order.age >= 4:
                emit(order, "CANCEL_REQUEST", 0, quote)
                order.pending_cancel = True
        if historical:
            previous_depth[quote.symbol] = (quote.bid, quote.ask, quote.bid_size, quote.ask_size, bid_depth, ask_depth)
    # Close unfilled orders at end of feed, using each symbol's last quote timestamp.
    # Use the final feed timestamp for chronological ordering even for inactive symbols.
    final = quotes[-1]
    for order in active:
        if not order.pending_cancel:
            emit(order, "CANCEL_REQUEST", 0, final)
        cancel(order, final)
    return events, context


def compile_engine(source, directory):
    source = Path(source)
    directory = Path(directory)
    directory.mkdir()
    # Snapshot the source before compilation so its recorded digest binds the build.
    snapshot = directory / "ExecutionEngine.java"
    data = source.read_bytes()
    snapshot.write_bytes(data)
    compiler = ["javac"] if shutil.which("javac") else ["java", "-m", "jdk.compiler/com.sun.tools.javac.Main"]
    proc = subprocess.run(compiler + ["-d", str(directory), str(snapshot)], capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise RuntimeError("Java compilation failed: " + proc.stderr.strip())
    classes = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(directory.glob("*.class"))}
    if "ExecutionEngine.class" not in classes:
        raise RuntimeError("Missing compiled engine")
    return {"source_sha256": hashlib.sha256(data).hexdigest(), "classes_sha256": digest(classes)}


def evaluate_market(mode, orders, seed, profile="normal", *, csv_path=None, candidate_source=None, benchmark=False,
                    lobster_zip=None, historical_offset=0, historical_count=1000):
    if mode not in MARKET_MODES:
        raise ValueError("Unknown market candidate")
    if not 1 <= orders <= 1000:
        raise ValueError("orders must be between 1 and 1000")
    if csv_path and lobster_zip:
        raise ValueError("Choose either a canonical CSV or a LOBSTER archive")
    provenance = None
    if lobster_zip:
        from historical_data import read_lobster
        quotes, provenance = read_lobster(lobster_zip, offset=historical_offset, count=historical_count)
    else:
        quotes = read_quotes(csv_path) if csv_path else synthetic_quotes(profile, orders + 8, seed)
    events, context = market_events(quotes, orders, seed, historical=provenance is not None)
    with tempfile.TemporaryDirectory(prefix="tradeguard-build-") as root:
        baseline_dir, candidate_dir = Path(root) / "baseline", Path(root) / "candidate"
        baseline = compile_engine(ENGINE, baseline_dir)
        candidate = compile_engine(candidate_source or ENGINE, candidate_dir)
        baseline_snapshots = replay(events, "clean", ["java", "-cp", str(baseline_dir), "ExecutionEngine"])
        candidate_snapshots = replay(events, mode, ["java", "-cp", str(candidate_dir), "ExecutionEngine"])
        measured = None
        if benchmark:
            from performance import benchmark_pair
            measured = benchmark_pair(baseline_dir, candidate_dir, events, mode)
    report = compare(baseline_snapshots, candidate_snapshots, mode)
    if measured:
        report["gates"].update(measured[0])
        report["performance"] = measured[1]
    # A fault mode that is not exercised is inconclusive, never a passing release.
    if mode != "clean":
        report["gates"]["fault_coverage"] = (report["difference_count"] > 0 or
                                              not report["gates"]["simulated_p95_within_20_percent"])
    if not all(report["gates"].values()):
        report["decision"] = "BLOCKED"
    report["identity"] = {
        "workload_version": 3 if provenance else 2, "workload": "market", "seed": seed, "orders": orders,
        "baseline_mode": "clean", "candidate_mode": mode,
        "baseline_build": baseline, "candidate_build": candidate,
        "quote_source": "LOBSTER historical quote archive" if provenance else "user-supplied CSV" if csv_path else "synthetic",
        "profile": "historical-lobster" if provenance else "historical-csv" if csv_path else profile,
        "quote_sha256": digest([asdict(q) for q in quotes]),
        "workload_sha256": digest({"events": [asdict(e) for e in events], "context": context}),
    }
    report["market"] = {
        "quotes": len(quotes), "symbols": sorted({q.symbol for q in quotes}),
        "first_timestamp": quotes[0].timestamp, "last_timestamp": quotes[-1].timestamp,
        "event_counts": dict(Counter(e.kind for e in events)),
        "retransmissions": sum(c["retransmission"] for c in context),
        "baseline_outcomes": dict(Counter(s.outcome for s in baseline_snapshots)),
    }
    if provenance:
        report["identity"]["historical_data"] = provenance
        report["market"]["liquidity_model"] = "Conservative displayed capacity; replenishment only on observed size increases or price changes"
        report["market"]["simulated_fill_events"] = sum(
            e.kind == "FILL" and c["fill_price_ticks"] is not None and not c["retransmission"]
            for e, c in zip(events, context))
    for diff in report["differences"]:
        diff["market_context"] = context[diff["index"]]
    return report


if __name__ == "__main__":
    from analysis_report import configured_model, review_notes
    from releases import ReleaseStore

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", choices=MARKET_MODES, default="clean")
    parser.add_argument("--profile", choices=PROFILES, default="normal")
    parser.add_argument("--orders", type=int, default=100)
    parser.add_argument("--seed", type=int, default=42)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--csv", type=Path, help="Authorized local quote CSV")
    source.add_argument("--lobster-zip", type=Path, help="Local LOBSTER Level 1 historical quote archive")
    parser.add_argument("--historical-offset", type=int, default=0, help="Zero-based starting row")
    parser.add_argument("--historical-count", type=int, default=1000, help="Number of contiguous historical rows")
    parser.add_argument("--candidate-source", type=Path, help="Alternative ExecutionEngine.java from a trusted local revision")
    parser.add_argument("--db", type=Path, help="Save report into the dashboard's SQLite database")
    parser.add_argument("--benchmark", action="store_true", help="Measure JVM performance across separate forks")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = evaluate_market(args.candidate, args.orders, args.seed, args.profile,
                             csv_path=args.csv, candidate_source=args.candidate_source, benchmark=args.benchmark,
                             lobster_zip=args.lobster_zip, historical_offset=args.historical_offset, historical_count=args.historical_count)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    if args.db:
        release_id = ReleaseStore(args.db).save(report, review_notes(report, configured_model()))
        print("Release ID:", release_id)
    print(json.dumps({k: v for k, v in report.items() if k not in ("differences", "invariant_failures")}, indent=2))
