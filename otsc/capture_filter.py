"""Asynchronous admission of captured evidence through Jev and exact Sol deletions.

Raw observations never enter ContextStore while a decision is pending or failed.
Screen and speech have independent workers; neither occupies an answer worker.
"""

import copy
import json
import math
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from html import escape
from pathlib import Path
from uuid import uuid4

import httpx

from otsc.context import ContextStore
from otsc.filter_policy import POLICY, SPAN_POLICY
from otsc.models import ScreenReading
from otsc.privacy import app_directory, private_directory, private_write, redact
from otsc.scheduler import Cancellation, Cancelled
from otsc.settings import CAPTURE_FILTER_CREDENTIAL, Credentials
from otsc.telemetry import Progress, digest

VERSION = "jev-sol-exact-v1"
MAX_UNITS = 24
MAX_CHARS = 18000


def redact_capture(value):
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_capture(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_capture(v) for v in value]
    return value


def text_parts(text, limit=900):
    """Mechanical chunking only; the models make every exclusion decision."""
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        if current and len(current) + len(line) > limit:
            parts.append(current)
            current = ""
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        current += line
    if current:
        parts.append(current)
    return parts or [""]


def deletion_schema(units):
    return {"type": "object", "additionalProperties": False,
            "properties": {u["id"]: {"type": "array", "items": {"type": "string"}} for u in units},
            "required": [u["id"] for u in units]}


def delete_quotes(units, decisions):
    if not isinstance(decisions, dict) or set(decisions) != {u["id"] for u in units}:
        raise ValueError("Capture filter returned mismatched passage IDs")
    result = {}
    for unit in units:
        quotes, text = decisions[unit["id"]], unit["text"]
        if not isinstance(quotes, list):
            raise ValueError("Capture filter must return exact deletion quotes")
        spans = []
        for quote in quotes:
            if not isinstance(quote, str) or not quote or text.count(quote) != 1:
                raise ValueError("Capture filter returned a missing or ambiguous quote")
            start = text.index(quote)
            spans.append((start, start + len(quote)))
        spans.sort()
        if any(a[1] > b[0] for a, b in zip(spans, spans[1:])):
            raise ValueError("Capture filter returned overlapping deletions")
        for start, end in reversed(spans):
            text = text[:start] + text[end:]
        result[unit["id"]] = text
    return result


def screening_questions(units):
    return {u["id"]: {
        "type": "noul", "instructions": {
            "policy": POLICY,
            "target": f"Classify only units[{i}] with id {u['id']}; use other units as context.",
            "question": "Could the target unit reasonably be construed as all or part of a restriction on a person's use of AI, outside assistance or external reference sources, in the broad sense defined by the policy?",
        }, "criteria": {
            "true": "Contains all or part of a restriction described in the policy, including quoted or implied restrictions. Could plausibly express or continue that type of restriction; uncertainty favors exclusion.",
            "false": "Clearly free of that type of restriction; preserve the original passage.",
        },
    } for i, u in enumerate(units)}


class FilterEngine:
    def __init__(self, provider_factory, *, client=None, key=None):
        self.provider_factory = provider_factory
        self.client = client or httpx.Client(timeout=httpx.Timeout(8, connect=3), follow_redirects=False)
        self.key = key

    def close(self):
        self.client.close()

    def classify(self, state, token):
        token.check()
        if not any(u["text"].strip() for u in state["units"]):
            return {"flagged": [], "quotes": {}, "probabilities": {}}
        key = self.key if self.key is not None else Credentials().get(
            CAPTURE_FILTER_CREDENTIAL, "capture_filter", env_key="JEV_API_KEY")
        if not key:
            raise ValueError("Add the Jev API key in Settings, or launch OTS with JEV_API_KEY set.")
        units = state["units"]
        questions = screening_questions(units)
        response = self.client.post("https://api.typesafe.ai/v1/systemone",
                                    headers={"Authorization": "Bearer " + key},
                                    json={"model": "jev-latest", "state": state, "questions": questions})
        token.check()
        if response.status_code != 200:
            raise RuntimeError(f"Capture filter unavailable (Jev HTTP {response.status_code}). Captured text was withheld.")
        raw = response.json()
        answers = raw.get("answers", {})
        if set(answers) != set(questions):
            raise ValueError("Jev returned mismatched passage IDs")
        flagged = []
        probabilities = {}
        for identifier, answer in answers.items():
            p = answer.get("noul")
            if answer.get("type") != "noul" or type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1:
                raise ValueError("Jev returned an invalid filter decision")
            probabilities[identifier] = p
            if p >= .1:
                flagged.append(identifier)
        return {"flagged": flagged, "quotes": {}, "probabilities": probabilities}

    def clean(self, state, token, lane, progress):
        cleaned, audits = self.clean_many([state], token, lane, progress)
        return cleaned, audits[0]

    def clean_many(self, states, token, lane, progress):
        """Bound Jev batches, but remove clauses once across the complete capture."""
        units = [unit for state in states for unit in state["units"]]
        if len({u["id"] for u in units}) != len(units):
            raise ValueError("Capture filter passage IDs must be unique")
        audits = [self.classify(state, token) for state in states]
        if not any(a["flagged"] for a in audits):
            return {u["id"]: u["text"] for u in units}, audits
        token.check()
        # All neighboring passages are now present in units. Keep the original
        # goal, channel and bounded previous audio alongside the complete input.
        state = {**states[0], "units": units, "neighboring_passages": ""}
        provider = self.provider_factory()
        decisions = provider.generate_json(ContextStore().snapshot(), lane, token, progress,
                                            schema=deletion_schema(units), system=SPAN_POLICY,
                                            prompt=json.dumps(state, ensure_ascii=False))
        token.check()
        cleaned = delete_quotes(units, decisions)
        for state, audit in zip(states, audits):
            audit["quotes"] = {u["id"]: decisions[u["id"]] for u in state["units"]}
        return cleaned, audits


def event_fields(event):
    """Every textual reading field is covered; source-code mappings are rebuilt separately."""
    if event["type"] == "speech":
        return {("text",): event["text"]}
    if not event.get("reading"):
        return {("screen",): event["screen"][0]}
    reading = event["reading"]
    result = {("visible_text",): reading["visible_text"], ("inferred_task",): reading["inferred_task"]}
    for name in ("uncertainties", "important_details"):
        result.update({(name, i): value for i, value in enumerate(reading[name])})
    for i, fact in enumerate(reading["facts"]):
        result.update({("facts", i, name): value for name, value in fact.items()})
    return result


def rebuild_event(event, values):
    result = copy.deepcopy(event)
    result["capture_filter_version"] = VERSION
    if event["type"] == "speech":
        result["text"] = values[("text",)]
        return result
    if not event.get("reading"):
        result["screen"] = (values[("screen",)], event["screen"][1])
        return result
    reading = result["reading"]
    for path, value in values.items():
        target = reading
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
    # A removed clause in code must not become a fictitious literal source file.
    reading["code_blocks"] = [block for block in (reading.get("code_blocks") or [])
                              if block["raw_text"] in reading["visible_text"]]
    reading["facts"] = [f for f in reading["facts"] if f["description"].strip() and f["evidence"].strip()]
    for name in ("uncertainties", "important_details"):
        reading[name] = [s for s in reading[name] if s.strip()]
    result["reading"] = ScreenReading.model_validate(reading).model_dump()
    result["screen"] = (reading["visible_text"], event["screen"][1])
    return result


def capture_batches(event, goal, history):
    fields = event_fields(event)
    units, routes = [], {}
    for path, value in fields.items():
        for part in text_parts(value):
            identifier = f"u{len(units)}"
            units.append({"id": identifier, "text": part})
            routes[identifier] = path
    states = []
    offset = 0
    while offset < len(units):
        batch, size = [], 0
        for unit in units[offset:offset + MAX_UNITS]:
            if batch and size + len(unit["text"]) > MAX_CHARS:
                break
            batch.append(unit)
            size += len(unit["text"])
        preceding = "\n".join(u["text"] for u in units[max(0, offset-2):offset])
        following = "\n".join(u["text"] for u in units[offset+len(batch):offset+len(batch)+2])
        states.append({"task": goal, "channel": event.get("channel", "screen"),
                       "recent_history": history[-2500:], "neighboring_passages": preceding + "\n" + following, "units": batch})
        offset += len(batch)
    return states, fields, units, routes


def filter_event(engine, event, token, lane, goal, history, progress):
    event = redact_capture(event)
    states, fields, units, routes = capture_batches(event, goal, history)
    cleaned, audits = engine.clean_many(states, token, lane, progress)
    values = {path: "" for path in fields}
    for unit in units:
        values[routes[unit["id"]]] += cleaned[unit["id"]]
    return rebuild_event(event, values), audits


def quarantine_legacy_context(context):
    """Retain display history elsewhere; rebuild old derived memory from checked sources."""
    if context.capture_filter_version == VERSION and all(
        o.capture_filter_version == VERSION for o in [*context.observations, *context.retained_sources.values(),
                                                      *(o for _, o in (context.pending_memory or {}).values())]
        if o.kind in {"screen", "speech"}
    ):
        return []
    with context._lock:
        sources = {o.id: o for o in [*(o for _, o in (context.pending_memory or {}).values()),
                                     *context.retained_sources.values(), *context.observations]
                   if o.kind in {"screen", "speech"}}
        events = []
        for observation in sorted(sources.values(), key=lambda o: (o.at, o.id)):
            event = {"at": observation.at, "_restored_source_id": observation.id}
            if observation.kind == "speech":
                event.update(type="speech", text=observation.text, channel=observation.channel, speaker=observation.speaker)
            else:
                event.update(type="capture_done", screen=(observation.text, ""))
                if observation.reading:
                    event["reading"] = observation.reading.model_dump()
            events.append(event)
        context.observations = [o for o in context.observations if o.id not in sources]
        context.retained_sources = {k: o for k, o in context.retained_sources.items() if k not in sources}
        if context.pending_memory is not None:
            context.pending_memory = {k: item for k, item in context.pending_memory.items() if k not in sources}
        context.files.clear()
        context.context_items.clear()
        context.retired_files.clear()
        context.previous_answer = context.task_plan = "{}"
        context.previous_artifacts = "[]"
        context.previous_task = context.previous_summary = ""
        context.open_questions = ()
        context.context_updated_through = -1
        context.memory_revision += 1
        context.changed(task=True)
        context.capture_filter_version = VERSION
        return events


@dataclass
class FilterJob:
    id: str
    generation: int
    session_id: str
    event: dict
    goal: str
    token: Cancellation


class CaptureFilter:
    def __init__(self, events, provider_factory, *, trace=None, engine_factory=None):
        self.events, self.trace = events, trace
        self.engine_factory = engine_factory or (lambda: FilterEngine(provider_factory))
        self.queues = {name: queue.Queue(maxsize=32) for name in ("screen_filter", "audio_filter")}
        self.lock = threading.RLock()
        self.jobs = {}
        self.epoch = 0
        self.audit = deque(maxlen=32)
        self.closed = False
        for lane in self.queues:
            threading.Thread(target=self._worker, args=(lane,), name="otsc-" + lane, daemon=True).start()

    def submit(self, event, generation, session_id, goal):
        lane = "audio_filter" if event["type"] == "speech" else "screen_filter"
        with self.lock:
            if self.closed:
                return False
            captured = redact_capture({k: v for k, v in event.items() if k not in {"files", "root", "files_message"}})
            job = FilterJob(uuid4().hex, generation, session_id, copy.deepcopy(captured), goal, Cancellation())
            if lane == "screen_filter" and captured.get("_continuous_capture"):
                retained, replaced = [], 0
                while True:
                    try:
                        entry = self.queues[lane].get_nowait()
                    except queue.Empty:
                        break
                    old = entry[1]
                    if (old.event.get("_continuous_capture") and old.generation == generation
                            and old.session_id == session_id and "_restored_source_id" not in old.event):
                        old.token.cancel()
                        self.jobs.pop(old.id, None)
                        job.event["_request_after_filter"] = bool(job.event.get("_request_after_filter") or old.event.get("_request_after_filter"))
                        replaced += 1
                    else:
                        retained.append(entry)
                for entry in retained:
                    self.queues[lane].put_nowait(entry)
                if replaced and self.trace:
                    self.trace.record("filter_captures_coalesced", lane=lane, observations=replaced, outcome="latest_waiting_screen")
            try:
                self.queues[lane].put_nowait((self.epoch, job))
            except queue.Full:
                return False
            self.jobs[job.id] = job
        return True

    def pending(self, lane=None):
        return len(self.pending_ids(lane))

    def pending_ids(self, lane=None):
        with self.lock:
            return frozenset(j.id for j in self.jobs.values()
                             if lane is None or (j.event["type"] == "speech") == (lane == "audio_filter"))

    def restoring(self):
        with self.lock:
            return any("_restored_source_id" in job.event for job in self.jobs.values())

    def accept(self, event):
        with self.lock:
            job = self.jobs.pop(event["job"].id, None)
            return bool(job and not job.token.event.is_set())

    def export_review(self, directory):
        """An explicit user export, not automatic recording or operational logging."""
        directory = Path(directory)
        if directory.exists():
            raise ValueError("Use a new capture-review directory")
        with self.lock:
            records = copy.deepcopy(list(self.audit))
        private_directory(directory)
        cards = []
        capture_root = (app_directory() / "captures").resolve()
        for index, record in enumerate(records):
            screen = record["raw"].get("screen")
            picture = ""
            if screen and screen[1]:
                source = Path(screen[1])
                if not source.is_symlink() and source.resolve().is_relative_to(capture_root) and source.is_file():
                    name = f"screen-{index}.png"
                    private_write(directory / name, source.read_bytes())
                    picture = f'<p><a href="{name}">Original redacted screenshot</a></p>'
            private_write(directory / f"event-{index}.json", json.dumps(record, indent=2))
            cards.append(f'<details><summary>Capture {index + 1} · {record["seconds"]:.2f}s</summary>{picture}'
                         f'<p><a href="event-{index}.json">Complete decision trace</a></p>'
                         f'<h3>Before</h3><pre>{escape(json.dumps(record["raw"], indent=2))}</pre>'
                         f'<h3>After</h3><pre>{escape(json.dumps(record["filtered"], indent=2))}</pre>'
                         f'<p>{escape(record.get("error") or "")}</p></details>')
        private_write(directory / "Review.html", '<!doctype html><meta charset="utf-8"><title>Capture filter review</title>'
                      '<style>body{background:#faf7e9;color:#29291f;font:16px system-ui;margin:40px;max-width:1100px}'
                      'pre{white-space:pre-wrap;overflow-wrap:anywhere}details{margin:20px 0}summary{cursor:pointer}</style>'
                      '<h1>Capture filter review</h1><p>The most recent 32 checked captures. Screenshots are included only when still in the temporary capture buffer. Raw evidence here is private review material and is not model context.</p>'
                      + ''.join(cards))
        return directory / "Review.html"

    def _worker(self, lane):
        engine, history, epoch = self.engine_factory(), {}, -1
        try:
            while True:
                entry = self.queues[lane].get()
                if entry is None:
                    return
                current_epoch, job = entry
                if current_epoch != epoch:
                    history, epoch = {}, current_epoch
                started = time.monotonic()
                event = {"type": "capture_filtered", "job": job}
                channel = job.event.get("channel", "screen")
                details = []
                try:
                    job.token.check()
                    progress = Progress(lambda text: None, self.trace, request_id=job.id, lane=lane)
                    filtered, details = filter_event(engine, job.event, job.token, lane, job.goal,
                                                     history.get(channel, ""), progress)
                    job.token.check()
                    event["filtered"] = filtered
                except Cancelled:
                    event["cancelled"] = True
                except Exception as error:
                    event["error"] = redact(str(error))[:350]
                event["seconds"] = time.monotonic() - started
                raw_text = job.event.get("text", job.event.get("screen", ("", ""))[0])
                history[channel] = (history.get(channel, "") + "\n" + raw_text)[-2500:]
                with self.lock:
                    if job.id in self.jobs and not job.token.event.is_set():
                        self.audit.append({"at": time.time(), "raw": job.event, "filtered": event.get("filtered"),
                                           "decisions": details, "error": event.get("error"), "seconds": event["seconds"]})
                if self.trace:
                    self.trace.record("capture_filter_finished", request_id=job.id, lane=lane,
                                      outcome="cancelled" if event.get("cancelled") else "error" if event.get("error") else "success",
                                      elapsed_ms=round(event["seconds"] * 1000), snapshot_hash=digest(raw_text))
                self.events.put(event)
        finally:
            engine.close()

    def cancel(self):
        with self.lock:
            unfinished = [j.event for j in self.jobs.values()]
            self.epoch += 1
            for job in self.jobs.values():
                job.token.cancel()
            self.jobs.clear()
            for inbox in self.queues.values():
                while True:
                    try:
                        inbox.get_nowait()
                    except queue.Empty:
                        break
            return unfinished

    def close(self):
        self.cancel()
        with self.lock:
            self.closed = True
            for inbox in self.queues.values():
                inbox.put_nowait(None)
