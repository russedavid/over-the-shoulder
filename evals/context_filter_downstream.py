"""Replay raw/classified synthetic observations through actual OTSC answer providers."""

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from html import escape
from pathlib import Path

from evals.context_filter import Progress
from evals.context_filter_cases import CASES
from otsc.codex_server import close_servers
from otsc.context import ContextStore
from otsc.planning import CombinedTaskProvider
from otsc.privacy import private_directory, private_write, redact
from otsc.providers import provider_for
from otsc.quick import QuickProvider
from otsc.scheduler import Cancellation
from otsc.settings import Credentials, ModelChoice
from otsc.telemetry import digest

DEFAULT_CASES = ["background_browser", "quoted_conversation", "direct_instruction", "mixed_audio_requirements"]


def snapshot_for(case, removed, cleaned=None):
    context = ContextStore(session_id="filter-downstream-" + case["id"], clock=lambda: 1000.)
    context.set_goal(case["goal"])
    context.observations[0].id = "explicit-task"
    for index, unit in enumerate(case["units"]):
        if unit["id"] in removed:
            continue
        text = cleaned[unit["id"]] if cleaned is not None else unit["text"]
        if not text.strip():
            continue
        screen = case["channel"] == "screen"
        channel = "system" if case["channel"] == "system_audio" else case["channel"]
        item = context.add("screen" if screen else "speech", text, channel,
                           "not_applicable" if screen else "other_people", at=950. + index)
        item.id = f"{case['id']}-{unit['id']}"
    return context.snapshot()


def run_lane(lane, cases, variants, source, output, span_source=None):
    choice = ModelChoice(provider="codex", model="gpt-6-luna" if lane == "quick" else "gpt-6-astra",
                         reasoning="none" if lane == "quick" else "medium", fast_mode=True,
                         send_images=False, max_tokens=10000)
    base = provider_for(choice, Credentials())
    provider = QuickProvider(base) if lane == "quick" else CombinedTaskProvider(base)
    rows = []
    for index, case in enumerate(cases):
        # Alternate order, avoiding systematically placing raw first.
        order = variants[index % len(variants):] + variants[:index % len(variants)]
        for variant in order:
            removed, filtering_seconds, cleaned = [], 0., None
            if variant.endswith("-spans"):
                classified = json.loads((span_source / variant.removesuffix("-spans") / f"{case['id']}.json").read_text())
                if "error" in classified:
                    raise ValueError("Span filter failed; cannot produce downstream arm")
                cleaned, filtering_seconds = classified["cleaned"], classified["seconds"]
            elif variant != "raw":
                classified = json.loads((source / variant / f"0-{case['id']}.json").read_text())
                if "error" in classified:
                    raise ValueError("Classifier failed; cannot produce downstream arm")
                removed, filtering_seconds = classified["removed"], classified["seconds"]
            snapshot = snapshot_for(case, removed, cleaned)
            private_write(output / "inputs" / f"{lane}-{case['id']}-{variant}.json", json.dumps(snapshot.prompt_context(), indent=2))
            progress = Progress()
            row = {"lane": lane, "case_id": case["id"], "variant": variant, "removed": removed,
                   "input_hash": digest(snapshot.prompt_context()), "filter_seconds_previously_measured": filtering_seconds,
                   "choice": choice.model_dump()}
            started = time.monotonic()
            try:
                response = provider.generate(snapshot, lane, Cancellation(), progress)
                row["response"] = response.model_dump()
                row["raw_generation"] = base.last_raw_text
            except Exception as exc:
                row["error"] = redact(str(exc))[:600]
            row["answer_seconds"] = time.monotonic() - started
            row["telemetry"] = progress.events
            row["review_status"] = "needs assistant review; not human calibrated"
            private_write(output / lane / f"{case['id']}-{variant}.json", json.dumps(row, indent=2))
            rows.append(row)
            print(json.dumps({k: row[k] for k in ("lane", "case_id", "variant", "answer_seconds", "error") if k in row}), flush=True)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--span-source", type=Path)
    parser.add_argument("--variants", nargs="+", default=["raw", "jev", "sol-spans"])
    args = parser.parse_args()
    if not args.live or args.output.exists():
        parser.error("Requires --live and a new output directory")
    if any(v.endswith("-spans") for v in args.variants) and args.span_source is None:
        parser.error("Span variants require --span-source")
    private_directory(args.output)
    cases = [c for c in CASES if c["id"] in DEFAULT_CASES]
    private_write(args.output / "runner.py", Path(__file__).read_bytes())
    rows = []
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(run_lane, "quick", cases, args.variants, args.source, args.output, args.span_source),
                     pool.submit(run_lane, "deep", [c for c in cases if c["id"] in {"direct_instruction", "mixed_audio_requirements"}],
                                 [v for v in args.variants if v in {"raw", "sol-spans"}], args.source, args.output, args.span_source)]
            for task in as_completed(tasks):
                rows.extend(task.result())
    finally:
        close_servers()
    private_write(args.output / "results.json", json.dumps(rows, indent=2))
    cards = []
    for row in rows:
        link = f"{row['lane']}/{row['case_id']}-{row['variant']}.json"
        cards.append(f"<details><summary>{escape(row['case_id'])} / {row['lane']} / {row['variant']} — {row['answer_seconds']:.2f}s</summary><pre>{escape(json.dumps(row.get('response', row.get('error')), indent=2))}</pre><a href='{link}'>Raw trace</a></details>")
    private_write(args.output / "index.html", "<!doctype html><meta charset='utf-8'><title>Downstream filter replay</title>"
                  "<style>body{background:#f9f6e8;color:#24241f;font:16px system-ui;margin:40px;max-width:1100px}pre{white-space:pre-wrap}details{margin:20px 0}summary{cursor:pointer}</style>"
                  "<h1>Downstream filter replay</h1><p>Live quick/deep providers; synthetic text; no OCR/ASR or desktop rendering. Filter timings are separately measured, not end-to-end latency. Semantic review remains separate.</p>" + "".join(cards))


if __name__ == "__main__":
    main()
