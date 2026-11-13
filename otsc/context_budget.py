"""Size retained model turns before dispatch, including fresh checkpoints.

Provider input usage includes cached input. For text that has not been metered,
UTF-8 bytes are a conservative token allowance and require no network tokenizer.
"""

import copy
import json

MAX_CONTEXT_TOKENS = 270_000
PROVIDER_HEADROOM = 16_384
TURN_ENVELOPE = 128


def byte_tokens(text):
    return len(text.encode("utf-8"))


def json_text(value):
    return json.dumps(value, ensure_ascii=False)


def excerpt(text, limit):
    """Bound a UTF-8 excerpt including its visible omission marker."""
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    marker = "\n[... incomplete excerpt ...]\n"
    half = max(0, (limit - len(marker)) // 2)
    if not half:
        return ""
    return raw[:half].decode("utf-8", "ignore") + marker + raw[-half:].decode("utf-8", "ignore")


def input_limit(choice, model_window):
    window = min(MAX_CONTEXT_TOKENS, model_window or MAX_CONTEXT_TOKENS)
    return window - choice.max_tokens - min(PROVIDER_HEADROOM, window // 8)


def snapshot_message(data, ids):
    return json_text({"request_kind": "assist", "kind": "snapshot", "state": data, "current_source_ids": ids})


def fit_reference(reference, limit):
    if byte_tokens(reference) <= limit:
        return reference
    ref = json.loads(reference)
    goal = ref.pop("goal", "")
    ref["goal_incomplete"] = True
    ref["goal"] = ""
    available = limit - byte_tokens(json_text(ref))
    if available > 128:
        # Retain as much of the reference as fits, including escaped and multibyte text.
        low, high = 0, available
        while low < high:
            mid = (low + high + 1) // 2
            ref["goal"] = excerpt(goal, mid)
            if byte_tokens(json_text(ref)) <= limit:
                low = mid
            else:
                high = mid - 1
        ref["goal"] = excerpt(goal, low)
    result = json_text(ref)
    if byte_tokens(result) > limit:
        raise ValueError("The fixed reference contract exceeds the model's input budget.")
    return result


def fit_checkpoint(data, source_ids, limit):
    """Keep ordinary snapshots exact. For oversized ones keep newest evidence and disclose omissions."""
    current = snapshot_message(data, source_ids)
    if byte_tokens(current) <= limit:
        return data, source_ids, current
    data = copy.deepcopy(data)
    context = data["context"]
    observations = context.get("observations", [])
    original_ids = {r["id"] for r in observations}
    # IDs belonging to task observations extracted into the immutable reference.
    reference_ids = [i for i in source_ids if i not in original_ids]
    context["observations"] = []
    recent = context.get("recent_window", {})
    recent_ids = set(recent.get("observation_ids", []))
    new_ids = context.get("new_source_ids", [])
    focus_id = context.get("latest_conversation_turn_id")
    if recent:
        recent["observation_ids"] = []
        recent["previously_omitted_count"] = len(recent.pop("omitted_ids_due_to_size_limit", []))
    omitted = {"observations": len(observations), "fields": []}
    context["budget_omissions"] = omitted

    def build(rows):
        keep = {r["id"] for r in rows}
        ids = [i for i in source_ids if i in keep or i in ref_set]
        context["observations"] = rows
        if new_ids:
            context["new_source_ids"] = [i for i in new_ids if i in keep or i in ref_set]
        if focus_id:
            if focus_id in keep:
                context["latest_conversation_turn_id"] = focus_id
            else:
                context.pop("latest_conversation_turn_id", None)
        if recent:
            recent["observation_ids"] = [r["id"] for r in rows if r["id"] in recent_ids]
        omitted["observations"] = len(observations) - len(rows)
        return ids, snapshot_message(data, ids)

    ref_set = set(reference_ids)
    # Reserve room for at least the newest evidence when the rest of the state alone is very large.
    reserve = min(limit // 4, 32_000, byte_tokens(json_text(observations[-1:])))
    for key in ("inspection_results", "previous_answer", "observed_workspace", "verified_local_files",
                "accumulated_context", "previous_visual", "previous_quick_reply", "previous_artifacts", "task_plan"):
        if byte_tokens(build([])[1]) <= limit - reserve:
            break
        value = context.get(key)
        if not value:
            continue
        if key == "verified_local_files":
            # A file is either present in full or omitted. Never pass an excerpt as a verified file.
            for path in sorted(value, key=lambda p: len(value[p]), reverse=True):
                del value[path]
                omitted["verified_files"] = omitted.get("verified_files", 0) + 1
                if len(omitted.setdefault("verified_file_paths", [])) < 16:
                    omitted["verified_file_paths"].append(path[:200])
                if byte_tokens(build([])[1]) <= limit - reserve:
                    break
        elif key == "accumulated_context" and isinstance(value, list):
            ranked = sorted(value, key=lambda r: r.get("kind") in {"task", "requirement", "decision", "question"})
            for record in ranked:
                value.remove(record)
                omitted["memory_items"] = omitted.get("memory_items", 0) + 1
                if byte_tokens(build([])[1]) <= limit - reserve:
                    break
        else:
            del context[key]
            omitted["fields"].append(key)
            if key == "previous_artifacts":
                context.pop("previous_visual_ids", None)
    if byte_tokens(build([])[1]) > limit - reserve:
        # Unusually large non-observation state. Preserve authority and task focus as labelled excerpts.
        focus = {k: context[k] for k in ("user_constraints", "user_decisions", "unresolved_questions") if context.get(k)}
        data = {"context": {"observations": [], "budget_omissions": omitted,
                            "task_details_excerpt": excerpt(json_text(focus), max(0, limit // 8))}}
        context = data["context"]
        recent = {}
        omitted["other_state_incomplete"] = True
    if byte_tokens(build([])[1]) > limit:
        raise ValueError("The fixed model request leaves no space for task evidence.")

    # Prefer the latest source from each channel, then the remaining recent and retained sources.
    last = {}
    for index, record in enumerate(observations):
        last[record.get("channel")] = index
    new_set = set(new_ids)
    priority = sorted(range(len(observations)), key=lambda i: (
        observations[i]["id"] in new_set, observations[i]["id"] == focus_id,
        i in last.values(), observations[i]["id"] in recent_ids, i), reverse=True)

    def selected(count):
        return [observations[i] for i in sorted(priority[:count])]

    low, high = 0, len(priority)
    while low < high:
        n = (low + high + 1) // 2
        if byte_tokens(build(selected(n))[1]) <= limit:
            low = n
        else:
            high = n - 1
    rows = selected(low)
    if not rows and observations:
        source = observations[priority[0]]
        newest = dict(source)
        # Excerpted code must not carry a complete source mapping.
        newest.pop("reading", None)
        newest["incomplete"] = True
        newest["text"] = ""
        room = limit - byte_tokens(build([newest])[1])
        if room >= 128:
            newest["text"] = excerpt(source["text"], room // 6)
            rows = [newest]
    ids, current = build(rows)
    if byte_tokens(current) > limit:
        raise ValueError("The compacted task exceeds the input budget.")
    return data, ids, current
