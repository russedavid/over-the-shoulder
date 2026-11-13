"""Paired timing of screening alone and the joint screening and routing request."""

import json
import math
import random
import threading
import time
from collections import Counter, defaultdict
from statistics import median

import httpx

from evals.answer_gate import ROUTING_QUESTIONS, evaluate, file_hash, read_rows, write_json
from otsc.answer_routing import ROUTING_KEYS
from otsc.privacy import private_directory
from otsc.settings import CAPTURE_FILTER_CREDENTIAL, Credentials


def paired_timing(directory, per_channel):
    manifest = json.loads((directory / "manifest.json").read_text())
    if file_hash(directory / "inputs.jsonl") != manifest["inputs_sha256"]:
        raise ValueError("The frozen replay inputs changed.")
    key = Credentials().get(CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY")
    if not key:
        raise ValueError("Jev credential unavailable")
    groups = defaultdict(list)
    for item in read_rows(directory / "inputs.jsonl"):
        if not item["id"].startswith("control-"):
            groups[item["channel"]].append(item)
    rng = random.Random(9063)
    schedule = []
    for channel in sorted(groups):
        selected = rng.sample(groups[channel], min(len(groups[channel]), per_channel))
        schedule.extend(
            (item, ("screening", "joint") if i % 2 == 0 else ("joint", "screening")) for i, item in enumerate(selected)
        )
    rng.shuffle(schedule)
    spool = private_directory(directory / f"timing-pairs-{per_channel}")
    records = []
    stop = threading.Event()
    with httpx.Client(timeout=20, follow_redirects=False) as client:
        for item, order in schedule:
            path = spool / (item["id"] + ".json")
            if path.exists():
                rec = json.loads(path.read_text())
                if rec["corpus"] != manifest["inputs_sha256"] or rec["order"] != list(order):
                    raise ValueError("Existing timing pair belongs to a different run.")
            else:
                rec = {
                    "id": item["id"],
                    "corpus": manifest["inputs_sha256"],
                    "order": order,
                    "channel": item["channel"],
                }
                for arm in order:
                    results = []
                    start = time.monotonic()
                    for batch in item["batches"]:
                        request = batch
                        if arm == "screening":
                            request = {
                                "state": {k: v for k, v in batch["state"].items() if k != "answer_routing"},
                                "questions": {
                                    k: v
                                    for k, v in batch["questions"].items()
                                    if k not in ROUTING_QUESTIONS and k not in ROUTING_KEYS
                                },
                            }
                        results.append(evaluate(client, key, manifest["model"], request, stop))
                    rec[arm] = {"seconds": time.monotonic() - start, "batches": results}
                write_json(path, rec)
            records.append(rec)
    clean = [
        r
        for r in records
        if all(
            "error" not in b and len(b["attempts"]) == 1 for arm in ("joint", "screening") for b in r[arm]["batches"]
        )
    ]

    def distribution(values):
        v = sorted(values)
        return (
            {
                "n": len(v),
                "median_seconds": round(median(v), 4),
                "p95_seconds": round(v[math.ceil(0.95 * len(v)) - 1], 4),
            }
            if v
            else {"n": 0}
        )

    sample = {item["id"]: item for item, _ in schedule}
    flags = Counter()
    changed_captures = []
    for record in clean:
        changed = False
        for batch, base, joint in zip(
            sample[record["id"]]["batches"], record["screening"]["batches"], record["joint"]["batches"], strict=True
        ):
            before, after = set(base["screen_flags"]), set(joint["screen_flags"])
            flags.update(
                {
                    "units": len(batch["state"]["units"]),
                    "screening_only_flags": len(before),
                    "joint_flags": len(after),
                    "flag_removed": len(before - after),
                    "flag_added": len(after - before),
                }
            )
            changed |= before != after
        if changed:
            changed_captures.append(record["id"])
    result = {
        "per_channel": per_channel,
        "total_pairs": len(records),
        "single_attempt_successful_pairs": len(clean),
        "paired_screening_decisions": {**flags, "captures_with_changed_flags": changed_captures},
        "screening": distribution(r["screening"]["seconds"] for r in clean),
        "joint": distribution(r["joint"]["seconds"] for r in clean),
        "within_pair_delta": distribution(r["joint"]["seconds"] - r["screening"]["seconds"] for r in clean),
        "method": "Deterministic channel-stratified sample. Each pair uses the same admitted capture and model. "
        "Order counterbalanced within channel; serial requests on one connection. The joint arm adds "
        "the routing questions and their supporting context. This measures gate HTTP latency, not live pane rendering.",
        "resolved_models": sorted(
            {b["resolved_model"] for r in clean for arm in ("screening", "joint") for b in r[arm]["batches"]}
        ),
        "usage": {
            arm: {
                field: sum(b.get("usage", {}).get(field, 0) for r in records for b in r[arm]["batches"])
                for field in ("input_tokens", "output_tokens")
            }
            for arm in ("screening", "joint")
        },
    }
    write_json(directory / "timing.json", result)
    print(json.dumps(result, indent=2))
