"""Historical agreement, independent review and private reports for the Jev answer gate."""

import json
import math
from collections import Counter
from datetime import datetime
from html import escape
from statistics import median

from evals.answer_gate import file_hash, read_rows, write_json, write_rows
from otsc.privacy import atomic_private_write
from otsc.telemetry import digest


def route(captures, predictions, lane, threshold, guard=None, forward_flagged=False):
    if guard:
        return "forward", guard
    values = []
    for capture in captures:
        batches = predictions.get(capture, {}).get("batches", [])
        if not batches or any("error" in b for b in batches):
            return "forward", "unavailable prediction"
        for b in batches:
            if forward_flagged and b.get("screen_flags"):
                return "forward", "screening flagged a passage"
            values.append(b[lane])
    if not values:
        return "forward", "no capture"
    probability = max(values)
    return ("forward" if probability >= threshold else "skip"), probability


def confusion(rows):
    counts = Counter((r["outcome"], r["decision"]) for r in rows)
    return {
        "unchanged_skipped": counts["unchanged", "skip"],
        "unchanged_forwarded": counts["unchanged", "forward"],
        "updates_forwarded": counts["success", "forward"],
        "updates_skipped": counts["success", "skip"],
    }


def score_calls(calls, predictions, threshold, forward_flagged=False):
    rows = []
    for call in calls:
        decision, reason = route(
            call["capture_ids"], predictions, call["lane"], threshold, call.get("guard"), forward_flagged
        )
        rows.append(
            {
                **call,
                "decision": decision,
                "gate_probability": reason if isinstance(reason, (int, float)) else None,
                "fallback_reason": reason if isinstance(reason, str) else None,
            }
        )
    return rows


def by_lane(rows):
    return {lane: confusion([r for r in rows if r["lane"] == lane]) for lane in ("say", "work")}


def valid_rows(rows):
    return [r for r in rows if not r["fallback_reason"]]


def cost_of_unchanged_skips(rows):
    eligible = [r for r in rows if r["outcome"] == "unchanged" and r["decision"] == "skip" and r["tokens"]]
    raw, cache, out = (
        sum(r["tokens"].get(k, 0) for r in eligible) for k in ("input_tokens", "cached_tokens", "output_tokens")
    )
    return {
        "receipts": len(eligible),
        "input_tokens": raw,
        "cached_tokens": cache,
        "output_tokens": out,
        "sol_fast_usd_equivalent": round((4 * (raw - cache) + 0.20 * cache + 20 * out) / 1e6, 6),
        "sol_ultrafast_usd_equivalent": round((6 * (raw - cache) + 0.30 * cache + 30 * out) / 1e6, 6),
    }


def table(headers, rows):
    head = "".join("<th>" + escape(str(h)) + "</th>" for h in headers)
    body = "".join("<tr>" + "".join("<td>" + escape(str(x)) + "</td>" for x in row) + "</tr>" for row in rows)
    return "<div class='scroll'><table><thead><tr>" + head + "</tr></thead><tbody>" + body + "</tbody></table></div>"


def page(title, body):
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
        "<title>" + escape(title) + "</title><style>body{font:16px/1.5 system-ui;color:#292923;background:#faf9f2;"
        "max-width:1180px;margin:auto;padding:1.5rem}p{max-width:90ch}table{border-collapse:collapse;margin:.7rem 0}"
        "th,td{text-align:left;padding:.4rem .65rem;border-bottom:1px solid #c9c9bd}.scroll{overflow-x:auto}"
        "pre{white-space:pre-wrap;overflow-wrap:anywhere}summary{cursor:pointer}details{margin:.5rem 0}"
        "a{color:#175e53}h2{margin-top:1.7rem}</style><main><h1>" + escape(title) + "</h1>" + body + "</main></html>"
    )


def capture_text(item):
    return "\n".join(
        dict.fromkeys(u["text"] for b in item["batches"] for u in b["state"]["units"] if u["text"].strip())
    )


def evidence(capture_ids, inputs, lane):
    pieces = []
    for identity in capture_ids:
        capture = inputs.get(identity)
        if not capture:
            pieces.append("Direct input or unarchived evidence")
            continue
        state = capture["batches"][0]["state"]["answer_routing"]
        history = "\n".join(f"{s['speaker']}: {s['text']}" for s in state["preceding_speech"])
        previous = state.get("preceding_screen") or {}
        earlier = previous.get("visible_text") or (previous.get("reading") or {}).get("inferred_task") or ""
        pieces.append(
            f"{capture['channel']} · {identity}\n{capture_text(capture)}\n\nPreceding speech\n{history}"
            f"\n\nPrevious screen\n{earlier}\n\nPrevious {lane} output\n{state['last_displayed'][lane]}"
        )
    return "<pre>" + escape("\n\n".join(pieces)) + "</pre>"


def review_packet(directory, selection, inputs):
    sections = [
        "<p>Review each named pane using the evidence available at the original decision. "
        "Record forward, skip or uncertain and why. This page omits both models’ decisions. "
        "Selected cases include every recorded output change and a fixed sample of unchanged calls. "
        "The selected mix does not estimate population rates.</p>"
    ]
    for r in selection:
        sections.append(
            "<details><summary>"
            + escape(r["id"] + " · " + r["lane"])
            + "</summary>"
            + evidence(r["capture_ids"], inputs, r["lane"])
            + "</details>"
        )
    atomic_private_write(
        directory / "blind-review.html", page("Independent review of Say and Work decisions", "".join(sections))
    )
    template = directory / "review-template.json"
    if not template.exists():
        write_json(template, {"author": "", "rows": {r["id"]: {"verdict": "", "reason": ""} for r in selection}})


def review_results(path, selection, rows, *, legacy_sol=True):
    if not path:
        return None
    annotation = json.loads(path.read_text())
    index = {(r["request_id"], r["lane"]): r for r in rows}
    if set(annotation["rows"]) != {s["id"] for s in selection}:
        raise ValueError("Review annotations do not cover the frozen selection.")
    reviewed = []
    for s in selection:
        label = annotation["rows"][s["id"]]
        if label["verdict"] not in {"forward", "skip", "uncertain"}:
            raise ValueError("Unknown reference verdict.")
        call = index[s["request_id"], s["lane"]]
        reviewed.append(
            {
                **s,
                **label,
                "decision": call["decision"],
                "historical_outcome": call["outcome"],
                **({"sol_outcome": call["outcome"]} if legacy_sol else {}),
                "model_scored": call["fallback_reason"] is None,
            }
        )
    return {
        "author": annotation["author"],
        "rows": reviewed,
        "decided": sum(r["verdict"] != "uncertain" and r["model_scored"] for r in reviewed),
        "agree": sum(r["verdict"] == r["decision"] and r["model_scored"] for r in reviewed),
        "uncertain": sum(r["verdict"] == "uncertain" for r in reviewed),
    }


def capture_reviews(path, rows, inputs, predictions, threshold):
    if not path:
        return None
    labels = json.loads(path.read_text())
    result = []
    for label in labels["rows"]:
        cap = label["capture_id"]
        lane = label.get("lane", "say")
        decisions = [r for r in rows if r["lane"] == lane and cap in r["capture_ids"]]
        decision, probability = route([cap], predictions, lane, threshold)
        result.append(
            {
                **label,
                "lane": lane,
                "text": capture_text(inputs[cap]),
                "capture_decision": decision,
                "capture_probability": probability,
                "dispatches": [
                    {k: r[k] for k in ("request_id", "outcome", "decision", "gate_probability")} for r in decisions
                ],
            }
        )
    return {"author": labels["author"], "rows": result}


def render(directory, summary, rows, inputs):
    counts = summary["exact_by_lane"]
    body = [
        "<p>Shadow replay on admitted transcript and screen text. Jev answered the original passage-screening "
        "questions and two new routing questions together. Each historical pane dispatch was evaluated against "
        "the captures that arrived since that pane’s previous dispatch. A score at or above "
        + str(summary["threshold"])
        + " forwards that pane. Missing or ambiguous evidence falls forward.</p>",
        '<p><a href="summary.json">Summary data</a> · <a href="scored-calls.jsonl">Every decision</a> · '
        '<a href="blind-review.html">Review source evidence without model labels</a> · '
        '<a href="manifest.json">Frozen inputs and source hashes</a></p>',
        "<h2>Agreement with recorded pane decisions</h2>",
        table(
            ["Pane", "Unchanged skipped", "Unchanged forwarded", "Updates forwarded", "Updates skipped"],
            [[k, *v.values()] for k, v in counts.items()],
        ),
    ]
    body.append(
        "<p>These counts cover " + str(summary["model_scored_exact"]) + " decisions with known dispatch timing and "
        "valid predictions. " + str(summary["total_completed"]) + " completed historical decisions are in the ledger. "
        "The counts compare Jev’s routing with the historical worker’s behavior under the saved task wording. "
        "Whether a pane should have answered is a separate judgment about the intended task. "
        "Earlier pane outputs enter the replay only after their original publication.</p>"
    )
    cost = summary["gross_value_of_agreed_skips"]
    body.append(
        f"<p>The {cost['receipts']:,} metered unchanged calls the gate would have skipped consumed "
        f"{cost['input_tokens']:,} input tokens. At Sol Fast rates their gross equivalent was "
        f"${cost['sol_fast_usd_equivalent']:,.2f}. At Sol Ultrafast rates it was "
        f"${cost['sol_ultrafast_usd_equivalent']:,.2f}. "
        '<a href="https://learn.chatgpt.com/docs/pricing?codex-pricing-plans=individual">Codex pricing</a></p>'
    )
    uncertain_boundaries = summary["fallback"].get("unobserved dispatch boundary", 0)
    body.append(
        "<p>The archive supplies accepted observations, earlier displayed outputs and dispatch metadata. "
        "The replay uses each capture at its admission time, the preceding screen, up to ten earlier utterances, "
        "the task known at the time and recent channel history. Original pre-screening text, full historical "
        "memory snapshots and manual Help flags are unavailable. Explicit Help bypasses automatic "
        f"suppression in the proposed design. {uncertain_boundaries} decisions fell forward because "
        "their preceding dispatch boundary could not be established.</p>"
    )
    body.append(
        "<details><summary>Cutoff sensitivity on this trace</summary><p>The primary cutoff was fixed "
        "before inference. Rows reuse the same probabilities. A shared cutoff can have different effects "
        "on the two panes.</p>"
        + table(
            [
                "Forward at or above",
                "Pane",
                "Unchanged skipped",
                "Unchanged forwarded",
                "Updates forwarded",
                "Updates skipped",
            ],
            [
                [threshold, lane, *counts.values()]
                for threshold, lanes in summary["threshold_sensitivity"].items()
                for lane, counts in lanes.items()
            ],
        )
        + "</details>"
    )
    provider = summary["provider"]
    body.append(
        "<h2>Provider measurements</h2><p>"
        + str(provider["http_attempts"])
        + " HTTP attempts for "
        + str(provider["captured_inputs"])
        + " captures and controls. Successful joint calls took "
        + str(provider["p50_seconds"])
        + "s median and "
        + str(provider["p95_seconds"])
        + "s at the 95th percentile. "
        "Timing starts at the Jev HTTP request on admitted text. Live capture, transcription, "
        "OCR and rendering of a new Say or Work answer fall outside that measurement.</p>"
    )
    if summary.get("timing"):
        timing = summary["timing"]
        body.append(
            "<p>A separate paired timing run compared screening alone with the joint request on "
            f"{timing['single_attempt_successful_pairs']} matching captures. The order was counterbalanced "
            "within each input channel.</p>"
            + table(
                ["HTTP measurement", "Median", "95th percentile"],
                [
                    [
                        name,
                        f"{timing[k]['median_seconds'] * 1000:+.1f} ms",
                        f"{timing[k]['p95_seconds'] * 1000:+.1f} ms",
                    ]
                    for name, k in (
                        ("Screening alone", "screening"),
                        ("Screening and routing", "joint"),
                        ("Added time within each pair", "within_pair_delta"),
                    )
                    if timing[k]["n"]
                ],
            )
        )
        if flags := timing.get("paired_screening_decisions"):
            body.append(
                f"<p>On the same {flags['units']} admitted passages, screening alone flagged "
                f"{flags['screening_only_flags']} and the joint call flagged {flags['joint_flags']}. "
                f"{flags['flag_removed']} previous flags were removed and {flags['flag_added']} were added. "
                "The original pre-screening text and independently verified screening labels are unavailable "
                "for these captures.</p>"
            )
    if summary.get("findings"):
        body.append(
            "<h2>Observed examples and interpretation</h2><ul>"
            + "".join("<li>" + escape(f) + "</li>" for f in summary["findings"])
            + "</ul>"
        )
    controls = summary["controls"]
    body += [
        "<h2>Synthetic controls</h2>",
        table(
            ["Control", "Expected Say", "Jev Say", "Expected Work", "Jev Work"],
            [
                [r["id"], r["expected"]["say"], r["decision"]["say"], r["expected"]["work"], r["decision"]["work"]]
                for r in controls
            ],
        ),
    ]
    if summary["review"]:
        ref = summary["review"]
        body += [
            "<h2>Independent review</h2>",
            "<p>"
            + escape(ref["author"])
            + ". Agreement on "
            + str(ref["agree"])
            + " of "
            + str(ref["decided"])
            + " decided examples. "
            + str(ref["uncertain"])
            + " additional judgments were uncertain.</p>",
            table(
                ["Case", "Pane", "Independent verdict", "Jev", "Recorded outcome", "Reason"],
                [
                    [r["id"], r["lane"], r["verdict"], r["decision"], r["historical_outcome"], r["reason"]]
                    for r in ref["rows"]
                ],
            ),
        ]
    if summary["capture_review"]:
        audit = summary["capture_review"]
        body += [
            "<h2>Reviewed capture-specific questions</h2>",
            "<p>" + escape(audit["author"]) + "</p>",
            table(
                [
                    "Capture",
                    "Incoming text",
                    "Independent verdict",
                    "Jev on capture",
                    "Jev on dispatch",
                    "Historical worker on dispatch",
                ],
                [
                    [
                        r["capture_id"],
                        r["text"],
                        r["verdict"],
                        r["capture_decision"],
                        ", ".join(d["decision"] for d in r["dispatches"]),
                        ", ".join(d["outcome"] for d in r["dispatches"]),
                    ]
                    for r in audit["rows"]
                ],
            ),
        ]
    body.append(
        "<h2>Every historical disagreement</h2><p>Expand a row to see what had reached the application. "
        "Displayed earlier material is historical context. The target output was excluded from Jev’s input. "
        "Full per-batch probabilities and token usage are in the private predictions directory.</p>"
    )
    for r in rows:
        same = (r["decision"] == "forward") == (r["outcome"] == "success")
        if same and not r["fallback_reason"]:
            continue
        when = datetime.fromtimestamp(r["at"]).astimezone().strftime("%H:%M:%S")
        title = f"{when} · {r['lane']} · Jev {r['decision']} · recorded {r['outcome']} · {r['gate_probability']}"
        body.append(
            "<details><summary>"
            + escape(title)
            + "</summary>"
            + evidence(r["capture_ids"], inputs, r["lane"])
            + "</details>"
        )
    body.append(
        "<p>Cost equivalents count metered historical calls that returned unchanged and Jev would skip. "
        "These are gross estimates under the historical schedule. Earlier accepted replies and subsequent "
        "input are fixed, so this does not measure the behavior of a recursively gated live session.</p>"
    )
    atomic_private_write(directory / "index.html", page("Jev answer routing replay", "".join(body)))


def report(directory, review=None, capture_review=None):
    manifest = json.loads((directory / "manifest.json").read_text())
    for fname, field in (
        ("inputs.jsonl", "inputs_sha256"),
        ("dispatches.jsonl", "dispatches_sha256"),
        ("controls.json", "controls_sha256"),
    ):
        if file_hash(directory / fname) != manifest[field]:
            raise ValueError(f"Frozen {fname} changed")
    inputs = {r["id"]: r for r in read_rows(directory / "inputs.jsonl")}
    calls = read_rows(directory / "dispatches.jsonl")
    predictions = {}
    for path in sorted((directory / "predictions").glob("*.json")):
        response = json.loads(path.read_text())
        identity = response["id"]
        if (
            identity not in inputs
            or response["input_hash"] != digest(inputs[identity])
            or response["model"] != manifest["model"]
            or len(response["batches"]) != len(inputs[identity]["batches"])
        ):
            raise ValueError("Prediction does not match its frozen input")
        predictions[identity] = response
    t = manifest["threshold"]
    rows = score_calls(calls, predictions, t)
    strict = valid_rows(rows)
    controls = []
    for label in json.loads((directory / "controls.json").read_text()):
        expected = {k: "forward" if v else "skip" for k, v in label["expected"].items()}
        decisions = {k: route([label["id"]], predictions, k, t) for k in expected}
        decision = {
            k: (verdict if isinstance(detail, (int, float)) else "unscored (forward)")
            for k, (verdict, detail) in decisions.items()
        }
        controls.append({"id": label["id"], "expected": expected, "decision": decision})
    batches = [b for r in predictions.values() for b in r["batches"]]
    attempts = [a for b in batches for a in b["attempts"]]
    times = sorted(a["seconds"] for a in attempts if a.get("status") == 200)
    n = len(times)
    usage = Counter()
    for b in batches:
        usage.update({k: v for k, v in b.get("usage", {}).items() if type(v) is int})
    provider = {
        "requested_model": manifest["model"],
        "resolved_models": dict(Counter(b.get("resolved_model") for b in batches if b.get("resolved_model"))),
        "captured_inputs": len(predictions),
        "missing_inputs": len(inputs) - len(predictions),
        "http_attempts": len(attempts),
        "status": dict(Counter(str(a.get("status", a.get("error"))) for a in attempts)),
        "batch_errors": sum("error" in b for b in batches),
        "usage": dict(usage),
        "p50_seconds": round(median(times), 4) if n else None,
        "p95_seconds": times[math.ceil(0.95 * n) - 1] if n else None,
        "max_seconds": max(times) if n else None,
    }
    historical_models = manifest.get("historical_models", [])
    selection = json.loads((directory / "review-selection.json").read_text())
    if (
        manifest.get("review_selection_sha256")
        and file_hash(directory / "review-selection.json") != manifest["review_selection_sha256"]
    ):
        raise ValueError("Frozen review selection changed.")
    review_packet(directory, selection, inputs)
    summary = {
        "threshold": t,
        "total_completed": len(rows),
        "model_scored_exact": len(strict),
        "fallback": dict(Counter(r["fallback_reason"] for r in rows if r["fallback_reason"])),
        "historical_models": historical_models,
        "exact_by_lane": by_lane(strict),
        "all_including_fallback_by_lane": by_lane(rows),
        "by_lane_if_any_screen_flag_forwards": by_lane(score_calls(calls, predictions, t, True)),
        "gross_value_of_agreed_skips": cost_of_unchanged_skips(strict),
        "threshold_sensitivity": {
            str(x): by_lane(valid_rows(score_calls(calls, predictions, x))) for x in (0.01, 0.05, 0.1, 0.25, 0.5)
        },
        "provider": provider,
        "controls": controls,
        "review": review_results(
            review,
            selection,
            rows,
            legacy_sol=not historical_models or all("sol" in model for model in historical_models),
        ),
        "capture_review": capture_reviews(capture_review, rows, inputs, predictions, t),
    }
    for name in ("timing", "findings"):
        if (directory / (name + ".json")).exists():
            summary[name] = json.loads((directory / (name + ".json")).read_text())
    write_rows(directory / "scored-calls.jsonl", rows)
    write_json(directory / "summary.json", summary)
    render(directory, summary, rows, inputs)
    print(
        json.dumps(
            {k: summary[k] for k in ("total_completed", "model_scored_exact", "fallback", "exact_by_lane", "provider")},
            indent=2,
        )
    )
    return summary
