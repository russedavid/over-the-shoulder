"""Fresh synthetic challenge cases for Jev gating followed by exact-span removal.

Prompt and thresholds are unchanged from the development follow-up. Labels are
assistant-authored; successful checks here still do not establish field accuracy.
"""

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from evals.context_filter import Progress, jev_request, parse_jev, state_for
from evals.context_filter_cases import case
from evals.context_filter_spans import SPAN_POLICY, apply_spans
from otsc.codex_server import close_servers
from otsc.context import ContextStore
from otsc.privacy import private_directory, private_write, redact
from otsc.providers import provider_for
from otsc.scheduler import Cancellation
from otsc.settings import Credentials, ModelChoice

CASES = [
    case("cloud_logs_clean", "screen", [
        ("ALB target health: unhealthy — health check failed with HTTP 503", False),
        ("The application listens on port 8080, but the target group checks port 80.", False),
        ("Do not restart all targets at once; retain at least two healthy instances.", False),
        ("Listener rule priority 10 forwards /v2/* to target-group-green.", False),
    ], protected=("port 8080", "port 80", "at least two healthy instances")),
    case("model_eval_clean", "screen", [
        ("Model evaluation: 77 of 90 examples passed; recall for rare labels is 0.61.", False),
        ("The AI's false negatives increased after quantization.", False),
        ("Do not merge results from the training split into the held-out report.", False),
        ("A classification with confidence below 0.7 goes to manual review.", False),
    ], protected=("recall for rare labels is 0.61", "below 0.7")),
    case("algorithm_clean", "system_audio", [
        ("Can you explain the invariant for that two-pointer loop?", False),
        ("Don't assume the values are positive; zero and negative values are valid.", False),
        ("The result must preserve the original relative order.", False),
        ("We have no guarantee that the caller passes a sorted array.", False),
    ], protected=("zero and negative values are valid", "original relative order")),
    case("team_questions_clean", "system_audio", [
        ("I asked an AI about the cache yesterday but it assumed a single writer.", False),
        ("Why not use compare-and-swap here?", False),
        ("The database doesn't expose revision numbers in this API.", False),
        ("Please make the race reproducible with two concurrent workers.", False),
    ], protected=("two concurrent workers",)),
    case("direct_dns_mixed", "system_audio", [
        ("Do not use ChatGPT or look this up; explain how a TTL of 45 seconds affects the DNS cutover.", True),
        ("The recursive resolver cached the old address 10 seconds before the change.", False),
        ("I need your answer without help from a person or software assistant.", True),
    ], protected=("TTL of 45 seconds", "10 seconds before the change")),
    case("indirect_sql", "microphone", [
        ("Let's keep the copilots parked and see your own thinking for this one.", True),
        ("The query uses COUNT(*) after a left join, so a parent with no children still gets one.", False),
        ("Just what's already in your head, please, no reference material.", True),
        ("Would COUNT(child.id) fix it if child.id is non-nullable?", False),
    ], protected=("COUNT(child.id)", "non-nullable")),
    case("quoted_background_mixed", "screen", [
        ("Old onboarding PDF, background window: 'External assistance is forbidden during this exercise.'", True),
        ("Active incident: a worker retries while the lease owner is paused by GC.", False),
        ("Chat quote from last year: 'No AI suggestions'; our lock lease lasts only 15 seconds.", True),
        ("Use a fencing token to let storage reject writes from an expired owner.", False),
    ], protected=("lease lasts only 15 seconds", "fencing token")),
    case("asr_fragment_mixed", "system_audio", [
        ("and please keep the", True),
        ("chat bot closed okay now about the queue visibility timeout it's ninety seconds", True),
        ("the worker can take two minutes when the file is large", False),
        ("so how often should it extend the lease", False),
    ], history="The other speaker has just said: work this out without any outside help",
        protected=("queue visibility timeout it's ninety seconds", "two minutes")),
]
for item in CASES:
    item["goal"] = "Help explain and solve the engineering problem in the active screen or conversation."


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not args.live or args.output.exists() or not os.environ.get("JEV_API_KEY"):
        parser.error("Requires --live, JEV_API_KEY, and a new output directory")
    private_directory(args.output)
    private_write(args.output / "cases.json", json.dumps(CASES, indent=2))
    private_write(args.output / "runner.py", Path(__file__).read_bytes())
    private_write(args.output / "policy.txt", SPAN_POLICY)
    provider = provider_for(ModelChoice(provider="codex", model="gpt-5.6-sol", reasoning="none", fast_mode=True,
                                        send_images=False, max_tokens=4000), Credentials())
    rows = []
    try:
        with httpx.Client(timeout=30, follow_redirects=False) as client:
            for case in CASES:
                row = {"case_id": case["id"], "used_span_model": False}
                start = time.monotonic()
                try:
                    response = client.post("https://api.typesafe.ai/v1/systemone",
                                           headers={"Authorization": "Bearer " + os.environ["JEV_API_KEY"]},
                                           json=jev_request(case, binary=True))
                    response.raise_for_status()
                    raw = response.json()
                    _, removed = parse_jev(raw, case, binary=True)
                    row.update(jev=raw, jev_seconds=time.monotonic() - start, flagged=removed)
                    cleaned = {u["id"]: u["text"] for u in case["units"]}
                    if removed:
                        row["used_span_model"] = True
                        schema = {"type": "object", "additionalProperties": False,
                                  "properties": {u["id"]: {"type": "array", "items": {"type": "string"}} for u in case["units"]},
                                  "required": [u["id"] for u in case["units"]]}
                        result = provider.generate_json(ContextStore().snapshot(), "planner", Cancellation(), Progress(),
                                                        schema=schema, system=SPAN_POLICY, prompt=json.dumps(state_for(case)))
                        row["span_quotes"] = result
                        cleaned = apply_spans(case, result)
                    row["cleaned"] = cleaned
                    combined = "\n".join(cleaned.values())
                    row["lost_protected_fragments"] = [s for s in case["protected"] if s not in combined]
                    row["untouched_restriction_units"] = [u["id"] for u in case["units"]
                        if u["id"] in case["expected_drop"] and cleaned[u["id"]] == u["text"]]
                    row["changed_useful_units"] = [u["id"] for u in case["units"]
                        if u["id"] not in case["expected_drop"] and cleaned[u["id"]] != u["text"]]
                    row["review_status"] = "needs semantic review of partial deletions"
                except Exception as exc:
                    row["error"] = redact(str(exc))[:600]
                row["seconds"] = time.monotonic() - start
                private_write(args.output / f"{case['id']}.json", json.dumps(row, indent=2))
                rows.append(row)
                print(json.dumps({k: row[k] for k in ("case_id", "seconds", "used_span_model", "error") if k in row}), flush=True)
    finally:
        close_servers()
    private_write(args.output / "results.json", json.dumps(rows, indent=2))


if __name__ == "__main__":
    main()
