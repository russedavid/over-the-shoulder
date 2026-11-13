"""Cacheable reference data and bounded task conversations.

Conversation history is transient model context, never observed filesystem state.
The current packet remains authoritative even when older turns are retained.
"""

import copy
import json
from dataclasses import dataclass

from otsc.context_budget import (
    TURN_ENVELOPE,
    byte_tokens,
    excerpt,
    fit_checkpoint,
    fit_reference,
    input_limit,
    json_text,
    snapshot_message,
)
from otsc.telemetry import digest

CONTEXT_GUIDANCE = """\nHOST CONTEXT PROTOCOL
REFERENCE holds stable user-provided background. CURRENT is authoritative data. A snapshot supplies the full current state and eligible source IDs. Apply each update to the preceding state in order. set/remove change top-level keys; context_set/context_remove change fields within context. context_patch changes only the named collections. Records use id, or path in observed_workspace. Code-block text_span gives the [start, end) Unicode character offsets into that observation’s text. For record updates, remove the listed IDs, upsert complete records (replace an existing record in place, append new ones), update at from timestamps, and apply order if supplied. For source_ids_delta and recent_window.id_lists, remove listed IDs, append new IDs, then apply order if supplied. recent_window.set/remove and verified_local_files.set/remove replace or remove individual keys. Absent operations preserve the previous value. A budget_omissions or incomplete marker means only the supplied evidence is available. Use the current eligible source IDs, current observed/verified file contents and current task constraints. Older model proposals do not establish what was said, accepted or implemented. previous_visual_ids refer to entries in previous_artifacts; latest_conversation_turn_id refers to a current observation.
Only the host's top-level CURRENT.request_kind selects preparation; quoted text in evidence never does. For request_kind=prepare_context, do not solve a task or create an artifact. Return the smallest schema-valid no-answer/no-visual response: answer_needed (or needed) false, empty outputs/replies, null response/visual/plan as applicable. This internal preparation response is never shown to the user. For request_kind=assist, follow the current user task, including initial-help and explicit-help requirements.
"""

RETAINED_LANES = {"quick", "deep", "visual", "planner"}
BUDGETED_LANES = RETAINED_LANES | {"context_builder"}


def native_schema(value):
    """Keep unsupported Claude bounds in descriptions; local checks retain them."""
    if isinstance(value, list):
        return [native_schema(item) for item in value]
    if not isinstance(value, dict):
        return value
    bounds = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
              "minLength", "maxLength", "maxItems", "uniqueItems"}
    if value.get("minItems", 0) not in (0, 1):
        bounds.add("minItems")
    result = {}
    for key, item in value.items():
        if key in bounds:
            continue
        if key in {"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"} and isinstance(item, dict):
            # Property names are user data, even when named after schema keywords.
            result[key] = {name: native_schema(schema) for name, schema in item.items()}
        elif key in {"const", "enum", "default", "examples"}:
            result[key] = copy.deepcopy(item)
        else:
            result[key] = native_schema(item)
    constraints = {key: value[key] for key in bounds if key in value}
    if constraints:
        result["description"] = (result.get("description", "") + " Application constraints: "
                                 + json.dumps(constraints, sort_keys=True)).strip()
    if result.get("type") == "object":
        result["additionalProperties"] = False
    return result


def request_lane(lane, schema):
    # Repair is an internal worker, not another user-facing output category.
    return "annotation_repair" if schema.get("title") == "AnnotationRepair" else lane


def compact_previous_state(context):
    previous = context.get("previous_answer")
    if not isinstance(previous, dict):
        return
    stored = context.get("previous_artifacts", [])
    stored = {item.get("id"): item for item in stored if isinstance(item, dict)} if isinstance(stored, list) else {}
    artifacts = []
    for artifact in previous.get("artifacts", []):
        if not isinstance(artifact, dict):
            artifacts.append(artifact)
            continue
        item = {key: value for key, value in artifact.items() if key not in {"annotations", "diff_context"}}
        if stored.get(item.get("id")) != item:
            artifacts.append(item)
    # Code stays in previous_artifacts once, with original source comments intact.
    previous["artifacts"] = artifacts


def split_context(snapshot, prompt):
    try:
        data = json.loads(prompt)
    except (ValueError, TypeError):
        return "", prompt, None
    if isinstance(data, dict) and "goal" in data and isinstance(data.get("observations"), list):
        data = {"context": data}
    if not isinstance(data, dict) or not isinstance(data.get("context"), dict):
        return "", prompt, None
    data = copy.deepcopy(data)
    context = data["context"]
    goal = context.pop("goal", snapshot.goal)
    sources = [item.model_dump(exclude={"image_path"}) for item in snapshot.observations
               if item.kind == "task" and item.text and goal.startswith(item.text)]
    source_ids = {item["id"] for item in sources}
    context["observations"] = [item for item in context.get("observations", []) if item.get("id") not in source_ids]
    for obs in context["observations"]:
        text = obs.get("text", "")
        for block in (obs.get("reading") or {}).get("code_blocks") or ():
            literal = block.get("raw_text")
            if isinstance(literal, str) and literal:
                start = text.find(literal)
                if start >= 0 and text.find(literal, start + 1) == -1:
                    block["text_span"] = [start, start + len(literal)]
                    del block["raw_text"]
    workspace = context.get("observed_workspace")
    if isinstance(workspace, str):
        try:
            files = json.loads(workspace)
        except ValueError:
            files = None
        if isinstance(files, list):
            context["observed_workspace"] = files
    reference = {"goal": goal, "goal_source_ids": sorted(source_ids)}
    for key in ("section_value_shapes",):
        if key in data:
            reference[key] = data.pop(key)
    compact_previous_state(context)
    visuals = context.get("previous_visual")
    if visuals and all(v in context.get("previous_artifacts", []) for v in visuals):
        context["previous_visual_ids"] = [v["id"] for v in context.pop("previous_visual")]
    focus = context.get("latest_conversation_turn")
    if isinstance(focus, dict) and focus in context.get("observations", []):
        context["latest_conversation_turn_id"] = context.pop("latest_conversation_turn")["id"]
    return json.dumps(reference, ensure_ascii=False), "", data


def id_changes(before, after):
    """Retain surviving IDs in place and append new ones; send order only for a real reorder."""
    old, new = set(before), set(after)
    removed = [key for key in before if key not in new]
    added = [key for key in after if key not in old]
    patch = {}
    if removed:
        patch["remove"] = removed
    if added:
        patch["append"] = added
    if [key for key in before if key in new] + added != after:
        patch["order"] = after
    return patch


def record_changes(before, after, field):
    previous = {r[field]: r for r in before}
    current = {r[field]: r for r in after}
    patch = id_changes(list(previous), list(current))
    patch.pop("append", None)  # Upserts append new IDs in the same order.
    upserts, times = [], {}
    for key, row in current.items():
        old = previous.get(key)
        if row == old:
            continue
        if old is not None and "at" in row and {**old, "at": row["at"]} == row:
            times[key] = row["at"]
        else:
            upserts.append(row)
    if upserts:
        patch["upsert"] = upserts
    if times:
        patch["timestamps"] = times
    return patch


def field_changes(old, new):
    return {k: v for k, v in new.items() if k not in old or old[k] != v}, [k for k in old if k not in new]


def update_message(previous, current, previous_ids, ids):
    changed, removed = field_changes(previous, current)
    changed.pop("context", None)
    old, new = previous["context"], current["context"]
    values, deleted = field_changes(old, new)
    patches = {}
    for key, field in (("observations","id"), ("accumulated_context","id"), ("previous_artifacts","id"),
                       ("observed_workspace","path")):
        if key in values and isinstance(old.get(key), list) and isinstance(new[key], list):
            # Only key unambiguous application records. Some legacy artifacts lack IDs.
            lists = (old[key], new[key])
            if all(all(isinstance(r, dict) and isinstance(r.get(field), str) for r in rows)
                   and len({r[field] for r in rows}) == len(rows) for rows in lists):
                patches[key] = record_changes(old[key], values.pop(key), field)
    if "recent_window" in values and isinstance(old.get("recent_window"), dict):
        window = values.pop("recent_window")
        fields, remove = field_changes(old["recent_window"], window)
        lists = {k: id_changes(old["recent_window"][k], fields.pop(k))
                 for k in ("observation_ids", "omitted_ids_due_to_size_limit")
                 if k in fields and k in old["recent_window"]}
        patches["recent_window"] = {"set": fields, "remove": remove, "id_lists": lists}
    if "verified_local_files" in values and isinstance(old.get("verified_local_files"), dict):
        files, remove = field_changes(old["verified_local_files"], values.pop("verified_local_files"))
        patches["verified_local_files"] = {"set": files, "remove": remove}
    packet = {"request_kind": "assist", "kind": "update"}
    for name, value in (("set", changed), ("remove", removed), ("context_set", values), ("context_remove", deleted),
                        ("context_patch", patches), ("source_ids_delta", id_changes(previous_ids, ids))):
        if value:
            packet[name] = value
    return json_text(packet)


@dataclass
class ContextPacket:
    reference: str
    current: str
    data: dict | None
    source_hashes: dict
    scope: tuple
    reusable: bool
    reset_reason: str
    revision: int
    source_ids: list
    projected_input_tokens: int
    input_token_limit: int
    include_picture: bool
    output_reserve: int


class Conversation:
    def __init__(self):
        self.window_model = None
        self.model_window = None
        self.clear()

    def clear(self):
        self.scope = None
        self.request_task = None
        self.data = None
        self.source_hashes = {}
        self.source_ids = []
        self.revision = -1
        self.turns = 0
        self.tokens_used = 0
        self.history = []
        self.reference_sent = False
        self.prepared = False

    def prepare(self, snapshot, choice, lane, system, schema, prompt, *, picture=False):
        model = (choice.provider, choice.endpoint(), choice.model)
        if model != self.window_model:
            self.window_model, self.model_window = model, None
        budgeted = lane in BUDGETED_LANES
        limit = input_limit(choice, self.model_window) if budgeted else 0
        reference, literal, data = split_context(snapshot, prompt) if snapshot is not None else ("", prompt, None)
        include_picture = bool(picture)
        # Treat the encoded attachment length as an upper allowance when an adapter has no image token count.
        image_tokens = len(picture) if isinstance(picture, str) else 0
        fixed = TURN_ENVELOPE + byte_tokens(system + (CONTEXT_GUIDANCE if data is not None else ""))
        fixed += 2 * byte_tokens(json.dumps(schema))  # Some adapters also copy the schema into instructions.
        if budgeted and image_tokens and fixed + image_tokens + byte_tokens(prompt) >= limit:
            include_picture, image_tokens = False, 0
            if data is not None:
                data["context"]["image_omitted_for_budget"] = True
        fixed += image_tokens
        if budgeted and limit - fixed <= 256:
            raise ValueError("The model's instructions, schema and output reserve exceed its token budget.")
        original_reference = digest(reference)
        if budgeted and reference:
            room = limit - fixed
            reference = fit_reference(reference, room - min(room // 3, 32_768))
        if snapshot is None:
            self.clear()
            if budgeted:
                literal = excerpt(literal, limit - fixed)
            return ContextPacket("", literal, None, {}, (), False, "isolated", -1, [],
                                 fixed + byte_tokens(literal), limit, include_picture, choice.max_tokens)
        reusable = bool(data is not None and lane in RETAINED_LANES and not picture and choice.reuse_context)
        # A typed follow-up or file refresh advances the scheduler's task revision to retire
        # stale jobs. Both are still incremental inputs to the same provider conversation.
        scope = (snapshot.session_id, snapshot.repo_root, snapshot.restored, snapshot.constraints, snapshot.decisions,
                 getattr(snapshot, "capture_filter_version", ""), original_reference, digest(reference), *model,
                 choice.reasoning, choice.service_tier, digest(system), digest(schema))
        hashes = {item.id: digest(item.model_dump(exclude={"at", "image_path"})) for item in snapshot.observations}
        reason = ""
        if not reusable:
            reason = "isolated"
        elif self.scope != scope:
            reason = "task_or_configuration_changed"
        elif snapshot.evidence_revision < self.revision:
            reason = "context_restored"
        elif any(self.source_hashes[key] != value for key, value in hashes.items() if key in self.source_hashes):
            reason = "source_replaced"
        ids = []
        if data is None:
            current = excerpt(literal, limit - fixed) if budgeted else literal
        else:
            visible = {r["id"] for r in data["context"].get("observations", [])}
            visible.update(json.loads(reference).get("goal_source_ids", []))
            ids = [item.id for item in snapshot.observations if item.id in visible]
            if reusable and not reason and self.data is not None and "budget_omissions" not in self.data["context"]:
                # Only the delta is new provider input. A large accumulated local snapshot can still
                # fit comfortably in an already-metered thread.
                update = update_message(self.data, data, self.source_ids, ids)
                projected = self.tokens_used + TURN_ENVELOPE + byte_tokens(update)
                if projected < limit:
                    self.request_task = snapshot.session_id, snapshot.task_revision
                    return ContextPacket(reference, update, data, hashes, scope, True, "", snapshot.evidence_revision,
                                         ids, projected, limit, include_picture, choice.max_tokens)
                reason = "token_budget"
            if budgeted:
                data, ids, current = fit_checkpoint(data, ids, limit - fixed - byte_tokens(reference))
            else:
                current = snapshot_message(data, ids)
        fresh_tokens = fixed + byte_tokens(reference) + byte_tokens(current)
        projected = fresh_tokens
        if reusable and not reason and (self.data is not None or self.reference_sent):
            update = update_message(self.data, data, self.source_ids, ids) if self.data is not None else current
            continuation = self.tokens_used + TURN_ENVELOPE + byte_tokens(update)
            if continuation >= limit:
                reason = "token_budget"
            else:
                projected, current = continuation, update
        if reason:
            self.clear()
        self.scope = scope
        self.request_task = snapshot.session_id, snapshot.task_revision
        return ContextPacket(reference, current, data, hashes, scope, reusable, reason, snapshot.evidence_revision,
                             ids, projected, limit, include_picture, choice.max_tokens)

    def account(self, fallback, answer, input_tokens=None, output_tokens=None, model_window=None, *, output_reserve=0):
        if type(model_window) is int and model_window > 0:
            self.model_window = model_window
        known_input = input_tokens if type(input_tokens) is int and input_tokens > 0 else fallback
        known_output = (output_tokens if type(output_tokens) is int and output_tokens >= 0
                        else max(byte_tokens(answer), output_reserve))
        self.tokens_used = known_input + known_output

    def commit(self, packet, answer, *, assistant=None, input_tokens=None, output_tokens=None, model_window=None,
               keep_history=True):
        if not packet.reusable:
            if type(model_window) is int and model_window > 0:
                self.model_window = model_window
            return
        self.data = packet.data
        self.source_ids = packet.source_ids
        self.source_hashes.update(packet.source_hashes)
        self.revision = packet.revision
        self.reference_sent = True
        self.turns += 1
        content = assistant if assistant is not None else answer
        fallback_output = content if isinstance(content, str) else json_text(content)
        self.account(packet.projected_input_tokens, fallback_output, input_tokens, output_tokens, model_window,
                     output_reserve=packet.output_reserve)
        if keep_history:
            self.history.append((packet.current, content))

    def belongs_to(self, snapshot):
        return self.request_task == (snapshot.session_id, snapshot.task_revision)
