"""Evidence-grounded review notes. A model is advisory, never a release gate."""
import json
import copy
from dataclasses import asdict
import os
from collections import Counter
from urllib.request import Request, urlopen

from llm_review import (DEFAULT_MODEL, DEFAULT_LOCAL_MODEL, ModelResult,
                        OllamaReviewer, OpenAIReviewer, validate_plan)


def evidence(report):
    facts = {
        "events": report["events"],
        "decision": report["decision"],
        "gates": report["gates"],
        "latency": report["simulated_latency_us"],
        "difference_count": report["difference_count"],
        "invariant_failure_count": report["invariant_failure_count"],
        "changed_fields": dict(Counter(field for diff in report["differences"]
                                       for field in diff["changes"])),
        "invariant_reasons": dict(Counter(f["reason"] for f in report["invariant_failures"])),
        "sample_differences": report["differences"][:5],
    }
    if report.get("identity", {}).get("profile") == "historical-lobster":
        # Don't send vendor quote timestamps, symbols or prices to advisory models.
        facts["sample_differences"] = [
            {key: value for key, value in diff.items() if key != "market_context"}
            for diff in facts["sample_differences"]
        ]
        facts["historical_replay"] = {
            "quotes": report["market"]["quotes"],
            "orders": report["identity"]["orders"],
            "simulated_fill_events": report["market"]["simulated_fill_events"],
            "scope": "Historical quote-driven simulation; not actual exchange fills",
        }
    if "performance" in report:
        perf = report["performance"]
        facts["measured_performance"] = {key: perf[key] for key in ("baseline", "candidate", "max_relative_spread", "scope")}
    return facts


def review_notes(report, model=None):
    facts = evidence(report)
    failed = [name for name, passed in facts["gates"].items() if not passed]
    summary = (
        "Failed checks: " + ", ".join(failed) + ". Investigate before rerunning."
        if failed else "All configured checks passed. Human review is still required."
    )
    result = {"source": "deterministic", "summary": summary, "evidence": facts}
    if model is not None:
        try:
            note = model(copy.deepcopy(facts))
            if isinstance(note, ModelResult):
                analysis = validate_plan(note.plan, facts)
                metadata = asdict(note)
                del metadata["plan"]
                result.update(source="model-assisted", advisory="Validated evidence references. Hypotheses are not confirmed root causes.",
                              structured_analysis=analysis, model_metadata=metadata)
            else:
                # Legacy unstructured callbacks remain supported, but are not validated plans.
                if not isinstance(note, str) or not note.strip() or len(note) > 4000:
                    raise ValueError("Invalid model response")
                result.update(source="model-assisted", advisory=note.strip())
        except Exception:
            # Never let a model/network failure invalidate or override the evidence.
            result["model_error"] = "Model unavailable or invalid response; using deterministic notes."
    return result


def configured_model():
    """Explicit cloud opt-in; retain legacy chat-compatible adapters."""
    provider = os.environ.get("TRADEGUARD_PROVIDER", "").strip().lower()
    if provider == "openai":
        return OpenAIReviewer(os.environ.get("OPENAI_API_KEY", ""),
                              os.environ.get("TRADEGUARD_MODEL", DEFAULT_MODEL))
    if provider == "ollama":
        return OllamaReviewer(os.environ.get("TRADEGUARD_MODEL", DEFAULT_LOCAL_MODEL))
    if provider and provider != "legacy":
        raise ValueError("Unknown TRADEGUARD_PROVIDER")
    url = os.environ.get("TRADEGUARD_MODEL_URL")
    name = os.environ.get("TRADEGUARD_MODEL")
    if not url or not name:
        return None

    def summarize(facts):
        request = Request(url, data=json.dumps({
            "model": name,
            "messages": [
                {"role": "system", "content": "Summarize these simulated execution regression facts. "
                 "Identify likely causes as hypotheses, cite counts from evidence, and suggest next tests. "
                 "Never approve a release or invent evidence. Keep under 150 words."},
                {"role": "user", "content": json.dumps(facts)},
            ],
        }).encode(), headers={"Content-Type": "application/json"})
        key = os.environ.get("TRADEGUARD_MODEL_KEY")
        if key:
            request.add_header("Authorization", "Bearer " + key)
        with urlopen(request, timeout=15) as response:
            payload = json.loads(response.read(256_000))
        return payload["choices"][0]["message"]["content"]

    return summarize
