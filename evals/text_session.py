"""Replay a text-only conversation through the current assistance runtime.

Personal scenarios, contexts and generated traces must stay outside this repository.
No capture, audio, images or external-provider credentials are used.
"""

import argparse
import hashlib
import html
import json
import queue
import shutil
import threading
import time
from pathlib import Path

from otsc.codex import CodexProvider
from otsc.codex_server import close_servers
from otsc.context import ContextStore
from otsc.context_builder import ContextBuilder
from otsc.models import NoAnswerUpdate
from otsc.output_categories import WORK, CategoryBrowser
from otsc.output_history import OutputHistory
from otsc.parallel_assistance import CategoryCoordinator, CategoryDemoProvider, WorkJSONProvider, WorkProvider
from otsc.planning import CombinedTaskProvider, TaskPlanningProvider
from otsc.privacy import private_directory, private_write
from otsc.quick import QuickProvider
from otsc.settings import load_settings
from otsc.telemetry import digest, release_manifest


class RunJournal:
    def __init__(self, directory):
        self.directory = private_directory(Path(directory))
        self.started = time.monotonic()
        self.lock = threading.Lock()
        self.records = []
        self.call_count = 0

    def record(self, event, **fields):
        row = {"event": event, "wall_seconds": round(time.monotonic() - self.started, 4), **fields}
        with self.lock:
            self.records.append(row)
            with (self.directory / "events.jsonl").open("a") as output:
                output.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        return row

    def next_call(self):
        with self.lock:
            self.call_count += 1
            return self.call_count


class RecordedProvider:
    def __init__(self, base, journal):
        self.base, self.choice, self.journal = base, base.choice, journal

    def generate_json(self, snapshot, lane, token, progress, *, schema, system, prompt):
        number = self.journal.next_call()
        started = time.monotonic()
        record = {"number": number, "lane": lane, "model": self.choice.model_dump(),
                  "snapshot": snapshot.prompt_context(), "schema": schema,
                  "system": system, "prompt": prompt,
                  "system_hash": digest(system), "schema_hash": digest(schema),
                  "prompt_characters": len(system) + len(prompt)}
        self.journal.record("provider_started", number=number, lane=lane, evidence_revision=snapshot.evidence_revision)
        try:
            response = self.base.generate_json(snapshot, lane, token, progress,
                                               schema=schema, system=system, prompt=prompt)
            record["response"] = response
            return response
        except Exception as error:
            record["error"] = str(error)
            raise
        finally:
            record["elapsed_seconds"] = round(time.monotonic() - started, 4)
            folder = private_directory(self.journal.directory / "calls")
            private_write(folder / f"{number:04d}-{lane}.json", json.dumps(record, ensure_ascii=False, indent=2))
            self.journal.record("provider_finished", number=number, lane=lane,
                                elapsed_seconds=record["elapsed_seconds"], error=record.get("error"))


class TextOnlyVisual:
    def generate(self, snapshot, lane, token, progress):
        return NoAnswerUpdate(reason="Visuals are outside this text-only experiment.")


class SyntheticMemory:
    def generate_json(self, *arguments, **keywords):
        return {"upsert": [], "remove": [], "observed_files": [], "retire_files": []}


def render_review(directory):
    manifest = json.loads((directory / "manifest.json").read_text())
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    escape = html.escape
    stimuli = [event for event in events if event["event"] == "stimulus"]
    rows, metrics = [], []
    for stimulus in stimuli:
        identity = stimulus["id"]
        outputs = [event for event in events if event["event"] == "output" and event.get("stimulus_id") == identity]
        valid = [event for event in outputs if event.get("accepted") and not event.get("duplicate")]
        latencies = {}
        for lane in ("quick", "deep"):
            candidate = next((event for event in valid if event["lane"] == lane and event["type"] == "result"), None)
            latencies[lane] = round(candidate["wall_seconds"] - stimulus["wall_seconds"], 3) if candidate else None
        previews = [event for event in events if event["event"] == "preview" and event.get("stimulus_id") == identity and event["lane"] == "quick" and event.get("current")]
        request_ids = {event["request_id"] for event in outputs if event["lane"] == "quick"}
        streamed = [event for event in events if event["event"] == "first_output"
                    and event.get("lane") == "quick" and event.get("request_id") in request_ids]
        first_stream = round(streamed[0]["wall_seconds"] - stimulus["wall_seconds"], 3) if streamed else None
        metric = {"id": identity, "simulated_seconds": stimulus["offset_seconds"],
                  "first_streamed_say_text_seconds": first_stream,
                  "say_preview_seconds": round(previews[0]["wall_seconds"] - stimulus["wall_seconds"], 3) if previews else None,
                  "say_available_seconds": latencies["quick"], "work_available_seconds": latencies["deep"],
                  "terminal_types": [event["type"] for event in outputs if event["lane"] != "visual"]}
        work_ids = {event["request_id"] for event in outputs if event["lane"] == "deep"}
        for name in ("work_plan_available", "work_content_started", "work_content_complete"):
            stage = next((event for event in events if event["event"] == name and event.get("lane") == "deep"
                          and event.get("request_id") in work_ids), None)
            metric[name + "_seconds"] = round(stage["wall_seconds"] - stimulus["wall_seconds"], 3) if stage else None
        metrics.append(metric)
        rows.append(f'<section id="{escape(identity)}"><h2>{stimulus["offset_seconds"] // 60:02d}:{stimulus["offset_seconds"] % 60:02d} — {escape(identity)}</h2>')
        rows.append('<p><b>' + escape(stimulus["speaker"]) + '</b>: ' + escape(stimulus["text"]) + '</p>')
        rows.append('<p>Timing: ' + escape(json.dumps(metric)) + '</p>')
        for event in outputs:
            if event["lane"] == "visual":
                continue
            rows.append('<h3>' + escape(event["lane"] + ' — ' + event["type"]) + (' (accepted)' if event.get('accepted') else ' (not published)') + '</h3>')
            response = event.get("response", {})
            for reply in response.get("conversation", []):
                rows.append('<blockquote>' + escape(reply["text"]) + '</blockquote>')
            for artifact in response.get("artifacts", []):
                if artifact["id"] == "_assistance_plan":
                    continue
                rows.append('<h4>' + escape(artifact["title"]) + '</h4><pre>' + escape(artifact["content"]) + '</pre>')
            if event.get("message") or event.get("reason"):
                rows.append('<p>' + escape(event.get("message") or event.get("reason")) + '</p>')
            details = {key: value for key, value in event.items() if key not in {'category_state', 'snapshot'}}
            rows.append('<details><summary>Result, citations and delivery notes</summary><pre>' + escape(json.dumps(details, ensure_ascii=False, indent=2)) + '</pre></details>')
        rows.append('</section>')
    private_write(directory / 'timings.json', json.dumps(metrics, indent=2))
    links = ' · '.join(f'<a href="#{escape(stimulus["id"])}">{escape(stimulus["id"])}</a>' for stimulus in stimuli)
    page = '<!doctype html><meta charset="utf-8"><title>Text session review</title><style>body{font:16px/1.5 system-ui;max-width:1150px;margin:30px auto;padding:20px;background:#f7f3e8;color:#282821}pre{white-space:pre-wrap;overflow-wrap:anywhere;background:#fffdf5;padding:14px}section{border-top:1px solid #c9c2ad;margin-top:30px}nav{font-size:13px}blockquote{border-left:4px solid #88754c;padding-left:16px}a{color:#655329}summary{cursor:pointer}</style>'
    page += '<h1>Continuous text-session review</h1><p>One retained application context, plan, memory and output history. Simulated session time and measured wall time are separate. No audio/OCR/image validation. Semantic judgments require review.</p><nav>' + links + '</nav>'
    page += '<details><summary>Run identity and limitations</summary><pre>' + escape(json.dumps(manifest, indent=2)) + '</pre></details>'
    page += ''.join(rows)
    private_write(directory / 'index.html', page)
    return metrics


def run_session(scenario_path, context_path, output, *, live=False, timeout=240, limit=None, deep_reasoning=None, deep_model=None):
    directory = Path(output).resolve()
    if directory.exists() and any(directory.iterdir()):
        raise ValueError("Use a new directory; previous runs are immutable")
    scenario = json.loads(Path(scenario_path).read_text())
    task_context = Path(context_path).read_text()
    if not isinstance(scenario.get("events"), list) or not scenario["events"]:
        raise ValueError("The scenario needs a nonempty events list")
    events = scenario["events"][:limit] if limit else scenario["events"]
    settings = load_settings().model_copy(deep=True)
    if deep_model is not None:
        settings.deep.model = deep_model
    if deep_reasoning is not None:
        settings.deep.reasoning = deep_reasoning
    for role in ("quick", "deep", "planner", "context_builder"):
        choice = getattr(settings, role)
        if live and choice.provider != "codex":
            raise ValueError("This experiment only authorizes existing Codex authentication")
        choice.send_images = False
    journal = RunJournal(directory)
    clock_epoch = float(scenario.get("clock_epoch", 1_793_052_000.0))
    simulated_time = [clock_epoch]
    context = ContextStore(session_id=scenario["id"], clock=lambda: simulated_time[0])
    context.set_goal(task_context)
    for index, observation in enumerate(context.observations):
        observation.id = f'context-{index}'
    browser, history = CategoryBrowser(), OutputHistory()
    source_events = {}
    manifest = {"scenario_id": scenario["id"], "split": scenario.get("split", "development"),
                "scenario_sha256": hashlib.sha256(Path(scenario_path).read_bytes()).hexdigest(),
                "context_sha256": hashlib.sha256(task_context.encode()).hexdigest(),
                "product": release_manifest(), "models": {role: getattr(settings, role).model_dump() for role in ("quick", "deep", "planner", "context_builder")},
                "combined_deep": settings.combined_deep, "live": live, "events": len(events),
                "experiment_overrides": {key: value for key, value in {"deep_reasoning": deep_reasoning, "deep_model": deep_model}.items() if value is not None},
                "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "clock_epoch": clock_epoch,
                "simulated_interview_seconds": scenario.get("duration_seconds", 1800),
                "scope": "Text already available to ContextStore; actual Say, Work and ContextBuilder providers. Visual planning/rendering, capture filtering, ASR and OCR are excluded.",
                "session_state": "Continuous application state and previous outputs. The product's ephemeral model requests are unchanged; this is not isolated-question prompting.",
                "timing": "Session timestamps advance with the script. Ordinary events wait for answer lanes to settle; explicit overlap events advance after their configured wall-clock delay. Real call latency is never scaled.",
                "semantic_review": "Pending assistant review; no human calibration.",
                "timing_report_version": 3,
                "preview_limit": "First streamed characters are provisional, not a complete actionable utterance. Validated Say availability is the conservative answer-time measure."}
    private_write(directory / 'manifest.json', json.dumps(manifest, indent=2))
    private_write(directory / 'context.txt', task_context)
    private_write(directory / 'scenario.json', Path(scenario_path).read_text())
    snapshot_directory = private_directory(directory / 'product-source')
    for source in (Path(__file__).resolve().parents[1] / 'otsc').glob('*.py'):
        shutil.copy2(source, snapshot_directory / source.name)
    shutil.copy2(__file__, snapshot_directory / 'text_session.py')

    def base_provider(role):
        return RecordedProvider(CodexProvider(getattr(settings, role)), journal)

    def provider_for_lane(lane):
        if lane == 'visual':
            return TextOnlyVisual()
        if not live:
            return CategoryDemoProvider()
        if lane == 'quick':
            return QuickProvider(base_provider('quick'), verbal_only=True)
        work = WorkJSONProvider(base_provider('deep'))
        planning = CombinedTaskProvider(work) if settings.combined_deep else TaskPlanningProvider(work, WorkJSONProvider(base_provider('planner')))
        return WorkProvider(planning)

    coordinator = CategoryCoordinator(context, provider_for_lane, trace=journal)
    memory = ContextBuilder(context, lambda: base_provider('context_builder') if live else SyntheticMemory(), trace=journal)

    def process_events():
        processed = False
        while True:
            try:
                event = coordinator.events.get_nowait()
            except queue.Empty:
                break
            processed = True
            job = event.get('job')
            if not job:
                journal.record('coordinator_notice', details=event)
                continue
            stimulus_id = next((source_events[o.id] for o in reversed(job.snapshot.observations) if o.id in source_events), None)
            lane = job.lane
            if event['type'] == 'progress':
                if event.get('message', '').startswith('Work draft: '):
                    journal.record('work_preview', lane=lane, stimulus_id=stimulus_id,
                                   preview=json.loads(event['message'][12:]), current=coordinator.event_is_current(event))
                if event.get('message', '').startswith(('Draft:', 'Reply draft:')):
                    journal.record('preview', lane=lane, stimulus_id=stimulus_id, text=event['message'].split(': ', 1)[1],
                                   current=coordinator.event_is_current(event))
                continue
            accepted = coordinator.accept(event)
            row = {"type": event['type'], "lane": lane, "stimulus_id": stimulus_id,
                   "accepted": accepted, "duplicate": event.get('duplicate', False),
                   "request_id": job.request_id, "evidence_revision": job.snapshot.evidence_revision,
                   "snapshot": job.snapshot.prompt_context()}
            for key in ('message', 'reason', 'elapsed', 'delivery_notes'):
                if key in event:
                    row[key] = event[key]
            if 'response' in event:
                row['response'] = event['response'].model_dump()
            if accepted and event['type'] == 'result' and not event.get('duplicate'):
                entry = history.append(event['response'], identity=job.request_id + ':' + lane,
                                       session_id=job.snapshot.session_id, goal=job.snapshot.goal,
                                       lane=lane, sources=job.snapshot.observations, at=simulated_time[0])
                browser.ingest(entry)
                row['category_state'] = {
                    'active_key': browser.state.active_key,
                    'types': {key: {'cursor': state.cursor, 'following': state.following,
                                    'version_count': len(state.versions)}
                              for key, state in browser.state.types.items()},
                }
            journal.record('output', **row)
        while True:
            try:
                event = memory.events.get_nowait()
            except queue.Empty:
                break
            processed = True
            accepted = memory.accept(event)
            journal.record('memory_result', accepted=accepted, error=event.get('error'), notes=event.get('notes'),
                           elapsed_seconds=event.get('seconds'),
                           update=event['update'].model_dump() if event.get('update') else None)
        memory.request()
        coordinator.request(manual=False)
        return processed

    try:
        for event in events:
            simulated_time[0] = clock_epoch + event['offset_seconds']
            speaker = event.get('speaker', 'other_people')
            observation = context.add('speech', event['text'], 'microphone' if speaker == 'primary_user' else 'system',
                                      speaker, at=simulated_time[0], interrupting=event.get('interrupting', False))
            if observation is None:
                raise ValueError('Scenario event was coalesced as an exact delivery duplicate')
            observation.id = 'event-' + event['id']
            source_events[observation.id] = event['id']
            journal.record('stimulus', **event)
            if event.get('hold_work'):
                browser.select_type(WORK, follow=False)
            coordinator.request(manual=event.get('manual', False))
            memory.request()
            started = time.monotonic()
            overlap_after = event.get('advance_after_seconds')
            while time.monotonic() - started < timeout:
                process_events()
                if overlap_after is not None and time.monotonic() - started >= overlap_after:
                    break
                key = context.evidence_key()
                settled = all(lane not in coordinator.active_lanes and coordinator.lane_evidence.get(lane) == key
                              for lane in coordinator.queues)
                if settled and overlap_after is None:
                    break
                time.sleep(.03)
            else:
                journal.record('event_deadline', stimulus_id=event['id'], seconds=timeout)
                coordinator.cancel()
            journal.record('event_finished', stimulus_id=event['id'], context_items=len(context.context_items),
                           retained_sources=len(context.retained_sources), category_rows=browser.rows())
            render_review(directory)
            print(json.dumps({'event': event['id'], 'completed': True, 'wall_seconds': round(time.monotonic() - journal.started, 1)}), flush=True)
        deadline = time.monotonic() + min(timeout, 60)
        while (coordinator.active_lanes or memory.job) and time.monotonic() < deadline:
            process_events()
            time.sleep(.03)
    finally:
        coordinator.close()
        memory.close()
        close_servers()
        journal.record('session_finished', elapsed_seconds=time.monotonic() - journal.started)
        render_review(directory)
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scenario', required=True)
    parser.add_argument('--context', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--timeout', type=float, default=240)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--deep-reasoning', choices=('none', 'low', 'medium'), help='Override only this replay; saved application settings are unchanged.')
    parser.add_argument('--deep-model', help='Override only this replay; saved application settings are unchanged.')
    options = parser.parse_args()
    print(run_session(options.scenario, options.context, options.output, live=options.live,
                      timeout=options.timeout, limit=options.limit, deep_reasoning=options.deep_reasoning, deep_model=options.deep_model))


if __name__ == '__main__':
    main()
