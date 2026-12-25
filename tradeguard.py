"""Deterministic simulated release comparison. Python 3.10+, Java 17+."""
from __future__ import annotations

import argparse
import json
import math
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "engine" / "ExecutionEngine.java"


@dataclass(frozen=True)
class Event:
    id: str
    order_id: str
    kind: str
    quantity: int = 0


@dataclass(frozen=True)
class Snapshot:
    event_id: str
    order_id: str
    outcome: str
    status: str
    quantity: int
    filled: int
    simulated_latency_us: int


def workload(order_count: int = 100) -> list[Event]:
    if not 1 <= order_count <= 10_000:
        raise ValueError("order_count must be between 1 and 10000")
    events: list[Event] = []
    for i in range(order_count):
        order = f"O{i:05d}"
        def emit(kind: str, qty: int = 0) -> Event:
            event = Event(f"E{len(events):07d}", order, kind, qty)
            events.append(event)
            return event
        emit("NEW", 100)
        if i % 5 == 4:
            emit("REJECT")
            continue
        emit("ACK")
        fill = emit("FILL", 30)
        # Exact event replay mimics a retransmission, not a new execution.
        if i % 5 == 0:
            events.append(fill)
            emit("CANCEL_REQUEST")
            emit("CANCEL_ACK")
        elif i % 5 == 1:
            emit("CANCEL_REQUEST")
            emit("FILL", 20)
            emit("CANCEL_REJECT")
            emit("FILL", 50)
        elif i % 5 == 2:
            emit("CANCEL_REQUEST")
            emit("FILL", 70)
            emit("CANCEL_ACK")  # Late cancel acknowledgement should not reopen the order.
        else:
            emit("FILL", 70)
    return events


def replay(events: list[Event], mode: str, command: list[str] | None = None) -> list[Snapshot]:
    payload = "".join(f"{e.id}\t{e.order_id}\t{e.kind}\t{e.quantity}\n" for e in events)
    proc = subprocess.run((command or ["java", str(ENGINE)]) + [mode], input=payload,
                          text=True, capture_output=True, timeout=90)
    if proc.returncode:
        raise RuntimeError(f"Java engine failed ({proc.returncode}): {proc.stderr.strip()}")
    snapshots = []
    for line in proc.stdout.splitlines():
        event_id, order_id, outcome, status, qty, filled, latency = line.split("\t")
        snapshots.append(Snapshot(event_id, order_id, outcome, status, int(qty), int(filled), int(latency)))
    if len(snapshots) != len(events):
        raise RuntimeError("Engine returned wrong event count")
    for event, snapshot in zip(events, snapshots):
        if (event.id, event.order_id) != (snapshot.event_id, snapshot.order_id):
            raise RuntimeError("Engine returned out-of-order snapshots")
    return snapshots


def p95(values: list[int]) -> int:
    if not values:
        raise ValueError("No samples")
    return sorted(values)[math.ceil(len(values) * .95) - 1]


def compare(baseline: list[Snapshot], candidate: list[Snapshot], mode: str) -> dict:
    if not baseline or len(baseline) != len(candidate):
        raise ValueError("Comparable nonempty event streams required")
    differences = []
    invariant_failures = []
    terminal = {"FILLED", "CANCELED", "REJECTED"}
    previous: dict[str, Snapshot] = {}
    seen: set[str] = set()
    for index, (base, test) in enumerate(zip(baseline, candidate)):
        if (base.event_id, base.order_id) != (test.event_id, test.order_id):
            raise ValueError("Event identity mismatch")
        fields = ("outcome", "status", "quantity", "filled")
        changes = {field: {"baseline": getattr(base, field), "candidate": getattr(test, field)}
                   for field in fields if getattr(base, field) != getattr(test, field)}
        if changes:
            differences.append({"index": index, "event_id": test.event_id, "order_id": test.order_id, "changes": changes})
        prior = previous.get(test.order_id)
        checks = []
        if not 0 <= test.filled <= test.quantity:
            checks.append("Fill quantity outside order bounds")
        if test.status == "FILLED" and test.filled != test.quantity:
            checks.append("FILLED without full quantity")
        if prior and prior.status in terminal and (prior.status, prior.filled) != (test.status, test.filled):
            checks.append("Terminal order changed")
        if prior and test.event_id in seen and (prior.status, prior.filled) != (test.status, test.filled):
            checks.append("Duplicate event mutated order state")
        if prior and test.filled < prior.filled:
            checks.append("Cumulative fills decreased")
        invariant_failures.extend({"index": index, "event_id": test.event_id, "reason": check} for check in checks)
        previous[test.order_id] = test
        seen.add(test.event_id)
    old = p95([s.simulated_latency_us for s in baseline])
    new = p95([s.simulated_latency_us for s in candidate])
    delta = (new - old) / old * 100
    gates = {"behavior_unchanged": not differences, "invariants_pass": not invariant_failures,
             "simulated_p95_within_20_percent": delta <= 20}
    return {"candidate": mode, "events": len(baseline), "gates": gates,
            "decision": "REVIEW_REQUIRED" if all(gates.values()) else "BLOCKED",
            "simulated_latency_us": {"baseline_p95": old, "candidate_p95": new, "change_percent": round(delta, 2)},
            "difference_count": len(differences), "invariant_failure_count": len(invariant_failures),
            "differences": differences, "invariant_failures": invariant_failures}


def run(mode: str, orders: int = 100) -> dict:
    events = workload(orders)
    return compare(replay(events, "clean"), replay(events, mode), mode)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", choices=["clean", "duplicate-fill", "slow"], default="duplicate-fill")
    parser.add_argument("--orders", type=int, default=100)
    parser.add_argument("--output", type=Path, help="Optional JSON report path")
    args = parser.parse_args()
    report = run(args.candidate, args.orders)
    if args.output:
        args.output.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({k: v for k, v in report.items() if k not in {"differences", "invariant_failures"}}, indent=2))


if __name__ == "__main__":
    main()
