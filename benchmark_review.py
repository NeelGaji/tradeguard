"""Compare optional advisory providers on identical synthetic release evidence."""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
import time
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

from analysis_report import review_notes
from llm_review import DEFAULT_LOCAL_MODEL, DEFAULT_MODEL, OllamaReviewer, OpenAIReviewer
from releases import digest, evaluate

CASES = {"clean": "REVIEW_REQUIRED", "duplicate-fill": "BLOCKED", "slow": "BLOCKED"}


def sample(provider, model, report, case, iteration):
    started = time.perf_counter()
    notes = review_notes(report, model)
    elapsed = round((time.perf_counter() - started) * 1000, 2)
    meta = notes.get("model_metadata", {})
    analysis = notes.get("structured_analysis")
    valid = analysis is not None and meta.get("provider") == provider
    return {
        "provider": provider, "candidate": case, "iteration": iteration,
        "decision": report["decision"], "evidence_sha256": digest(report),
        "validated": valid, "elapsed_ms": elapsed,
        "provider_latency_ms": meta.get("latency_ms") if valid else None,
        "input_tokens": meta.get("input_tokens") if valid else None,
        "output_tokens": meta.get("output_tokens") if valid else None,
        "finding_count": len(analysis["findings"]) if valid else None,
        "findings": analysis["findings"] if valid else None,
        "review_tests": analysis["review_tests"] if valid else None,
    }


def summarize(samples):
    groups = {}
    for row in samples:
        groups.setdefault((row["provider"], row["candidate"]), []).append(row)
    results = []
    for (provider, candidate), rows in groups.items():
        valid = [r for r in rows if r["validated"]]
        times = sorted(r["elapsed_ms"] for r in valid)
        def tokens(key):
            values = [r[key] for r in valid]
            return sum(values) if values and all(v is not None for v in values) else None
        results.append({
            "provider": provider, "candidate": candidate, "attempts": len(rows),
            "validated": len(valid), "validation_rate": len(valid) / len(rows),
            "median_valid_ms": round(median(times), 2) if times else None,
            "p95_valid_ms": times[math.ceil(.95 * len(times)) - 1] if times else None,
            "total_valid_input_tokens": tokens("input_tokens"),
            "total_valid_output_tokens": tokens("output_tokens"),
        })
    return results


def run_benchmark(reports, providers, repeats, progress=lambda _: None):
    if not 1 <= repeats <= 20:
        raise ValueError("repeats must be 1 to 20")
    if not providers or set(reports) != set(CASES):
        raise ValueError("Missing providers or benchmark cases")
    for case, decision in CASES.items():
        if reports[case]["decision"] != decision:
            raise ValueError("Unexpected deterministic decision: " + case)
    # Warm each provider on identical evidence; keep warm-ups separate.
    warmups = [sample(name, model, reports["clean"], "clean", 0)
               for name, model in providers.items()]
    rows = []
    for iteration in range(1, repeats + 1):
        for index, case in enumerate(CASES):
            order = list(providers.items())
            if (iteration + index) % 2 == 0:
                order.reverse()
            for name, model in order:
                row = sample(name, model, reports[case], case, iteration)
                rows.append(row)
                progress(row)
    return {"warmups": warmups, "samples": rows, "summary": summarize(rows)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Explicitly enable billable cloud and local requests")
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--orders", type=int, default=10)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--cloud-model", default=DEFAULT_MODEL)
    parser.add_argument("--local-model", default=DEFAULT_LOCAL_MODEL)
    parser.add_argument("--output", type=Path, default=Path("data/llm-benchmark-report.json"))
    args = parser.parse_args()
    if not args.live:
        parser.error("--live is required; the benchmark makes paid cloud requests")
    if not 1 <= args.repeats <= 20 or not 1 <= args.orders <= 1000:
        parser.error("repeats must be 1-20 and orders 1-1000")
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        parser.error("Set OPENAI_API_KEY in your shell first")
    providers = {"openai": OpenAIReviewer(key, args.cloud_model),
                 "ollama": OllamaReviewer(args.local_model)}
    print(f"Up to {1 + len(CASES) * args.repeats} calls per provider (including warm-up).", flush=True)
    reports = {case: evaluate(case, args.orders, args.seed)[0] for case in CASES}
    result = run_benchmark(reports, providers, args.repeats,
                           lambda r: print(r["provider"], r["candidate"], r["iteration"],
                                           f'{r["elapsed_ms"]} ms', "valid" if r["validated"] else "fallback",
                                           flush=True))
    result.update(timestamp_utc=datetime.now(timezone.utc).isoformat(),
                  host={"system": platform.system(), "machine": platform.machine(), "python": platform.python_version()},
                  models={"openai": args.cloud_model, "ollama": args.local_model},
                  orders=args.orders, seed=args.seed, repeats=args.repeats,
                  scope="Synthetic identical replay evidence; repeated inference, not model accuracy or execution latency")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    print(json.dumps(result["summary"], indent=2))
    print("Saved", args.output)
    if not all(r["validated"] for r in result["samples"] + result["warmups"]):
        raise SystemExit("Some model results fell back to deterministic notes; see report.")


if __name__ == "__main__":
    main()
