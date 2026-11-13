"""Independent Jev judgments for pre-dispatch Say and Work routing."""

from difflib import unified_diff

from otsc.capture_filter import event_fields, text_parts

LOW = 0.30
HIGH = 0.70
QUESTIONS = {
    "reply_expected": "Does the incoming material give the primary user a conversational turn that calls for a reply?",
    "asked_for_wording": "Does the primary user explicitly ask for words to say in this capture?",
    "spoken_repeat": "Does the incoming speaker explicitly request another telling of an earlier answer?",
    "answered_aloud": "Has the primary user already answered this particular request aloud?",
    "say_covers": "Does the displayed spoken suggestion already answer the conversational need raised by the incoming material?",
    "work_requested": "Does the incoming material request a concrete working deliverable?",
    "requirement_changed": "Does the incoming capture change a requirement of the current task?",
    "error_revealed": "Does the incoming capture reveal a specific error in the current work?",
    "assumption_challenged": "Does the current speaker question a technical assumption in the discussion?",
    "focus_changed": "Does the primary user move to a different task in the incoming capture?",
    "work_repeat": "Does the incoming speaker explicitly request a new version of previously supplied work?",
    "work_covers": "Does the displayed working answer already address the specific issue or change raised by the incoming material?",
}
ROUTING_KEYS = frozenset(QUESTIONS)


def atomic_packet(batch):
    """Keep screening state and questions intact; comparison data belongs to individual routing questions."""
    state = dict(batch["state"])
    context = state.pop("answer_routing")
    prior = context["last_displayed"]
    speaker = context["incoming_speaker"]
    history = context["preceding_speech"]
    # Current units are already in the common state. Keep chronology and source explicit.
    dialogue = {"incoming_speaker": speaker, "earlier_utterances": history}
    before = context["preceding_screen"]
    exact_screen = False
    changes = {}
    if state["channel"] == "screen" and before is not None:
        event = {"type": "capture_done", "screen": (before["visible_text"], ""), "reading": before.get("reading")}
        old = [part for value in event_fields(event).values() for part in text_parts(value)]
        new = [unit["text"] for unit in state["units"]]
        if not state.get("neighboring_passages"):
            exact_screen = old == new
        diff = list(unified_diff("\n".join(old).splitlines(), "\n".join(new).splitlines(), n=2, lineterm=""))
        # An oversized diff is evaluated by the ordinary answer workers instead of losing middle edits.
        changes = {"screen_diff": "\n".join(diff)}
    oversized = len(changes.get("screen_diff", "")) > 12000
    if oversized:
        changes = {}
    work = {"displayed_work": prior["work"]}
    supports = {
        "reply_expected": dialogue,
        "asked_for_wording": {"incoming_speaker": speaker},
        "spoken_repeat": dialogue,
        "answered_aloud": dialogue,
        "say_covers": {**dialogue, "displayed_say": prior["say"]},
        "work_requested": dialogue,
        "requirement_changed": {**dialogue, **changes},
        "error_revealed": {**changes, **work},
        "assumption_challenged": dialogue,
        "focus_changed": dialogue,
        "work_repeat": dialogue,
        "work_covers": {**work, **changes, **dialogue},
    }
    questions = {k: v for k, v in batch["questions"].items() if k not in {"need_say", "need_work"}}
    for k, question in QUESTIONS.items():
        questions[k] = {"type": "noul", "instructions": {"question": question, **supports[k]}}
    return {"state": state, "questions": questions}, {
        "exact_screen": exact_screen,
        "oversized": oversized,
        "have_say": bool(prior["say"]),
        "have_work": bool(prior["work"]),
        "speaker": speaker,
    }


def decisions(facts, inputs, *, manual=False, edited_after_screening=False):
    """Strong yes/no and the undecided middle. Unresolved final decisions run the answer worker."""
    if manual or edited_after_screening or inputs.get("oversized") or not ROUTING_KEYS.issubset(facts):
        return {"say": "forward", "work": "forward"}
    if inputs["exact_screen"]:
        return {"say": "skip", "work": "skip"}

    # Three-valued AND/OR are min/max on no=-1, unsure=0, yes=1. Negation reverses this order.
    band = {k: 1 if v > HIGH else -1 if v < LOW else 0 for k, v in facts.items() if k in ROUTING_KEYS}
    explicit_words = band["asked_for_wording"] if inputs["speaker"] == "primary_user" else -1
    say_covered = band["say_covers"] if inputs["have_say"] else -1
    work_covered = band["work_covers"] if inputs["have_work"] else -1
    due = min(band["reply_expected"], -band["answered_aloud"], -say_covered)
    say = max(explicit_words, band["spoken_repeat"], due)
    trigger = max(
        band[k]
        for k in ("work_requested", "requirement_changed", "error_revealed", "assumption_challenged", "focus_changed")
    )
    work = max(band["work_repeat"], min(trigger, -work_covered))
    return {"say": "skip" if say < 0 else "forward", "work": "skip" if work < 0 else "forward"}
