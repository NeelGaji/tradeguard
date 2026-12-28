# TradeGuard

A small, independent release-validation prototype for simulated equity execution services. Inspired by the general engineering challenge of promoting changes from production-like testing to production, it does not contain proprietary systems or actual market connectivity.

## Architecture

```mermaid
flowchart TD
    A[Synthetic lifecycle or quote replay] --> B[Deterministic order events]
    A2[Authorized historical quotes] --> B
    B --> C[Baseline Java engine]
    B --> D[Candidate Java engine]
    C --> E[Python comparison and invariants]
    D --> E
    C --> J[Optional measured JVM benchmark]
    D --> J
    J --> E
    E --> F[Release decision and evidence digest]
    F --> G[SQLite audit record]
    F --> H[Aggregate evidence allowlist]
    H --> O[Optional OpenAI or local Ollama]
    O --> V[Validate advisory references]
    V --> G
    H -. Deterministic notes on model failure .-> G
    G --> I[Local review dashboard]
    I --> K{Deterministic gates passed?}
    K -->|No| L[Blocked]
    K -->|Yes| M[Human review]
    M --> N[Record approval or rejection]
```

The LLM is outside the release decision path. No component submits real
orders or deploys code. Cloud and local AI receive only allow-listed aggregates;
invalid responses cannot override deterministic gates.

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

### Optional validated cloud AI review

TradeGuard's default is deterministic-only. To opt into OpenAI's Responses API,
create an API key at https://platform.openai.com/api-keys and configure it in
your shell (never in repository files or chat). API billing is separate from
ChatGPT. The default model is `gpt-6.1-terra`, configurable by environment.

```sh
export TRADEGUARD_PROVIDER=openai
export TRADEGUARD_MODEL=gpt-6.1-terra
# macOS zsh: read without echoing the API key
read -s "OPENAI_API_KEY?OpenAI API key: "
export OPENAI_API_KEY
# Explicit live smoke test: two billable model requests, synthetic data only
python3 cloud_smoke.py
python3 dashboard.py
```

The cloud adapter uses strict JSON Schema to request ranked hypotheses, evidence
references and follow-up tests. The local validator rejects missing or duplicate
failed gates, unsupported hypotheses/tests and fabricated evidence IDs. Actual
metric values and gate decisions are inserted by TradeGuard, not generated by
the LLM. The hypothesis and test catalog bounds the scope; the model selects and
prioritizes possibilities rather than discovering arbitrary root causes.

The cloud request contains only allow-listed aggregate regression metrics and
the supported options, not raw quotes, order IDs, credentials, source code or
release history. The request sets `store: false`, a bounded output token limit,
and a timeout. Provider processing is governed by the provider's data policies;
`store: false` is not a guarantee of zero retention. No API secret is persisted.
The review console stores validated findings and model latency/token metadata.
The model cannot change a release decision or approve deployment. Refusals,
incomplete responses, malformed output, invalid references and transport failures
fall back to deterministic review notes.

All automated tests use fake model responses (no API keys or paid requests).
The separate smoke command exercises the actual configured provider. Run it
before claiming live model validation.

The previous OpenAI-compatible chat endpoint remains supported for compatibility:

```sh
unset TRADEGUARD_PROVIDER
export TRADEGUARD_MODEL_URL=http://localhost:11434/v1/chat/completions
export TRADEGUARD_MODEL=your-installed-model
python3 dashboard.py
```

That legacy free-text adapter is advisory and does not produce validated plans.

### Validated local AI review (Ollama)

Install Ollama from https://ollama.com/download, start the local server,
and disable cloud features in Ollama settings (or start it with
`OLLAMA_NO_CLOUD=1 ollama serve` instead of the app server). Download:

```sh
ollama pull qwen3:4b-instruct
export TRADEGUARD_PROVIDER=ollama
export TRADEGUARD_MODEL=qwen3:4b-instruct
python3 local_smoke.py
python3 dashboard.py
```

The local adapter uses the same aggregate evidence allowlist and final
validator as the cloud adapter, but a dynamic JSON Schema with one required
choice per failed gate, one evidence reference per finding and one general
review test. It normalizes these choices into the shared advisory format. Requests go to the fixed loopback endpoint
`127.0.0.1:11434/api/chat`, without a key, proxy, tools or redirects.
Context is capped at 4096 tokens, generation at 1024 tokens and idle retention
at one minute. Model names are configurable for locally installed models;
do not select cloud models or aliases to them. No automatic cloud fallback is
performed. As with cloud review, invalid output leaves the deterministic gate
intact. Use `ollama ps` immediately after a run to inspect resident model size,
and `ollama stop qwen3:4b-instruct` to unload it. Actual memory and latency
vary by model and hardware. The local smoke test must pass on a real model
before claiming live local validation; automated tests use mock responses.

### Repeatable cloud vs. local review benchmark

Start Ollama, install the local model above, and configure your OpenAI API key
in the shell. This is an explicit live test: the default of five repetitions
makes 16 requests to each provider (one warm-up plus 15 measured calls).
Cloud requests incur API charges.

```sh
python3 benchmark_review.py --live --repeats 5 --orders 10 --seed 42
ollama ps
```

Both providers receive identical evidence for clean, duplicate-fill and slow
candidates, with the call order alternated. Reports are generated once, outside
the timing loop. The output at `data/llm-benchmark-report.json` records each
attempt, its evidence digest, decision, validation result, advisory findings,
timing and token counts. Summaries report median and nearest-rank p95 wall
latency for validated calls only, plus the validation rate and token totals.
Warm-ups are recorded separately; memory residency can be inspected using
`ollama ps`. With five repetitions p95 is effectively the maximum of valid
samples. Results are an exploratory comparison of these configured systems,
not an accuracy benchmark or a controlled model-to-model performance claim:
the response schemas, model sizes, network and hardware differ.
Failed responses are counted and leave the release decision unchanged.


### Observed benchmark results

Apple M5, 16 GB unified memory.
OpenAI GPT-6.1-terra vs. local Qwen3 4B via Ollama.
Five measured repetitions per scenario per provider.

| Scenario | Cloud median | Local median | Cloud p95 | Local p95 |
|---|---:|---:|---:|---:|
| Clean | 2033 ms | 335 ms | 2218 ms | 371 ms |
| Duplicate fill | 4978 ms | 2637 ms | 5230 ms | 3096 ms |
| Slow execution | 2503 ms | 1528 ms | 2913 ms | 1856 ms |

Both providers validated 15/15 measured responses.
The local model used 3.2 GB resident memory with 100% GPU offload.

These results measure advisory inference latency and
schema validation, not model accuracy. Different model
sizes and response schemas limit direct comparison.
Five repetitions provide an exploratory benchmark.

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

This is a release-regression simulator, not a financial strategy backtest.
Historical quote inputs are optional; there are no actual orders, live venue
connections or P&L estimates. Default candidates are controlled fault modes;
market replay also supports isolated builds from separate trusted Java sources.
Modeled event costs and optional measured JVM benchmarks are distinct. The dashboard binds to
loopback and has no authentication or production deployment integration. The
hash detects accidental evidence changes; it is not a cryptographic signature
or tamper-proof audit ledger. Reviewer names are self-entered in this local demo.

## Market replay (v0.3)

The market-driven workload is separate from the original lifecycle stress
workload. Quote snapshots drive a simple FIFO simulation of limit orders
with per-side displayed liquidity limits, partial fills, cancellations,
retransmissions and stale post-cancel notifications. The generator does not
look at future quotes when placing or filling an order. Both engine builds
receive exactly the same lifecycle events in the same sequence.

Run a reproducible synthetic scenario:

```sh
python3 market_replay.py --profile normal --candidate clean --orders 1000
python3 market_replay.py --profile volatile --candidate drop-ack --orders 1000
python3 market_replay.py --profile illiquid --candidate late-fill --orders 1000
```

Candidates also support duplicate-fill and slow from earlier milestones.
The dashboard provides a workload selector for the three synthetic market
profiles. The old lifecycle stress mode remains available. A fault mode that
is not actually exercised is inconclusive and cannot pass the release gate.

### Replay authorized historical quotes

Place a local CSV export in the ignored `data/` directory. The file must
contain chronological, timezone-aware timestamps, symbol, top-of-book bid/ask
prices in USD and displayed bid/ask sizes in shares. Prices support four
decimal places. For example, this is an **illustrative synthetic** row:

```csv
timestamp,symbol,bid,ask,bid_size,ask_size
2025-01-02T14:30:00.000Z,DEMO,100.0100,100.0200,200,150
```

Use a sufficiently long file with data you are authorized to use. The import
validates missing columns, crossed quotes, negative sizes and chronology.
No historical vendor data is bundled.

```sh
python3 market_replay.py --csv data/quotes.csv --orders 100 --candidate clean --db tradeguard.sqlite3
python3 dashboard.py
```

The run appears in dashboard history. All evidence is local unless you
explicitly configure the optional model endpoint. The report includes quote
and workload hashes, source provenance, market context on differences, and
event counts. It does not retain the original quote file.

### Isolated engine builds

Market runs compile baseline and candidate into separate temporary class
directories and launch separate JVMs. Reports record source and compiled-class
hashes. The default demonstration still uses the same source with controlled
fault modes; to compare genuinely different versions, supply a compatible
trusted local candidate source:

```sh
python3 market_replay.py --candidate-source /path/to/ExecutionEngine.java --candidate clean
```

The baseline is the repository's engine source. The alternative must honor
the existing TSV protocol. The source is snapshotted before compilation.
Only use trusted local Java source, since compilation and execution run code
on your machine.

Tests exercise all five candidate modes across three market profiles,
quote-depth and limit constraints, chronology, CSV validation, independent
candidate source detection, and real dashboard HTTP/SQLite integration.

### Scope of market simulation

Quote snapshots are not actual exchange executions: displayed depth may
replenish between quotes, and the simplified FIFO model does not recreate
venue queue position, hidden liquidity, fees, trading halts, or routing.
Stale post-cancel notifications are deliberately injected invalid lifecycle
messages, not simulated venue fills. The engine validates order quantities
and states rather than price or P&L. All bundled scenarios are synthetic,
and modeled latency is still not a measured JVM benchmark.

## Measured JVM performance (v0.4)

```sh
python3 market_replay.py --profile normal --orders 1000 --candidate clean --benchmark
python3 market_replay.py --profile normal --orders 1000 --candidate slow --benchmark --db tradeguard.sqlite3
```

Select a market workload and enable **Measure JVM performance** in the
dashboard to run the same benchmark and persist the results. The optional
benchmark uses the already compiled baseline and candidate artifacts from
the functional replay; the Java harness is compiled into each isolated
directory. Three independent JVM forks per version use fixed 128 MB heap
settings, 12 warm-up replays and 20 measured replays per fork. Each replay
starts with a fresh order state machine. Fork order alternates baseline
first and candidate first. A checksum consumes results and verifies
the two measurement paths. Latency sampling (p50/p95/p99) and throughput
measurement run in distinct phases, using System.nanoTime; parsing, process
startup, IPC, and output formatting are outside measured operations.
Garbage collection count/time and heap-used delta are diagnostic only.
The heap delta is not an allocation rate or peak memory measurement.

The gate compares medians across forks: p95 is permitted a 30% increase plus
250 ns absolute allowance; throughput may decrease by at most 30%.
A relative fork spread above 50% in either p95 or throughput marks the
benchmark unstable and blocks approval until a repeat run. These are
demonstration defaults, not calibrated production service targets.
The slow candidate additionally spins for 10 microseconds per event in
the engine as a deliberately measured regression fixture, not a real
workload or exchange performance claim.

This dependency-free harness is not JMH or an exchange latency benchmark.
Results depend on CPU, JVM, JIT, OS scheduling, workload and host contention.
Repeat on a dedicated machine for meaningful comparisons. CI asserts
correct measurement plumbing and detection of a deliberately large slowdown;
it does not require noisy clean timings to pass performance gates.

## Historical market replay (LOBSTER Level 1)

Synthetic quote profiles remain useful for controlled fault injection. To exercise
the same Java release gates against actual historical quote movements, download the
[AAPL Level 1 sample](https://php.lobsterdata.com/info/DataSamples.php) from LOBSTER,
based on NASDAQ Historical TotalView-ITCH, or use an authorized local Level 1 archive.
No API key is needed for the public sample. See the
[provider's data format](https://php.lobsterdata.com/info/DataStructure.php).

```bash
python3 historical_data.py --download-sample data/aapl-2012-06-21.zip
python3 market_replay.py --lobster-zip data/aapl-2012-06-21.zip --historical-offset 0 --historical-count 1000 --orders 100 --seed 42 --candidate clean
python3 market_replay.py --lobster-zip data/aapl-2012-06-21.zip --historical-offset 30000 --historical-count 1000 --orders 100 --seed 42 --candidate slow --benchmark
python3 dashboard.py --lobster-zip data/aapl-2012-06-21.zip
```

The importer reads the paired headerless message and order-book CSVs directly
from the ZIP, checks matching session filenames, row alignment, nanosecond
chronology, bounds and book validity, and converts Eastern timestamps to UTC
using the session date. A selected window overlapping a trading halt, one-sided
or crossed book is rejected. The exact archive SHA-256, row range, quote digest
and generated workload digest are recorded in release evidence. The archive
is loaded only from a trusted local path; the dashboard accepts row offsets/counts,
not arbitrary server-side file paths.

Orders are simulated at deterministic row intervals across the selected window.
At unchanged prices, repeated snapshots do not replenish capacity already consumed
by simulated orders; observed size increases or new prices can replenish it.
This conservative heuristic is **not** an exchange queue reconstruction or a
strategy/P&L backtest: latency, order arrival, fills and broker lifecycle events
are simulated against real quote snapshots. The same events feed both isolated
Java engines. AI review receives aggregate historical replay counts rather than
vendor quote context. Human approval remains mandatory.

Data licensing: download the provider sample or use data you are authorized to
process. Do not commit or redistribute the archive or raw quote reports; the
`data/` folder and generated report files are ignored. The automated tests
generate small synthetic ZIP fixtures and run without internet. Historical
sample validation is reproducible locally using the commands above.
