"""Explicit live OpenAI smoke test (two billable calls; no market data sent)."""
import json
import os

from analysis_report import configured_model
from releases import evaluate


def main():
    if os.environ.get("TRADEGUARD_PROVIDER", "").lower() != "openai" or not os.environ.get("OPENAI_API_KEY"):
        raise SystemExit("Set TRADEGUARD_PROVIDER=openai and OPENAI_API_KEY locally first.")
    model = configured_model()
    success = True
    for candidate in ("clean", "duplicate-fill"):
        report, notes = evaluate(candidate, 10, 42, model)
        validated = "structured_analysis" in notes
        success &= validated
        print(json.dumps({"candidate": candidate, "decision": report["decision"],
                          "validated_ai": validated, "model": notes.get("model_metadata"),
                          "analysis": notes.get("structured_analysis"),
                          "error": notes.get("model_error")}, indent=2))
    if not success:
        raise SystemExit("Live provider check failed; deterministic gates remain intact.")


if __name__ == "__main__":
    main()
