# TradeGuard

A small, independent release-validation prototype for simulated equity execution services. Inspired by the general engineering challenge of promoting changes from production-like testing to production, it does not contain proprietary systems or actual market connectivity.

## First milestone: deterministic replay gate

The Python runner creates the same synthetic order-event stream for a baseline and a candidate Java 17 order engine. The gate compares event-by-event outcomes, order status, and cumulative fill quantities, checks invariants and a modeled latency threshold, then produces evidence in JSON.

```mermaid
flowchart TD
    A[Synthetic event stream] --> B[Baseline Java engine]
    A --> C[Candidate Java engine]
    B --> D[Python regression gate]
    C --> D
    D --> E{All checks pass?}
    E -->|No| F[Blocked]
    E -->|Yes| G[Human review required]
```

### Run locally

Requirements: Java 17+ with source-file compilation support (a JDK) and Python 3.10+. No third-party dependencies or API keys are needed for this milestone.

From the project directory:

```sh
python3 tradeguard.py --candidate clean --orders 100
python3 tradeguard.py --candidate duplicate-fill --orders 100 --output duplicate-report.json
python3 tradeguard.py --candidate slow --orders 100 --output slow-report.json
python3 -m unittest discover -s tests -v
```

| Candidate | Expected gate result | Reason |
| --- | --- | --- |
| clean | REVIEW_REQUIRED | All deterministic checks pass; no automatic release |
| duplicate-fill | BLOCKED | Deliberately introduced duplicate fill handling regression |
| slow | BLOCKED | Deliberately doubled modeled event-processing costs |

### Engine model

Supported event types: NEW, ACK, REJECT, FILL, CANCEL_REQUEST, CANCEL_ACK, CANCEL_REJECT. Repeated event IDs with identical content are ignored; conflicting IDs are rejected. Partial fills can occur while a cancel is pending. A fill completing an order prevents a later cancel acknowledgement from reopening it. The event model is deliberately simplified, not a full FIX implementation.

Engine input is tab-separated event ID, order ID, event type, and quantity. Output is an ordered tab-separated state snapshot per event. The runner compares snapshot fields, not raw processing time. Candidate modes inject controlled regressions for demonstration.

### Important limitations

* All events and costs are synthetic. Modeled microsecond values are **not** measured performance, market data, or actual execution latency.
* The baseline and candidate use the same source with controlled fault switches. Separate build artifacts and version identifiers are a future step.
* The baseline is not assumed infallible; the gate also checks selected independent state invariants. It does not prove correctness for all possible events.
* This milestone only determines whether human review is required or a release is blocked. It does not perform deployment, store approvals, use an LLM, or connect to live brokers.

## Next milestones

1. Replay separate versioned engine artifacts; add seeded interleaved workloads and reconnect/recovery scenarios.
2. Add durable report and approval records, including release identity and evidence.
3. Add an optional AI evidence summarizer. It cannot override failed deterministic gates or approve a release.
4. Add a small review dashboard and CI pipeline. Use real measured benchmarks only after establishing a reproducible harness.
