"""Deterministic output mutations and real loopback HTTP stream failures.

No external model requests, real credentials, capture, or audio playback.
Run explicitly with --output; reports and fixtures stay outside Git.
"""

import argparse
import json
import random
import threading
import time
from collections import deque
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from otsc.context import ContextStore
from otsc.delivery import prepare_response
from otsc.output_categories import CategoryBrowser
from otsc.output_history import OutputHistory
from otsc.privacy import private_directory, private_write
from otsc.provider_status import reset_provider_failures
from otsc.providers import HTTPProvider
from otsc.quick import QuickProvider
from otsc.scheduler import Cancellation
from otsc.settings import ModelChoice
from otsc.telemetry import release_manifest


def fixture(context):
    source = context.observations[-1].id
    return dict(task="Bounded queue", summary="", observed_files=[], open_questions=[],
                conversation=[dict(source_id=source, action="answer", text="Keep the queue bounded.", artifact_effect="")],
                artifacts=[dict(id="implementation", kind="code", title="Queue length", language="python", path="",
                                basis="example", source_ids=[source], nodes=[], edges=[], annotations=[],
                                content="def queue_size(queue):\n    return len(queue)\n")])


def run_mutations(count, seed):
    context = ContextStore()
    context.set_goal("Synthetic discussion: design a bounded event queue.")
    snapshot, randomizer = context.snapshot(), random.Random(seed)
    original = fixture(context)
    values = [None, False, True, 0, 12.2, [], {}, [None], {"unexpected": ["value"]}, "", "malformed",
              "\ud800", "\udfff", "emoji \ud83d\ude80", "a\x00b", "x" * 3000, float("nan")]
    failures, timings = [], []
    for index in range(count):
        raw = deepcopy(original)
        target = randomizer.choice(("artifact", "reply", "root"))
        fields = raw["artifacts"][0] if target == "artifact" else raw["conversation"][0] if target == "reply" else raw
        field = randomizer.choice(list(fields))
        fields[field] = deepcopy(randomizer.choice(values))
        started = time.perf_counter()
        try:
            response = prepare_response(raw, snapshot, "deep", Cancellation(), lambda text: None)
            response.model_dump_json()
            browser, history = CategoryBrowser(), OutputHistory()
            entry = history.append(response, identity=str(index), session_id=snapshot.session_id, goal=snapshot.goal,
                                   lane="deep", sources=snapshot.observations)
            browser.ingest(entry)
            assert response.conversation or response.artifacts or response.summary, "All content disappeared"
            if target != "reply" and not (target == "root" and field == "conversation"):
                assert response.conversation[0].text == original["conversation"][0]["text"], "Unrelated reply lost"
            if target != "artifact" and not (target == "root" and field == "artifacts"):
                assert response.artifacts[0].content == original["artifacts"][0]["content"], "Unrelated code lost"
        except Exception as error:
            failures.append(dict(index=index, target=target, field=field, value=fields[field],
                                 error=type(error).__name__, message=str(error)[:300]))
        timings.append(time.perf_counter() - started)
    return dict(cases=count, seed=seed, failures=failures, maximum_seconds=max(timings),
                median_seconds=sorted(timings)[len(timings)//2])


def stream_delta(provider, text):
    if provider == "openai":
        return {"type": "response.output_text.delta", "delta": text}
    if provider == "anthropic":
        return {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}}
    if provider == "gemini":
        return {"candidates": [{"content": {"parts": [{"text": text}]}}]}
    return {"choices": [{"delta": {"content": text}}]}


def frame(event):
    return "data: " + json.dumps(event) + "\n\n"


class LoopbackServer:
    def __init__(self):
        self.plans = deque()
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                owner.requests.append(self.path)
                plan = owner.plans.popleft()
                self.send_response(plan.get("status", 200))
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Retry-After", "1")
                self.end_headers()
                try:
                    for part in plan["parts"]:
                        if isinstance(part, float):
                            time.sleep(part)
                        else:
                            self.wfile.write(part.encode())
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def run_network():
    context = ContextStore()
    context.set_goal("Synthetic queue discussion")
    snapshot = context.snapshot()
    answer = "Keep the queue bounded and report dropped events."
    wire = json.dumps({"answer_needed": True, "source_ids": [], "reason": "Requested answer",
                       "response": {"conversation": [{"text": answer}]}})
    cutoff = wire.index("bounded")
    rows, server = [], LoopbackServer()
    try:
        for provider_name in ("openai", "anthropic", "gemini", "groq", "compatible"):
            first, last = frame(stream_delta(provider_name, wire[:cutoff])), frame(stream_delta(provider_name, wire[cutoff:]))
            healthy = [frame(stream_delta(provider_name, wire)), "data: [DONE]\n\n"]
            broken_frames = [None, [], {"choices": None}, {"choices": [None]}, {"choices": [{"delta": None}]},
                             {"choices": [{"delta": {"content": {"metadata": True}}}]}, {"type": []},
                             {"usage": []}, {"message": []}, {"usageMetadata": []},
                             {"usage": {"input_tokens_details": [], "output_tokens_details": []}},
                             {"usage": {"input_tokens": "unknown", "cache_read_input_tokens": "many"}},
                             {"candidates": [None]}, {"candidates": [{"content": {"parts": [None]}}]},
                             {"type": "content_block_start", "index": [], "content_block": None},
                             {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": None}}]
            cases = [("chunked", [first, last, "data: [DONE]\n\n"], 200, None),
                     ("bad_json_event", [first, "data: not-json\n\n", last, "data: [DONE]\n\n"], 200, None),
                     ("malformed_events", [first, *map(frame, broken_frames), last, "data: [DONE]\n\n"], 200, None),
                     ("truncated", [first], 200, "ResponseIncomplete"),
                     ("complete_without_marker", healthy[:1], 200, None),
                     ("oversized", [frame(stream_delta(provider_name, json.dumps({"response": {"conversation": [
                         {"text": answer * 6000}]}, "answer_needed": True})))], 200, "ResponseIncomplete"),
                     ("server_error", ["temporary failure"], 502, "RuntimeError"),
                     ("rate_limit", ["limited"], 429, "RuntimeError"),
                     ("authentication", ["denied"], 401, "RuntimeError"),
                     ("cancel_stalled_read", [first, 1.0], 200, "Cancelled")]
            for name, parts, status, expected in cases:
                model = f"synthetic-{provider_name}-{name}"
                choice = ModelChoice(provider=provider_name, model=model, base_url=server.url, prepare_context=False)
                base = HTTPProvider(choice, SimpleNamespace(get=lambda *args: "synthetic-local-credential"))
                assistant = QuickProvider(base, verbal_only=True)
                for turn in ("fault", "recovery"):
                    if name == "authentication" and turn == "recovery":
                        reset_provider_failures()  # Models a deliberate credentials update.
                    server.plans.append({"parts": parts if turn == "fault" else healthy, "status": status if turn == "fault" else 200})
                    token, messages, before, timer = Cancellation(), [], len(server.requests), None
                    if name == "cancel_stalled_read" and turn == "fault":
                        timer = threading.Timer(.15, token.cancel)
                        timer.start()
                    started = time.perf_counter()
                    try:
                        result = assistant.generate(snapshot, "quick", token, messages.append)
                        result = {"text": result.conversation[0].text, "error": None}
                    except Exception as error:
                        result = {"text": None, "error": type(error).__name__, "message": str(error)[:250]}
                    if timer:
                        timer.cancel()
                    if len(server.requests) == before:
                        server.plans.popleft()
                    wanted = expected if turn == "fault" else "ProviderUnavailable" if name == "rate_limit" else None
                    passed = result["error"] == wanted and (wanted is not None or result["text"] == answer)
                    if turn == "fault" and name in {"truncated", "cancel_stalled_read"}:
                        passed &= any(message.startswith("Reply draft: Keep the queue ") for message in messages)
                    if turn == "fault" and name == "oversized":
                        passed &= any(message.startswith("Reply draft: " + answer) for message in messages)
                    if turn == "recovery" and name == "rate_limit":
                        passed &= len(server.requests) == before
                    rows.append(dict(provider=provider_name, case=name, turn=turn, passed=passed, expected_error=wanted,
                                     seconds=time.perf_counter()-started, http_requests=len(server.requests)-before,
                                     previews=[message for message in messages if message.startswith("Reply draft:")], **result))
    finally:
        server.close()
        reset_provider_failures()
    return dict(cases=len(rows), failures=[row for row in rows if not row["passed"]], results=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True)
    parser.add_argument("--mutations", type=int, default=10000)
    parser.add_argument("--seed", type=int, default=88421)
    options = parser.parse_args()
    directory = Path(options.output)
    if directory.exists() and any(directory.iterdir()):
        raise SystemExit("Use an empty output directory; preserve earlier reports.")
    private_directory(directory)
    results = dict(product=release_manifest(), external_model_calls=0, live_capture=False,
                   mutations=run_mutations(options.mutations, options.seed), network=run_network())
    results["passed"] = not results["mutations"]["failures"] and not results["network"]["failures"]
    private_write(directory / "results.json", json.dumps(results, ensure_ascii=True, indent=2))
    print(json.dumps({"passed": results["passed"], "mutation_cases": results["mutations"]["cases"],
                      "mutation_failures": len(results["mutations"]["failures"]), "network_cases": results["network"]["cases"],
                      "network_failures": len(results["network"]["failures"]), "report": str(directory / "results.json")}), flush=True)
    if not results["passed"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
