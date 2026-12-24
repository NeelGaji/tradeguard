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

## Release review console

Run the local dashboard (no dependencies beyond Python and a JDK):

```sh
python3 dashboard.py --port 8080
```

Open http://127.0.0.1:8080. Select a candidate, order count and random seed.
The runner interleaves independent order streams while preserving each order's
event sequence. It includes duplicate fills, cancel/fill races, conflicting event
IDs, unknown orders, overfills and invalid state transitions.

```mermaid
flowchart LR
    A[Seeded event stream] --> B[Baseline Java replay]
    A --> C[Candidate Java replay]
    B --> D[Python deterministic gates]
    C --> D
    D --> E[Evidence and SHA-256 identity]
    E --> F[SQLite release record]
    E --> G[Optional model review notes]
    G --> F
    F --> H[Local review dashboard]
    H --> I[Human approval or rejection]
```

Every run stores the complete report, a SHA-256 evidence digest, engine source
hash, workload hash, seed, candidate mode and review notes in SQLite.
Only a passing run can be reviewed. Approval requires a reviewer name, rationale
and matching report digest. A second review, stale digest, tampered evidence or
an attempt to approve a blocked candidate is rejected. Approval is a local
record only and does not trigger a real deployment.

### Optional model-assisted review

Without model configuration, the dashboard provides deterministic review notes.
To use an OpenAI-compatible chat endpoint, including a locally hosted model:

```sh
export TRADEGUARD_MODEL_URL=http://localhost:11434/v1/chat/completions
export TRADEGUARD_MODEL=your-installed-model
# For an authenticated endpoint, set TRADEGUARD_MODEL_KEY in your shell.
python3 dashboard.py
```

Only bounded synthetic regression evidence is sent to the configured endpoint.
Model text is labeled advisory and is neither executed nor used in the gate or
approval logic. Timeouts, invalid responses and missing configuration fall back
to deterministic notes. The test suite exercises the real HTTP adapter against
a mock endpoint; no live LLM quality claim is made.

### Verification

```sh
python3 -m unittest discover -s tests -v
```

The suite tests the original engine and gate plus seeded interleaving, known
edge-case outcomes, two independent 1,000-order seeds across all three candidate
modes, real HTTP requests from the review console to the service, SQLite
persistence, evidence integrity, stale and repeat reviews, blocked approvals,
review rejection, model HTTP integration and fallback.

### Scope

This is a release-regression simulator, not a financial strategy backtest:
there are no historical prices, P&L, venues or actual orders. Candidate versions
are controlled fault modes of the same Java source rather than separate
production binaries. Latency is modeled, not measured. The dashboard binds to
loopback and has no authentication or production deployment integration. The
hash detects accidental evidence changes; it is not a cryptographic signature
or tamper-proof audit ledger. Reviewer names are self-entered in this local demo.
