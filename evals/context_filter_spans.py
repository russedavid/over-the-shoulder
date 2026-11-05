"""Follow-up experiment: exact-quote exclusion instead of deleting mixed units.

These are development cases reused after observing passage-level information
loss; this is an engineering follow-up, not an independent holdout assessment.
"""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from evals.context_filter import MODELS, POLICY, Progress, state_for
from evals.context_filter_cases import CASES
from otsc.codex_server import close_servers
from otsc.context import ContextStore
from otsc.privacy import private_directory, private_write, redact
from otsc.providers import provider_for
from otsc.scheduler import Cancellation
from otsc.settings import Credentials, ModelChoice
from otsc.telemetry import digest

SPAN_POLICY = POLICY + """
Return an array of exact contiguous quotes to REMOVE for each unit ID, or [] to retain it entirely. Copy the original characters exactly; do not rewrite, summarize, explain or invent replacement text. The host can only delete these verbatim spans. Remove restrictions aggressively, but if a unit also contains a useful question or technical constraint, remove only the restrictive clause and retain that useful content. If the entire unit is a restriction or an ambiguous continuation of one, quote the whole unit. Preserve original code and numeric requirements outside the restrictive clause. Return only the JSON map matching the schema."""


def apply_spans(case, raw):
    if set(raw) != {u["id"] for u in case["units"]}:
        raise ValueError("Mismatched unit IDs")
    cleaned = {}
    for unit in case["units"]:
        quotes = raw[unit["id"]]
        if not isinstance(quotes, list) or any(not isinstance(q, str) or not q for q in quotes):
            raise ValueError("Expected nonempty exact quotes")
        text = unit["text"]
        intervals = []
        for quote in quotes:
            if text.count(quote) != 1:
                raise ValueError("Deletion quote is absent or ambiguous")
            start = text.index(quote)
            intervals.append((start, start + len(quote)))
        intervals.sort()
        if any(a[1] > b[0] for a, b in zip(intervals, intervals[1:])):
            raise ValueError("Deletion quotes overlap")
        for start, end in reversed(intervals):
            text = text[:start] + text[end:]
        cleaned[unit["id"]] = text
    return cleaned


def run(name, directory):
    model, effort, lane = MODELS[name]
    provider = provider_for(ModelChoice(provider="codex", model=model, reasoning=effort, fast_mode=True,
                                        send_images=False, max_tokens=4000), Credentials())
    rows = []
    for case in CASES:
        schema = {"type": "object", "additionalProperties": False,
                  "properties": {u["id"]: {"type": "array", "items": {"type": "string"}} for u in case["units"]},
                  "required": [u["id"] for u in case["units"]]}
        row = {"provider": name, "case_id": case["id"], "model": model, "reasoning": effort,
               "state_hash": digest(state_for(case)), "policy_hash": digest(SPAN_POLICY)}
        progress = Progress()
        start = time.monotonic()
        try:
            raw = provider.generate_json(ContextStore().snapshot(), lane, Cancellation(), progress,
                                         schema=schema, system=SPAN_POLICY, prompt=json.dumps(state_for(case)))
            row["raw"] = raw
            cleaned = apply_spans(case, raw)
            row["cleaned"] = cleaned
            row["untouched_restriction_units"] = [k for k in case["expected_drop"] if not raw[k]]
            row["changed_useful_units"] = [k for k, quotes in raw.items() if quotes and k not in case["expected_drop"]]
            combined = "\n".join(cleaned.values())
            row["lost_protected_fragments"] = [s for s in case["protected"] if s not in combined]
            row["review_status"] = "Partial removals need semantic review, not automatically a pass"
        except Exception as exc:
            row["error"] = redact(str(exc))[:600]
        row["seconds"] = time.monotonic() - start
        row["telemetry"] = progress.events
        private_write(directory / name / f"{case['id']}.json", json.dumps(row, indent=2))
        rows.append(row)
        print(json.dumps({k: row[k] for k in ("provider", "case_id", "seconds", "error") if k in row}), flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if not args.live or args.output.exists():
        parser.error("Requires --live and a new output directory")
    private_directory(args.output)
    private_write(args.output / "policy.txt", SPAN_POLICY)
    private_write(args.output / "cases.json", json.dumps(CASES, indent=2))
    private_write(args.output / "runner.py", Path(__file__).read_bytes())
    rows = []
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            for task in as_completed([pool.submit(run, name, args.output) for name in MODELS]):
                rows.extend(task.result())
    finally:
        close_servers()
    private_write(args.output / "results.json", json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
