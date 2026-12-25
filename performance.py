"""Repeated JVM benchmarks and conservative, configurable regression gates."""
import hashlib
import math
import platform
import shutil
import statistics
import subprocess
from pathlib import Path

from tradeguard import ENGINE

HARNESS = ENGINE.with_name("ExecutionBenchmark.java")


def compile_harness(directory):
    compiler = ["javac"] if shutil.which("javac") else ["java", "-m", "jdk.compiler/com.sun.tools.javac.Main"]
    proc = subprocess.run(compiler + ["-cp", str(directory), "-d", str(directory), str(HARNESS)],
                          capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise RuntimeError("Benchmark compilation failed: " + proc.stderr.strip())


def sample(directory, mode, events, warmup, repeats):
    payload = "".join(f"{e.id}\t{e.order_id}\t{e.kind}\t{e.quantity}\n" for e in events)
    proc = subprocess.run(["java", "-Xms128m", "-Xmx128m", "-cp", str(directory),
                           "ExecutionBenchmark", mode, str(warmup), str(repeats)],
                          input=payload, capture_output=True, text=True, timeout=120)
    if proc.returncode:
        raise RuntimeError("Benchmark JVM failed: " + proc.stderr.strip())
    rate, latency = [line.split("\t") for line in proc.stdout.splitlines()[-2:]]
    if rate[0] != "RATE" or latency[0] != "LAT":
        raise RuntimeError("Malformed benchmark output")
    count, elapsed, heap, gc, gc_ms, checksum = map(int, rate[1:])
    samples, p50, p95, p99, latency_checksum = map(int, latency[1:])
    if count != len(events)*repeats or samples != count or checksum != latency_checksum:
        raise RuntimeError("Benchmark count or checksum mismatch")
    if elapsed <= 0 or not 0 < p50 <= p95 <= p99 or gc < 0 or gc_ms < 0:
        raise RuntimeError("Invalid benchmark measures")
    return {"events": count, "elapsed_ns": elapsed, "events_per_second": count * 1e9 / elapsed,
            "p50_ns": p50, "p95_ns": p95, "p99_ns": p99, "heap_delta_bytes": heap,
            "gc_count": gc, "gc_millis": gc_ms, "checksum": checksum}


def summarize(samples):
    fields = ("events_per_second", "p50_ns", "p95_ns", "p99_ns", "heap_delta_bytes", "gc_count", "gc_millis")
    return {key: statistics.median(s[key] for s in samples) for key in fields}


def performance_gates(baseline, candidate, tolerance=0.30, noise_limit=0.50, minimum_ns=250):
    if not 0 < tolerance < 1 or not 0 < noise_limit < 1 or minimum_ns < 0:
        raise ValueError("Invalid benchmark thresholds")
    b, c = summarize(baseline), summarize(candidate)
    def spread(samples, key):
        values = [s[key] for s in samples]
        return (max(values)-min(values))/statistics.median(values)
    noise = max(spread(group,key) for group in (baseline,candidate)
                for key in ("p95_ns","events_per_second"))
    return {
        "measured_p95_within_threshold": c["p95_ns"] <= b["p95_ns"] * (1+tolerance) + minimum_ns,
        "measured_throughput_within_threshold": c["events_per_second"] >= b["events_per_second"] * (1-tolerance),
        "benchmark_stable": noise <= noise_limit,
    }, {"baseline": b, "candidate": c, "max_relative_spread": noise,
        "tolerance": tolerance, "noise_limit": noise_limit, "minimum_latency_allowance_ns": minimum_ns}


def benchmark_pair(baseline_dir, candidate_dir, events, mode, *, forks=3, warmup=12, repeats=20):
    if not 3 <= forks <= 7 or not 1 <= warmup <= 100 or not 1 <= repeats <= 100:
        raise ValueError("Invalid benchmark configuration")
    compile_harness(baseline_dir)
    compile_harness(candidate_dir)
    baseline, candidate = [], []
    # Alternate process order to reduce systematic first-run bias.
    for index in range(forks):
        jobs = [(baseline_dir,"clean",baseline),(candidate_dir,mode,candidate)]
        if index % 2:
            jobs.reverse()
        for directory, role, target in jobs:
            target.append(sample(directory, role, events, warmup, repeats))
    gates, summary = performance_gates(baseline,candidate)
    summary.update({"baseline_forks": baseline, "candidate_forks": candidate, "forks": forks,
                    "warmup_replays": warmup, "measurement_replays": repeats,
                    "harness_sha256": hashlib.sha256(HARNESS.read_bytes()).hexdigest(),
                    "java_version": subprocess.run(["java","-version"], capture_output=True,text=True,check=True).stderr.strip(),
                    "host": platform.platform(), "scope": "Single-thread engine.apply; excludes parsing, IPC and startup",
                    "heap_note": "Heap used delta for throughput phase; not peak memory or allocation rate"})
    return gates, summary
