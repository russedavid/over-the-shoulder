"""Compare current request construction with a recorded benchmark; no inference."""

import argparse
import json
from pathlib import Path
from unittest.mock import patch

from otsc.context import Snapshot
from otsc.context_builder import context_request
from otsc.models import Observation
from otsc.parallel_reasoning import category_provider
from otsc.scheduler import Cancellation
from otsc.settings import load_settings
from otsc.task_setup import TaskSetup
from otsc.telemetry import digest


class Captured(BaseException):
    def __init__(self, request):
        self.request = request


class RequestCapture:
    def __init__(self, choice):
        self.choice = choice

    def generate_json(self, snapshot, lane, token, progress, **request):
        raise Captured({**request, "snapshot": snapshot.prompt_context(), "model": self.choice.model_dump(mode="json")})


def saved_snapshot(record):
    data = record["snapshot"]
    try:
        prompt = json.loads(record["prompt"])
    except ValueError:
        prompt = {}
    rows = []
    for original in data["observations"]:
        row = dict(original)
        if row.get("reading"):
            row["reading"] = {"visible_text": row["text"], **row["reading"]}
        rows.append(Observation.model_validate(row))
    recent = data["recent_window"]
    return Snapshot(session_id="0" * 32, revision=data["context_revision"], goal=data["goal"],
                    observations=tuple(rows), workspace=data["observed_workspace"], repo_root="",
                    previous_task=data["previous_task"], previous_summary=data["previous_summary"],
                    previous_artifacts=json.dumps(data["previous_artifacts"]), previous_answer=json.dumps(data["previous_answer"]),
                    task_plan=json.dumps(data["task_plan"]), context_items=json.dumps(data["accumulated_context"]),
                    verified_files=json.dumps(prompt.get("context", {}).get("verified_local_files", {})),
                    previous_quick_answer=json.dumps(prompt.get("previous_quick_reply", {})),
                    open_questions=tuple(data["unresolved_questions"]), constraints=tuple(data["user_constraints"]),
                    decisions=tuple(data["user_decisions"]), restored=data["restored_history_requires_fresh_evidence"],
                    inspection_results=json.dumps(data["inspection_results"]), task_revision=1,
                    evidence_revision=data["evidence_revision"], memory_revision=data["memory_revision"],
                    context_updated_through=data["context_updated_through_evidence_revision"], as_of=recent["end"],
                    recent_observation_ids=tuple(recent["observation_ids"]),
                    omitted_observation_ids=tuple(recent["omitted_ids_due_to_size_limit"]),
                    automatic_refresh=data["refresh_request"] == "automatic")


def compile_request(record, setup, defaults):
    settings = setup.apply(defaults)
    snapshot = saved_snapshot(record)
    if snapshot.goal != setup.goal.strip():
        raise ValueError("Recorded request uses a different task context")
    with patch("otsc.providers.provider_for", side_effect=lambda choice, credentials, **kwargs: RequestCapture(choice)):
        provider = category_provider(settings, None, record["lane"],
                                     fast_model=setup.fast_model.model_dump() if setup.fast_model else None)
    if hasattr(provider, "providers"):
        matching = [p for p in provider.providers.values() if p.choice.model_dump(mode="json") == record["model"]]
        if len(matching) != 1:
            raise ValueError("Recorded model does not match exactly one configured request branch")
        provider = matching[0]
    try:
        if record["lane"] == "context_builder":
            provider.generate_json(snapshot, "context_builder", Cancellation(), lambda text: None, **context_request(snapshot))
        else:
            provider.generate(snapshot, record["lane"], Cancellation(), lambda text: None)
    except Captured as captured:
        return captured.request
    raise ValueError("The current worker did not construct a request")


def verify_run(directory, setup, defaults):
    root = Path(directory)
    results = []
    for path in sorted((root / "calls").glob("*.json")):
        recorded = json.loads(path.read_text())
        row = {"call": path.name, "lane": recorded["lane"]}
        try:
            current = compile_request(recorded, setup, defaults)
            row["differences"] = [key for key in ("system", "schema", "prompt", "snapshot", "model")
                                  if current[key] != recorded[key]]
            row["hashes"] = {key: digest(current[key]) for key in ("system", "schema", "prompt", "snapshot", "model")}
        except (ValueError, TypeError, KeyError) as error:
            row["differences"], row["error"] = ["request construction"], str(error)
        results.append(row)
    if not results:
        raise ValueError("No recorded calls found")
    return {"run": str(root.resolve()), "setup_id": setup.id, "calls": len(results),
            "matching": sum(not row["differences"] for row in results), "results": results,
            "inference_calls": 0,
            "scope": "Current workers compile the original saved snapshots; system text, schema, prompt, snapshot and model settings are compared exactly. Saved responses are not supplied to request construction. Provider cache state and output determinism are outside this check."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run")
    parser.add_argument("--setup", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    setup = TaskSetup.model_validate_json(Path(args.setup).read_text())
    result = verify_run(args.run, setup, load_settings())
    Path(args.output).write_text(json.dumps(result, indent=2))
    print(json.dumps({k: result[k] for k in ("calls", "matching", "inference_calls")}))
    raise SystemExit(0 if result["calls"] == result["matching"] else 1)


if __name__ == "__main__":
    main()
