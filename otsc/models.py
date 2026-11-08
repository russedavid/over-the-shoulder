"""One response contract for task, conversation, and artifact assistance."""

import hashlib
import json
import re
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def safe_relative_path(path: str) -> bool:
    p = PurePosixPath(path.replace("\\", "/"))
    return (
        bool(path) and not p.is_absolute() and ".." not in p.parts and not path.startswith("~") and "\x00" not in path
    )


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def normalize_text(cls, value):
        return normalize_unicode(value)


def normalize_unicode(value):
    """Repair invalid Unicode without changing valid source text or emoji."""
    if isinstance(value, str):
        return value.encode("utf-16", "surrogatepass").decode("utf-16", "replace") if re.search(r"[\ud800-\udfff]", value) else value
    if isinstance(value, dict):
        return {normalize_unicode(key): normalize_unicode(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [normalize_unicode(item) for item in value]
    return value


class VisualFact(Record):
    description: str
    evidence: str
    certainty: str


class ScreenCodeBlock(Record):
    path: str = Field(min_length=1, max_length=500)
    raw_text: str = Field(min_length=1, max_length=20000)
    gutter_separator: str | None = Field(max_length=8)

    @model_validator(mode='after')
    def validate_mapping(self):
        from otsc.source_mapping import source_lines

        if not safe_relative_path(self.path):
            raise ValueError('Source region needs a safe visible relative path')
        source_lines(self)
        return self


class ScreenReading(Record):
    visible_text: str = Field(max_length=45000)
    facts: list[VisualFact] = Field(max_length=30)
    inferred_task: str
    uncertainties: list[str] = Field(max_length=20)
    important_details: list[str] = Field(max_length=20)
    # None preserves historical readings. New OCR returns [] when no source
    # region can be established; that is not permission for a legacy fallback.
    code_blocks: list[ScreenCodeBlock] | None = Field(default=None, max_length=20)

    @classmethod
    def inference_schema(cls):
        """Strict provider contract; local loading still accepts old readings."""
        schema = cls.model_json_schema()
        schema['required'] = list(schema['properties'])
        schema['properties']['code_blocks'].pop('default', None)
        return schema

    @model_validator(mode='before')
    @classmethod
    def isolate_optional_source_mappings(cls, value):
        from otsc.source_mapping import region_span

        if not isinstance(value, dict) or value.get('code_blocks') is None:
            return value
        if not isinstance(value.get('visible_text'), str):
            return value
        candidates = value['code_blocks']
        accepted, spans = [], []
        invalid = not isinstance(candidates, list) or len(candidates) > 20
        for raw in candidates[:20] if isinstance(candidates, list) else []:
            try:
                block = ScreenCodeBlock.model_validate(raw)
                start, end = region_span(block, value['visible_text'])
                accepted.append(block)
                spans.append((start, end))
            except ValueError:
                invalid = True
        conflicts = {i for i, (a, b) in enumerate(spans) for j, (c, d) in enumerate(spans)
                     if i != j and a < d and c < b}
        invalid |= bool(conflicts)
        result = {**value, 'code_blocks': [block for i, block in enumerate(accepted) if i not in conflicts]}
        if invalid and isinstance(value.get('uncertainties'), list):
            result['uncertainties'] = [*value['uncertainties'][:19],
                                      'Some code-region mappings could not be verified against the literal OCR and were omitted.']
        return result


class Observation(Record):
    id: str
    kind: Literal["task", "screen", "speech", "note", "file"]
    text: str
    channel: Literal["screen", "microphone", "system", "typed", "filesystem"]
    speaker: Literal["primary_user", "other_people", "uncertain", "not_applicable"]
    at: float
    confidence: Literal["direct", "transcribed", "uncertain"] = "direct"
    capture_filter_version: str = ""
    image_path: str = ""
    reading: ScreenReading | None = None


class LineAnnotation(Record):
    line: int = Field(ge=1)
    explanation: str = Field(min_length=1)


class DiagramNode(Record):
    id: str
    label: str


class DiagramEdge(Record):
    source: str
    target: str
    label: str


class DiffContext(Record):
    """Host-attached source and proposal; never supplied by the generator."""

    before: str = Field(max_length=300000)
    after: str = Field(max_length=300000)
    first_line: int | None = Field(default=1, ge=1)
    annotations: list[LineAnnotation] = Field(default_factory=list)


class ArtifactContent(Record):
    id: str
    kind: Literal["code", "patch", "diagram", "explanation", "checklist", "structured", "image"]
    title: str
    content: str
    language: str
    path: str
    basis: Literal["example", "observed_fragment", "verified_file", "discussion"]
    source_ids: list[str]
    annotations: list[LineAnnotation]
    nodes: list[DiagramNode]
    edges: list[DiagramEdge]

    @model_validator(mode="after")
    def validate_artifact(self):
        if not self.id.strip() or not self.title.strip():
            raise ValueError("Artifacts need an identity and title")
        if self.path and not safe_relative_path(self.path):
            raise ValueError("Artifact path must stay inside its workspace")
        if self.kind == "code":
            if not self.content.strip():
                raise ValueError("Code content is empty")
        if self.kind == "patch":
            if not self.path or not re.search(r"^@@ -", self.content, re.M):
                raise ValueError("A patch needs a path and a unified-diff hunk")
        if self.kind == "diagram":
            ids = {n.id for n in self.nodes}
            if not self.nodes or len(ids) != len(self.nodes) or len(ids) > 24:
                raise ValueError("A diagram needs 1–24 uniquely identified nodes")
            if len(self.edges) > 48 or any(e.source not in ids or e.target not in ids for e in self.edges):
                raise ValueError("Diagram edges must reference its nodes")
        return self


class Artifact(ArtifactContent):
    diff_context: DiffContext | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_annotations(self):
        annotation_lines = [a.line for a in self.annotations]
        if len(annotation_lines) != len(set(annotation_lines)):
            raise ValueError("Duplicate line explanations")
        if self.kind == "code":
            lines = self.content.splitlines()
            if any(line > len(lines) for line in annotation_lines):
                raise ValueError("Line explanations exceed the actual code and may be misaligned")
        if self.diff_context:
            from otsc.diff_rendering import unified_patch

            if self.kind != "patch" or unified_patch(self.diff_context.before, self.diff_context.after, self.path,
                                                     self.diff_context.first_line) != self.content:
                raise ValueError("Diff context must reproduce the exact patch")
            if self.basis == "verified_file" and self.diff_context.first_line != 1:
                raise ValueError("A verified-file diff starts from the complete file")
        return self

    def clean_text(self) -> str:
        return self.content

    def annotated_text(self) -> str:
        if self.kind == "structured":
            from otsc.planning import structured_text

            try:
                return structured_text(json.loads(self.content))
            except (ValueError, RecursionError):
                return self.content
        if self.kind == "image":
            try:
                data = json.loads(self.content)
                status = data.get("status")
                state = {"pending": "Generating image…", "ready": "Generated image", "failed": "Image generation failed"}.get(
                    status if isinstance(status, str) else "", "Image")
                # Drawing instructions remain in the artifact's raw content for
                # generation and Debug, not in the ordinary output pane.
                return "\n\n".join(value for value in (state, data.get("caption"), data.get("error"))
                                   if isinstance(value, str) and value)
            except (ValueError, TypeError, AttributeError):
                return self.content
        if self.kind == "code":
            from otsc.code_rendering import commented_code

            return commented_code(self.content, self.annotations, language=self.language, path=self.path)
        if self.kind == "patch":
            from otsc.code_rendering import artifact_document, commented_code

            if self.diff_context:
                return commented_code(self.diff_context.after, self.diff_context.annotations,
                                      language=self.language, path=self.path, first_line=self.diff_context.first_line)
            return artifact_document(self, comments=True).text
        return self.content


def patch_added_lines(patch: str, *, include_blank=True) -> set[int]:
    added, new_line, in_hunk = set(), 0, False
    for line in patch.splitlines():
        match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
        if match:
            new_line, in_hunk = int(match.group(1)), True
        elif in_hunk and line.startswith("+") and not line.startswith("+++"):
            if include_blank or line[1:].strip():
                added.add(new_line)
            new_line += 1
        elif in_hunk and line.startswith(" "):
            new_line += 1
        elif line.startswith(("--- ", "+++ ")):
            in_hunk = False
    return added


class ConversationResponse(Record):
    source_id: str
    action: Literal["answer", "acknowledge", "challenge", "clarify", "defer"]
    text: str
    artifact_effect: str


class ObservedFile(Record):
    path: str
    content: str
    first_line: int | None
    source_ids: list[str]
    confidence: Literal["high", "medium", "low"]


class ContextItem(Record):
    id: str = Field(min_length=1, max_length=100)
    kind: Literal["task", "requirement", "decision", "progress", "question", "hypothesis"]
    text: str = Field(min_length=1, max_length=2000)
    source_ids: list[str] = Field(min_length=1, max_length=8)
    basis: Literal["observed", "reported", "inferred"]


class ContextRemoval(Record):
    id: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=1000)
    source_ids: list[str] = Field(min_length=1, max_length=8)


class NoAnswerUpdate(Record):
    """A host-side decision to retain the last answer; never a new artifact."""

    reason: str = Field(min_length=1, max_length=3000)


class Assistance(Record):
    task: str
    summary: str
    conversation: list[ConversationResponse]
    artifacts: list[Artifact]
    observed_files: list[ObservedFile]
    open_questions: list[str]
    # Host diagnostics are not a model-output field and do not confer evidence authority.
    _delivery_notes: list[dict] = PrivateAttr(default_factory=list)
    _task_plan: dict | None = PrivateAttr(default=None)
    _refresh_reason: str = PrivateAttr(default="")

    def validate_sources(self, observations: list[Observation], verified_files: dict[str, str] | None = None):
        ids = {o.id for o in observations}
        observations_by_id = {o.id: o for o in observations}
        artifact_ids = [a.id for a in self.artifacts]
        if len(set(artifact_ids)) != len(artifact_ids):
            raise ValueError("Artifact IDs must be unique within a response")
        for item in self.conversation:
            if item.source_id not in ids:
                raise ValueError("Conversation response cites an unknown observation")
        for item in [*self.artifacts, *self.observed_files]:
            if not item.source_ids or not set(item.source_ids) <= ids:
                raise ValueError("Output needs evidence from this context snapshot")
        for item in self.observed_files:
            if not safe_relative_path(item.path) or not item.content.strip():
                raise ValueError("Observed file needs a safe path and visible content")
            if item.first_line is not None and item.first_line < 1:
                raise ValueError("Observed line positions must be positive")
            sources = [observations_by_id[s] for s in item.source_ids]
            if any(o.kind not in {"screen", "file"} for o in sources):
                raise ValueError("A spoken description is not an observed source file")
            mapped = [o for o in sources if o.reading is not None and o.reading.code_blocks is not None]
            if mapped:
                from otsc.source_mapping import matches_fragment, region_span

                # Recheck against the observation text, not only the reading's
                # copy: citations must not validate against mismatched payloads.
                matches = False
                for source in mapped:
                    for block in source.reading.code_blocks:
                        region_span(block, source.text)
                        if matches_fragment(item, block):
                            matches = True
                if not matches:
                    raise ValueError('Observed code must match one mapped region, including indentation and line origin')
                continue
            visible = " ".join(" ".join(o.text.split()) for o in sources)
            if item.path not in visible:
                raise ValueError("An observed file path must be visible in its cited observations")
            if " ".join(item.content.split()) not in visible:
                raise ValueError("Observed file content includes text absent from its cited observations")
        for artifact in self.artifacts:
            if artifact.basis == "verified_file" and artifact.path not in (verified_files or {}):
                raise ValueError("This file was not verified in the connected project")
        return self


class QuickAssistance(Record):
    task: str
    summary: str
    conversation: list[ConversationResponse] = Field(max_length=1)
    open_questions: list[str] = Field(max_length=1)


def normalize_optional_file_metadata(response, observations, verified_files, progress=None):
    """Keep valid proposals when redundant file metadata has no valid file identity.

    This only omits entries whose content is already corroborated by supplied
    evidence. Unknown paths, invented contents, and unknown citations still fail.
    """
    from otsc.telemetry import record_progress

    sources = {o.id: o for o in observations}
    retained = []
    for item in response.observed_files:
        known = bool(item.source_ids) and set(item.source_ids) <= set(sources)
        cited = [sources[key] for key in item.source_ids] if known else []
        visual = bool(cited) and all(o.kind in {"screen", "file"} for o in cited)
        visible = " ".join(" ".join(o.text.split()) for o in cited)
        content = " ".join(item.content.split())
        reason = None
        if not item.path and visual and content and content in visible:
            reason = "unnamed_fragment_already_in_observations"
        elif known and not visual and item.path in verified_files and item.content == verified_files[item.path]:
            reason = "verified_file_already_supplied_separately"
        if reason:
            record_progress(progress, "file_metadata_omitted", reason=reason)
        else:
            retained.append(item)
    response.observed_files = retained
    return response


def response_schema(lane="deep") -> dict:
    schema = (QuickAssistance if lane == "quick" else Assistance).model_json_schema()
    # Base text is attached only after host validation against the input snapshot.
    artifact = schema.get("$defs", {}).get("Artifact")
    if artifact:
        artifact["properties"].pop("diff_context", None)
    schema.get("$defs", {}).pop("DiffContext", None)
    return schema


def parse_response(text: str, lane="deep") -> Assistance:
    data = decode_json(text)
    if lane == "quick":
        quick = QuickAssistance.model_validate(data)
        return Assistance(**quick.model_dump(), artifacts=[], observed_files=[])
    return Assistance.model_validate(data)


def decode_json(text: str) -> dict:
    # Accept a single fenced JSON object, not arbitrary prose containing convenient braces.
    text = text.strip()
    if text.startswith("```json\n") and text.endswith("```"):
        text = text[8:-3].strip()
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("Expected one structured response object")
    return data
