"""A private role-play partner for practice sessions. Only its spoken turn enters task context."""

import json

from pydantic import Field

from otsc.context import Snapshot
from otsc.models import Record


class InterviewBrief(Record):
    situation: str = Field(min_length=1, max_length=5000)
    facts: list[str] = Field(default_factory=list, max_length=80)
    interests: list[str] = Field(default_factory=list, max_length=40)
    duration_minutes: int = Field(default=60, ge=1, le=240)
    technical_drill: bool = False
    production_focus: list[str] = Field(default_factory=list, max_length=12, exclude_if=lambda value: not value)


SYSTEM = """You role-play the stakeholder described in a private scenario brief.
Speak one natural turn directly to the participant. You see only the conversation that actually took place.
On your opening turn use only the public situation. Introduce it in your own words and invite the participant to begin.
On every later turn respond directly to what the participant actually said. Answer their outstanding question first using supplied facts where available; if a fact or preference is unknown, say so rather than inventing commitments.
Keep turns concise, realistic, and focused on one follow-up or trade-off at a time. Skip routine praise or restatements, and never reveal the private brief or imply the participant said something they did not.
Return only the spoken words in the utterance field."""

SCHEMA = {"type": "object", "additionalProperties": False, "required": ["utterance"],
          "properties": {"utterance": {"type": "string"}}}


def next_interviewer_turn(brief, dialogue, *, run_id, elapsed_seconds, provider, token, progress):
    if dialogue and dialogue[-1]["speaker"] != "candidate":
        raise ValueError("Speak or type your answer as You, then press Next question.")
    packet = {"elapsed_minutes": round(elapsed_seconds / 60, 1), "dialogue": dialogue}
    if dialogue:
        packet["private_case"] = brief.model_dump()
    else:
        packet.update(public_situation=brief.situation, technical_drill=brief.technical_drill)
    prompt = json.dumps(packet, ensure_ascii=False)
    # Isolate this call from user goals, files, images, assistant output and answer threads.
    snapshot = Snapshot(run_id, 0, "", (), "", "", "", "")
    result = provider.generate_json(snapshot, "interviewer", token, progress, schema=SCHEMA, system=SYSTEM, prompt=prompt)
    utterance = result.get("utterance") if isinstance(result, dict) else None
    if not isinstance(utterance, str) or not utterance.strip() or len(utterance) > 9000:
        raise ValueError("No usable turn was returned. Press Next question to retry.")
    return utterance.strip()
