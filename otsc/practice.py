"""Private practice state for prepared prompts and conversational role-play."""

import json
import time
from collections import deque
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import Field, field_validator, model_validator

from otsc.interviewer import InterviewBrief, next_interviewer_turn
from otsc.models import Record
from otsc.privacy import app_directory
from otsc.task_setup import TaskSetup, default_practice_goal
from otsc.window_state import WindowPlacement


class PracticePrompt(Record):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    text: str = Field(min_length=1, max_length=9000)


class PracticeCard(PracticePrompt):
    label: str = Field(min_length=1, max_length=120)
    kind: Literal["clarification", "review"] = "clarification"
    available_from: int = Field(default=1, ge=1)


class PracticeDeck(Record):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,80}$")
    title: str = Field(min_length=1, max_length=180)
    language: str = Field(default="Python", max_length=80)
    setup: TaskSetup | None = None
    interviewer: InterviewBrief | None = None
    prompts: list[PracticePrompt] = Field(default_factory=list, max_length=100)
    cards: list[PracticeCard] = Field(default_factory=list, max_length=100)
    closing: str = Field(default="Thanks. That completes this problem.", max_length=1000)

    @field_validator("setup", mode="before")
    @classmethod
    def read_setup(cls, value):
        return TaskSetup.from_saved(value) if value is not None else None

    def task_goal(self):
        if self.setup:
            return self.setup.goal
        return default_practice_goal()

    @model_validator(mode="after")
    def distinct_ids(self):
        if self.interviewer and (self.prompts or self.cards):
            raise ValueError("A conversational practice deck takes its turns from the dialogue")
        if not self.interviewer and not self.prompts:
            raise ValueError("A prepared deck needs at least one question")
        identities = [item.id for item in [*self.prompts, *self.cards]]
        if len(identities) != len(set(identities)) or any(not p.text.strip() for p in [*self.prompts, *self.cards]):
            raise ValueError("Practice prompts need distinct IDs and nonempty text")
        if any(card.available_from > len(self.prompts) for card in self.cards):
            raise ValueError("A clarification refers to a question outside this deck")
        return self


def load_decks(path=None, *, errors=None):
    source = Path(path) if path else Path(__file__).with_name("practice_decks.json")
    if source.stat().st_size > 1_000_000:
        raise ValueError("Practice decks exceed the local size limit")
    decks = [PracticeDeck.model_validate(item) for item in json.loads(source.read_text())]
    if not decks or len({deck.id for deck in decks}) != len(decks):
        raise ValueError("Practice decks need distinct IDs")
    if path is None:
        seen = {deck.id for deck in decks}
        for local in sorted((app_directory() / "practice-decks").glob("*.json")):
            try:
                if local.is_symlink():
                    raise ValueError("Practice decks must be ordinary files")
                for deck in load_decks(local):
                    if deck.id in seen:
                        raise ValueError("Duplicate practice deck ID")
                    if deck.setup and deck.setup.context_hash:
                        from otsc.telemetry import digest
                        if digest(deck.setup.goal) != deck.setup.context_hash:
                            raise ValueError("Practice context differs from its recorded setup")
                    decks.append(deck)
                    seen.add(deck.id)
            except (OSError, ValueError) as error:
                if errors is not None:
                    errors.append(f"{local.name}: {error}")
    return decks


class PracticeDelivery(Record):
    id: str
    question_id: str
    prompt_id: str
    kind: Literal["question", "clarification", "review", "closing"]
    text: str
    clicked_at: float
    at: float


class PracticeState(Record):
    run_id: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[0-9a-f]{32}$")
    deck: PracticeDeck
    cursor: int = Field(default=0, ge=0)
    active: bool = True
    started_at: float = Field(default_factory=time.time)
    finished_at: float | None = None
    deliveries: list[PracticeDelivery] = Field(default_factory=list, max_length=1000)
    session_ids: list[str] = Field(default_factory=list, max_length=100)
    panel: WindowPlacement | None = None
    candidate_replies: dict[str, dict[str, str]] = Field(default_factory=dict)
    interview_pause_seconds: float = Field(default=0, ge=0)

    @model_validator(mode="after")
    def valid_cursor(self):
        questions = [item.prompt_id for item in self.deliveries if item.kind == "question"]
        if len(questions) != self.cursor or len(set(questions)) != len(questions):
            raise ValueError("Practice cursor does not match its delivered questions")
        if not self.deck.interviewer and questions != [item.id for item in self.deck.prompts[:self.cursor]]:
            raise ValueError("Practice cursor does not match its delivered questions")
        if any(len(s) != 32 or any(c not in "0123456789abcdef" for c in s) for s in self.session_ids):
            raise ValueError("Invalid practice session identity")
        return self

    @property
    def current(self):
        if self.deck.interviewer:
            last = next((x for x in reversed(self.deliveries) if x.kind == "question"), None)
            return PracticePrompt(id=last.prompt_id, text=last.text) if last else None
        return self.deck.prompts[self.cursor - 1] if self.cursor else None

    @property
    def next_prompt(self):
        return self.deck.prompts[self.cursor] if self.active and self.cursor < len(self.deck.prompts) else None

    def interviewer_dialogue(self):
        dialogue = []
        for item in self.deliveries:
            if item.kind == "closing":
                continue
            dialogue.append({"speaker": "interviewer", "text": item.text})
            replies = self.candidate_replies.get(item.id, {})
            if replies:
                dialogue.append({"speaker": "candidate", "text": "\n".join(replies.values())})
        return dialogue

    def generate_question(self, provider, token, progress, *, elapsed_seconds):
        return next_interviewer_turn(self.deck.interviewer, self.interviewer_dialogue(), run_id=self.run_id,
                                     elapsed_seconds=elapsed_seconds, provider=provider, token=token, progress=progress)

    def hear_candidate(self, observation):
        if (self.active and self.deck.interviewer and observation.speaker == "primary_user"
                and observation.kind in {"speech", "note"} and observation.text.strip()):
            preceding = next((d for d in reversed(self.deliveries) if d.at <= observation.at), None)
            if preceding:
                self.candidate_replies.setdefault(preceding.id, {})[observation.id] = observation.text

    def available_cards(self):
        return [card for card in self.deck.cards if card.available_from <= self.cursor]

    def sent_card(self, card_id):
        return next((d for d in reversed(self.deliveries) if d.prompt_id == card_id and d.kind != "question"), None)

    def prepare(self, kind, *, card_id="", clicked_at=None):
        if not self.active:
            raise ValueError("Start a practice session first")
        question_id = self.current.id if self.current else "setup"
        if kind == "question" and self.deck.interviewer:
            question_id = f"turn-{self.cursor + 1}"
            prompt_id, text = question_id, ""
        elif kind == "question":
            prompt = self.next_prompt
            if prompt is None:
                raise ValueError("All questions have been sent. Finish when ready.")
            question_id = prompt.id
            prompt_id, text = prompt.id, prompt.text
        elif kind == "closing":
            prompt_id, text = "closing", self.deck.closing
        else:
            prompt = next((card for card in self.available_cards() if card.id == card_id), None)
            if prompt is None or prompt.kind != kind:
                raise ValueError("That clarification is not available for this question")
            if self.sent_card(card_id):
                raise ValueError("That card has already been sent")
            prompt_id, text = prompt.id, prompt.text
        return PracticeDelivery(id=f"practice-{self.run_id}-{len(self.deliveries) + 1}",
                                question_id=question_id, prompt_id=prompt_id, kind=kind, text=text,
                                clicked_at=time.time() if clicked_at is None else clicked_at, at=0)

    def commit(self, pending, at):
        if pending.id != f"practice-{self.run_id}-{len(self.deliveries) + 1}" or not self.active:
            raise ValueError("This practice prompt has already been handled")
        if pending.kind == "question":
            expected = self.prepare("question").prompt_id
            if pending.prompt_id != expected or not pending.text.strip():
                raise ValueError("The practice question changed before delivery")
        delivered = pending.model_copy(update={"at": at})
        self.deliveries.append(delivered)
        if delivered.kind == "question":
            self.cursor += 1
        elif delivered.kind == "closing":
            self.active, self.finished_at = False, at
        return delivered

    def question_at(self, at):
        questions = [d for d in self.deliveries if d.kind == "question" and d.at <= at]
        return questions[-1].question_id if questions else "setup"

    def question_for_snapshot(self, snapshot):
        ids = {o.id for o in snapshot.observations}
        present = [d for d in self.deliveries if d.id in ids]
        return present[-1].question_id if present else self.question_at(snapshot.as_of)


class PracticeLog:
    """Keep a bounded local fallback; persistent records use SessionArchive."""

    def __init__(self, state, sink=None, *, max_bytes=16_000_000):
        self.state, self.sink = state, sink
        self.records = deque()
        self.bytes = 0
        self.max_bytes = max_bytes
        self.omitted = 0
        self.requests = {}
        self.request_lanes = set()
        self.first_readable = set()
        self.first_presented = set()
        self.error = ""

    def record(self, event, value, *, question_id=None, at=None, persist=True):
        row = {"id": uuid4().hex, "run_id": self.state.run_id, "event": event,
               "at": time.time() if at is None else at,
               "question_id": question_id or (self.state.current.id if self.state.current else "setup"),
               "data": value}
        size = len(json.dumps(row, ensure_ascii=True).encode())
        if size <= self.max_bytes:
            while self.records and (self.bytes + size > self.max_bytes or len(self.records) >= 3000):
                _, removed = self.records.popleft()
                self.bytes -= removed
                self.omitted += 1
            self.records.append((row, size))
            self.bytes += size
        else:
            self.omitted += 1
        if persist and self.sink:
            try:
                self.sink(row)
            except Exception as error:
                self.error = type(error).__name__
        return row

    def observation(self, observation):
        if self.state.deliveries and self.state.active:
            self.state.hear_candidate(observation)
            self.record("observation", observation.model_dump(mode="json", exclude={"image_path"}),
                        question_id=self.state.question_at(observation.at), at=observation.at, persist=False)

    def output(self, output):
        if self.state.deliveries:
            request_id = output.id.split(":")[0]
            self.record("output", output.model_dump(mode="json"),
                        question_id=self.requests.get(request_id, self.state.question_at(output.at)), persist=False)

    def model_event(self, event, *, current):
        job = event.get("job")
        if job is None or job.snapshot.session_id not in self.state.session_ids:
            return
        question = self.requests.get(job.request_id) or self.state.question_for_snapshot(job.snapshot)
        if question == "setup":
            return
        self.requests[job.request_id] = question
        base = {"request_id": job.request_id, "lane": job.lane, "current": current}
        key = job.request_id, job.lane
        if key not in self.request_lanes:
            self.request_lanes.add(key)
            self.record("request", {**base, "source_ids": [o.id for o in job.snapshot.observations]},
                        question_id=question, at=time.time() - max(0, time.monotonic() - job.started))
        if event["type"] == "progress" and current:
            if key in self.first_readable:
                return
            message = event.get("message", "")
            try:
                text = (message[13:] if message.startswith("Reply draft: ") else
                        json.loads(message[12:]).get("content", "") if message.startswith("Work draft: ") else "")
            except (ValueError, AttributeError):
                return
            if key not in self.first_readable and isinstance(text, str) and text.strip() != "null" and any(c.isalnum() for c in text):
                self.first_readable.add(key)
                self.record("first_readable", base, question_id=question)
        elif event["type"] in {"result", "unchanged", "error", "cancelled"}:
            response = event.get("response")
            if (event["type"] == "result" and current and not event.get("duplicate") and job.lane in {"quick", "deep"}
                    and key not in self.first_readable and response):
                content = [r.text for r in response.conversation] + [a.content for a in response.artifacts if not a.id.startswith("_")]
                if any(any(c.isalnum() for c in value) for value in content):
                    self.first_readable.add(key)
                    self.record("first_readable", base, question_id=question)
            self.record("model_result", {**base, "outcome": event["type"], "elapsed": event.get("elapsed"),
                                         "reason": event.get("reason", event.get("message", "")),
                                         "duplicate": bool(event.get("duplicate"))}, question_id=question)

    def rows(self):
        return [row for row, _ in self.records]


def practice_directory(state):
    return app_directory() / "practice" / state.run_id
