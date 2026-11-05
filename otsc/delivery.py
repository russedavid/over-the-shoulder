"""Preserve usable assistance when output formatting or metadata is incomplete."""

import json

from otsc.models import (
    Artifact,
    Assistance,
    ConversationResponse,
    LineAnnotation,
    ObservedFile,
    normalize_optional_file_metadata,
)
from otsc.telemetry import digest, record_progress
from otsc.workspace import cached_diff_base, derive_patches, verified_from_snapshot


def source_reference(snapshot, requested=""):
    """Associate a reply with this request; this is bookkeeping, not a truth claim."""
    ids = {item.id for item in snapshot.observations}
    if isinstance(requested, str) and requested in ids:
        return requested
    latest = next((item for item in reversed(snapshot.observations) if item.kind in {"speech", "note", "task"}), None)
    return latest.id if latest else snapshot.observations[-1].id if snapshot.observations else ""


def reset_answer_output(provider):
    """A failed request must never recover another request's old response buffer."""
    visited = set()
    while provider is not None and id(provider) not in visited:
        visited.add(id(provider))
        attributes = getattr(provider, "__dict__", {})
        for name in ("last_raw_response", "last_model_response", "last_raw_text"):
            if name in attributes:
                setattr(provider, name, "" if name == "last_raw_text" else None)
        provider = attributes.get("base")


def readable_content(value):
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def recovered_envelope(raw, snapshot, lane):
    """Extract deliverable fields without displaying plans or model bookkeeping."""
    if isinstance(raw, str):
        from otsc.streaming import completed_field, content_preview, json_stream_text, string_preview
        structured = json_stream_text(raw)
        raw = structured if structured is not None else raw
        try:
            raw = json.loads(raw)
        except ValueError:
            if raw.lstrip().startswith(("{", "[")):
                spoken = string_preview(raw, ("response", "conversation", 0, "text"), limit=200000)
                outputs = []
                for index in range(12):
                    item = {"key": completed_field(raw, ("outputs", index, "key")) or f"answer-{index + 1}"}
                    for name in ("text", "data_json", "value_json"):
                        value = string_preview(raw, ("outputs", index, name), limit=200000)
                        if value:
                            item[name] = value
                    code = string_preview(raw, ("outputs", index, "code", "content"), limit=200000)
                    if code:
                        item["code"] = {"content": code, "language": completed_field(raw, ("outputs", index, "code", "language")) or ""}
                    if len(item) > 1:
                        outputs.append(item)
                raw = {"conversation": [{"text": spoken}] if spoken else [], "outputs": outputs}
                if not spoken and not outputs:
                    candidate = content_preview(structured or "")
                    if candidate:
                        raw = ({"conversation": [{"text": candidate["content"]}]} if lane == "quick" else
                               {"outputs": {candidate["key"]: {"text": candidate["content"]}}})
            else:
                raw = {"conversation": [{"text": raw}]} if lane == "quick" else {"outputs": {"answer": raw}}
        if isinstance(raw, str):
            return recovered_envelope(raw, snapshot, lane)
    if isinstance(raw, list):
        raw = {"outputs": {"answer": raw}}
    if isinstance(raw, (bool, int, float)):
        raw = {"answer": readable_content(raw)}
    if not isinstance(raw, dict):
        return None
    if isinstance(raw.get("response"), dict):
        raw = raw["response"]
    elif isinstance(raw.get("response"), str):
        raw = {"answer": raw["response"]}
    envelope = {key: raw.get(key, [] if key in {"conversation", "artifacts", "observed_files", "open_questions"} else "")
                for key in ("task", "summary", "conversation", "artifacts", "observed_files", "open_questions")}
    artifacts = envelope["artifacts"]
    if isinstance(artifacts, dict):
        artifacts = [artifacts] if "content" in artifacts else [
            {"id": str(key), **value} if isinstance(value, dict) else {"id": str(key), "content": value}
            for key, value in artifacts.items()]
    elif isinstance(artifacts, str):
        artifacts = [{"content": artifacts}]
    artifacts = list(artifacts) if isinstance(artifacts, list) else []
    outputs = raw.get("outputs", {})
    entries = list(outputs.items()) if isinstance(outputs, dict) else [
        (item.get("key", f"answer-{i + 1}") if isinstance(item, dict) else f"answer-{i + 1}", item)
        for i, item in enumerate(outputs) if item is not None
    ] if isinstance(outputs, list) else [("answer", outputs)] if isinstance(outputs, str) else []
    for key, item in entries:
        kind, language, path, content, annotations = "explanation", "", "", item, []
        if isinstance(item, dict):
            code = item.get("code")
            if isinstance(code, dict) and code.get("content") is not None:
                kind, language, path = "code", code.get("language", ""), code.get("path", "")
                content, annotations = code["content"], code.get("annotations", [])
            elif item.get("text") is not None:
                content = item["text"]
            elif item.get("data_json") is not None:
                kind, language, content = "structured", "json", item["data_json"]
            elif item.get("value_json") is not None:
                value = item["value_json"]
                try:
                    value = json.loads(value) if isinstance(value, str) else value
                except ValueError:
                    pass
                if isinstance(value, dict) and isinstance(value.get("content"), str):
                    kind, language, path = "code", value.get("language", ""), value.get("path", "")
                    content, annotations = value["content"], value.get("annotations", [])
                else:
                    content = value
            elif isinstance(item.get("content"), str):
                content, kind, language = item["content"], item.get("kind", "explanation"), item.get("language", "")
            elif isinstance(item.get("image"), dict):
                content = item["image"].get("caption") or item["image"].get("prompt", "")
            else:
                content = {name: value for name, value in item.items() if name not in {"key", "source_ids", "reason", "reasoning", "thinking", "plan", "decision"}}
        text = readable_content(content)
        if text and text not in {"{}", "[]", "null"}:
            artifacts.append({"id": str(key), "title": str(key).replace("_", " "), "kind": kind,
                              "content": text, "language": language, "path": path, "basis": "example" if kind == "code" else "discussion",
                              "source_ids": item.get("source_ids", []) if isinstance(item, dict) else [],
                              "annotations": annotations, "nodes": [], "edges": []})
    envelope["artifacts"] = artifacts
    if not artifacts and not envelope["conversation"]:
        text = next((readable_content(raw[key]) for key in ("answer", "text", "content") if raw.get(key) is not None), "")
        if text:
            if lane == "quick":
                envelope["conversation"] = [{"text": text}]
            else:
                envelope["summary"] = text
        elif not envelope["summary"]:
            reserved = {"task", "summary", "conversation", "artifacts", "observed_files", "open_questions", "outputs",
                        "source_ids", "output_sources", "answer_needed", "needed", "reason", "reasoning", "thinking", "analysis", "plan", "decision"}
            additional = {key: value for key, value in raw.items() if key not in reserved}
            if additional:
                envelope["summary"] = readable_content(additional)
    if not (envelope["artifacts"] or envelope["conversation"] or envelope["summary"] or envelope["open_questions"]):
        return None
    return envelope


def recover_response(raw, snapshot, lane, token, progress, *, reason="response_format_recovered"):
    envelope = recovered_envelope(raw, snapshot, lane)
    if envelope is None:
        return None
    response = prepare_response(envelope, snapshot, lane, token, progress)
    if not (response.summary or response.conversation or response.artifacts or response.open_questions):
        return None
    response._delivery_notes.append({"reason": reason, "message": ""})
    record_progress(progress, "delivery_adjusted", reason=reason)
    return response


def prepare_response(raw, snapshot, lane, token, progress, *, provider=None, repair_seconds=30):
    """Keep usable output; repair presentation metadata and quarantine only cache writes."""
    from otsc.models import patch_added_lines, safe_relative_path

    files = verified_from_snapshot(snapshot)
    observations = snapshot.observations
    known = {item.id for item in observations}
    fallback = source_reference(snapshot)
    token.check()
    if not isinstance(raw, dict) or "outputs" in raw or "response" in raw or not any(
            raw.get(key) for key in ("summary", "conversation", "artifacts", "open_questions", "observed_files")):
        raw = recovered_envelope(raw, snapshot, lane) or (raw if isinstance(raw, dict) else {})
    response = Assistance(task=raw.get("task") if isinstance(raw.get("task"), str) else "Current task",
                          summary=raw.get("summary") if isinstance(raw.get("summary"), str) else "",
                          conversation=[], artifacts=[], observed_files=[],
                          open_questions=[x for x in raw.get("open_questions", []) if isinstance(x, str)]
                          if isinstance(raw.get("open_questions"), list) else [])
    notes = []

    def note(reason, item):
        try:
            identity = digest(item)
        except (TypeError, ValueError):
            identity = digest(type(item).__name__)
        notes.append({"reason": reason, "item_hash": identity, "message": ""})
        record_progress(progress, "delivery_adjusted", reason=reason, result_hash=identity)

    def references(value):
        valid = list(dict.fromkeys(x for x in value if isinstance(x, str) and x in known)) if isinstance(value, list) else []
        return valid or ([fallback] if fallback else [])

    for item in raw.get("observed_files", []) if isinstance(raw.get("observed_files"), list) else []:
        try:
            observed = ObservedFile.model_validate(item)
            probe = response.model_copy(deep=True)
            probe.observed_files = [observed]
            normalize_optional_file_metadata(probe, observations, files, progress)
            probe.validate_sources(observations, files)
            response.observed_files.extend(probe.observed_files)
        except (ValueError, TypeError):
            note("file_observation_quarantined", item)

    replies = raw.get("conversation", [])
    if isinstance(replies, (str, dict)):
        replies = [replies]
    for item in replies if isinstance(replies, list) else []:
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not item["text"].strip():
            note("empty_reply_ignored", item)
            continue
        source = source_reference(snapshot, item.get("source_id"))
        if source != item.get("source_id"):
            note("reply_reference_adjusted", item)
        response.conversation.append(ConversationResponse(
            source_id=source, text=item["text"],
            action=item.get("action") if isinstance(item.get("action"), str) and item["action"] in {"answer", "acknowledge", "challenge", "clarify", "defer"} else "answer",
            artifact_effect=item.get("artifact_effect") if isinstance(item.get("artifact_effect"), str) else ""))

    seen = set()
    artifacts = raw.get("artifacts", [])
    if isinstance(artifacts, dict):
        artifacts = [artifacts] if "content" in artifacts else [
            {"id": str(key), **value} if isinstance(value, dict) else {"id": str(key), "content": value}
            for key, value in artifacts.items()]
    elif isinstance(artifacts, str):
        artifacts = [artifacts]
    for position, original in enumerate(artifacts if isinstance(artifacts, list) else []):
        item = dict(original) if isinstance(original, dict) else {"content": original} if isinstance(original, str) else {}
        if not item:
            note("empty_artifact_ignored", original)
            continue
        content = readable_content(item.get("content"))
        kind = item.get("kind", "explanation")
        if not isinstance(kind, str) or kind not in {"code", "patch", "diagram", "explanation", "checklist", "structured", "image"}:
            kind = "explanation"
        if kind in {"code", "patch"} and not isinstance(item.get("content"), str):
            if isinstance(item.get("content"), list) and all(isinstance(line, str) for line in item["content"]):
                content = "\n".join(item["content"])
            else:
                kind = "structured" if isinstance(item.get("content"), (dict, list)) else "explanation"
        if not content.strip() and kind != "diagram":
            note("empty_artifact_ignored", original)
            continue
        identity = item.get("id") if isinstance(item.get("id"), str) and item["id"].strip() else f"answer-{position + 1}"
        while identity in seen:
            identity += "-additional"
        seen.add(identity)
        path = item.get("path") if isinstance(item.get("path"), str) else ""
        if path and not safe_relative_path(path):
            path = ""
            note("artifact_path_omitted", original)
        basis = item.get("basis") if isinstance(item.get("basis"), str) and item["basis"] in {"example", "observed_fragment", "verified_file", "discussion"} else "discussion"
        if basis == "verified_file" and path not in files:
            basis = "example"
            note("unverified_proposal_preserved", original)
        source_ids = references(item.get("source_ids"))
        if source_ids != item.get("source_ids"):
            note("artifact_references_adjusted", original)
        annotations, lines = [], set()
        allowed = set(range(1, len(content.splitlines()) + 1)) if kind == "code" else patch_added_lines(content) if kind == "patch" else None
        for value in item.get("annotations", []) if isinstance(item.get("annotations"), list) else []:
            try:
                annotation = LineAnnotation.model_validate(value)
                if annotation.line in lines or allowed is not None and annotation.line not in allowed:
                    raise ValueError("Misaligned annotation")
                annotations.append(annotation)
                lines.add(annotation.line)
            except (ValueError, TypeError):
                note("annotation_omitted", value)
        if kind == "code" and any(i not in lines and line.strip() for i, line in enumerate(content.splitlines(), 1)):
            note("annotations_incomplete", {"artifact_id": identity})
        values = dict(id=identity, title=item.get("title") if isinstance(item.get("title"), str) and item["title"].strip() else identity,
                      kind=kind, content=content, language=item.get("language") if isinstance(item.get("language"), str) else "",
                      path=path, basis=basis, source_ids=source_ids, annotations=annotations,
                      nodes=item.get("nodes", []) if isinstance(item.get("nodes"), list) else [],
                      edges=item.get("edges", []) if isinstance(item.get("edges"), list) else [])
        try:
            artifact = Artifact.model_validate(values)
        except (ValueError, TypeError):
            note("artifact_format_fallback", original)
            fallback_text = content or readable_content({key: item[key] for key in ("nodes", "edges") if item.get(key)})
            if not fallback_text or fallback_text == "{}":
                continue
            artifact = Artifact(id=identity, title=values["title"], kind="code" if kind == "patch" else "explanation",
                                content=fallback_text, language="diff" if kind == "patch" else "", path="", basis="example",
                                source_ids=source_ids, annotations=[], nodes=[], edges=[])
        if artifact.kind == "code" and artifact.basis == "observed_fragment" and not any(f.path == artifact.path for f in response.observed_files):
            baseline = cached_diff_base(snapshot, artifact)
            if baseline:
                response.observed_files.append(baseline)
                artifact.source_ids = list(dict.fromkeys([*artifact.source_ids, *baseline.source_ids]))
        if artifact.basis == "observed_fragment" and not any(f.path == artifact.path for f in response.observed_files):
            artifact.basis = "example"
            if artifact.path and not any(artifact.path in o.text for o in observations if o.kind in {"screen", "file"}):
                artifact.path = ""
            note("unverified_proposal_preserved", {"artifact_id": identity})
            if artifact.kind == "patch":
                artifact = Artifact(id=identity, title=artifact.title, kind="code", content=artifact.content,
                                    language="diff", path="", basis="example", source_ids=source_ids,
                                    annotations=[], nodes=[], edges=[])
        try:
            probe = response.model_copy(deep=True)
            probe.artifacts = [artifact]
            derived = derive_patches(probe, files)
            derived.validate_sources(observations, files)
            for result in derived.artifacts:
                existing = next((value for value in response.artifacts if value.id == result.id), None)
                if existing and existing.content == result.content:
                    continue
                while any(value.id == result.id for value in response.artifacts):
                    result.id += "-additional"
                response.artifacts.append(result)
        except (ValueError, TypeError):
            note("diff_unavailable_content_preserved", {"artifact_id": identity})
            response.artifacts.append(artifact)
    response._delivery_notes = notes
    token.check()
    return response
