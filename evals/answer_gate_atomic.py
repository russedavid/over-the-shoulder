"""Run the atomic gate on an existing frozen answer-gate replay. JSON and console output only."""

import argparse
import ast
import hashlib
import json
from pathlib import Path

from evals.answer_gate import file_hash, read_rows, run, write_json, write_rows
from otsc import answer_routing
from otsc.answer_routing import HIGH, LOW, QUESTIONS, atomic_packet, decisions
from otsc.privacy import private_directory
from otsc.telemetry import digest


def prepare(source, directory):
    original = json.loads((source / "manifest.json").read_text())
    rule_path = Path(answer_routing.__file__)
    semantic_hash = hashlib.sha256(ast.dump(ast.parse(rule_path.read_text())).encode()).hexdigest()
    if file_hash(source / "inputs.jsonl") != original["inputs_sha256"]:
        raise ValueError("Source replay inputs changed.")
    if directory.exists():
        meta = json.loads((directory / "manifest.json").read_text())
        if (
            meta["source_inputs"] != file_hash(source / "inputs.jsonl")
            or meta["rule_semantic_hash"] != semantic_hash
            or meta["dispatches_sha256"] != file_hash(source / "dispatches.jsonl")
        ):
            raise ValueError("Use a new run directory for changed inputs or routing rules.")
        return
    inputs = read_rows(source / "inputs.jsonl")
    for item in inputs:
        converted = [atomic_packet(b) for b in item["batches"]]
        item["batches"] = [p for p, _ in converted]
        item["routing_evidence"] = [e for _, e in converted]
    private_directory(directory)
    write_rows(directory / "inputs.jsonl", inputs)
    write_json(
        directory / "manifest.json",
        {
            "model": original["model"],
            "thresholds": [LOW, HIGH],
            "question_hash": digest(QUESTIONS),
            "rule_hash": file_hash(rule_path),
            "rule_semantic_hash": semantic_hash,
            "source": str(source.resolve()),
            "source_inputs": file_hash(source / "inputs.jsonl"),
            "dispatches_sha256": file_hash(source / "dispatches.jsonl"),
            "inputs_sha256": file_hash(directory / "inputs.jsonl"),
        },
    )


def score(source, directory):
    items = read_rows(directory / "inputs.jsonl")
    predictions = {}
    for item in items:
        f = directory / "predictions" / (item["id"] + ".json")
        batches = json.loads(f.read_text())["batches"] if f.exists() else []
        if len(batches) != len(item["routing_evidence"]):
            predictions[item["id"]] = {"say": "forward", "work": "forward", "unavailable": True}
            continue
        routed = [decisions(b.get("facts", {}), e) for b, e in zip(batches, item["routing_evidence"], strict=True)]
        predictions[item["id"]] = {
            lane: "forward" if any(r[lane] == "forward" for r in routed) else "skip" for lane in ("say", "work")
        }
        predictions[item["id"]]["unavailable"] = any("error" in b for b in batches)
    rows = []
    for r in read_rows(source / "dispatches.jsonl"):
        ids = r["capture_ids"]
        lane = r["lane"]
        unavailable = any(i not in predictions or predictions[i]["unavailable"] for i in ids)
        forward = bool(r.get("guard") or unavailable or not ids or any(predictions[i][lane] == "forward" for i in ids))
        rows.append({**r, "decision": "forward" if forward else "skip", "unavailable": unavailable})
    write_rows(directory / "scored-calls.jsonl", rows)
    controls = json.loads((source / "controls.json").read_text())
    write_json(
        directory / "controls.json",
        [{"id": c["id"], "expected": c["expected"], "result": predictions[c["id"]]} for c in controls],
    )
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--workers", type=int, choices=range(1, 17), default=2)
    args = parser.parse_args()
    prepare(args.source, args.output)
    if args.live:
        run(args.output, args.workers, True)
    rows = score(args.source, args.output)
    for lane in ("say", "work"):
        eligible = [r for r in rows if r["lane"] == lane and not r.get("guard")]
        print(
            lane,
            len(eligible),
            "skipped",
            sum(r["decision"] == "skip" for r in eligible),
            "unavailable",
            sum(r["unavailable"] for r in eligible),
            flush=True,
        )


if __name__ == "__main__":
    main()
