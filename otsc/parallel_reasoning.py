"""Build each output's provider and support replay of historical paired runs."""

import json
import queue
import threading

from otsc.models import NoAnswerUpdate
from otsc.output_categories import primary_work
from otsc.provider_status import ResponseIncomplete
from otsc.scheduler import Cancellation
from otsc.telemetry import Progress, digest, record_progress

FAST_MODEL = {
    "provider": "codex", "model": "gpt-6.1-terra", "base_url": "",
    "reasoning": "low", "fast_mode": True,
}


def visible_content(message, lane, *, completed=False):
    content = ""
    if lane == "quick" and message.startswith("Reply draft: "):
        content = message[13:]
    elif lane == "deep" and message.startswith("Work draft: "):
        try:
            data = json.loads(message[12:])
            content = data.get("content", "")
            completed = completed or bool(data.get("complete"))
        except (ValueError, AttributeError):
            return False
    if not isinstance(content, str) or content.strip() in {"", "null"}:
        return False
    # Do not replace readable text with a streaming Markdown fence or heading.
    # Complete punctuation-only literals (for example []) are still valid output.
    return completed or any(character.isalnum() for character in content)


def completed_preview(response, lane):
    """Keep the complete fast answer readable while preferred is still thinking."""
    if lane == "quick":
        text = "\n\n".join(reply.text for reply in response.conversation)
        return "Reply draft: " + text if text.strip() else ""
    artifact = primary_work(response.artifacts)
    if artifact is None:
        text = response.summary
        return "Work draft: " + json.dumps({"key": "answer", "title": "Answer", "presentation": "text",
                                            "content": text, "complete": True}) if text.strip() else ""
    code = artifact.kind in {"code", "patch"}
    text = artifact.clean_text()
    if not code:
        for item in response.artifacts:
            if item is not artifact and item.id != "_assistance_plan" and item.kind in {"explanation", "checklist", "structured"}:
                text += "\n\n" + item.title + "\n" + item.annotated_text()
    if not text.strip():
        return ""
    return "Work draft: " + json.dumps({"key": artifact.id, "title": artifact.title,
        "presentation": "code" if code else "text", "content": text, "complete": True,
        "language": artifact.language, "path": artifact.path, "basis": artifact.basis,
        "source_ids": artifact.source_ids, "completed_response": response.model_dump()}, ensure_ascii=False)


class ParallelReasoningProvider:
    """One outward job and final history entry, with two isolated request streams."""

    def __init__(self, fast, preferred, *, preparing=False):
        self.providers = {"fast": fast, "preferred": preferred}
        self.choice = getattr(preferred, "choice", None)
        self.preparing = preparing

    def invalidate_context(self, snapshot, lane):
        from otsc.providers import invalidate_provider_context
        for provider in self.providers.values():
            invalidate_provider_context(provider, snapshot, lane)

    def generate(self, snapshot, lane, token, progress):
        messages = queue.Queue()
        children = {level: Cancellation() for level in self.providers}
        for child in children.values():
            token.on_cancel(child.cancel)
        start = threading.Event()

        def metadata(branch):
            choice = getattr(self.providers[branch], "choice", None)
            fields = {"branch": branch}
            if choice is not None:
                fields.update(provider=choice.provider, model=choice.model, reasoning=choice.reasoning)
            return fields

        def run(level, provider):
            reporter = Progress(lambda message: messages.put((level, "progress", message)),
                                getattr(progress, "trace", None),
                                **{**getattr(progress, "fields", {}), **metadata(level)})
            if hasattr(progress, "allow_quick"):
                reporter.allow_quick = progress.allow_quick
            try:
                start.wait()
                children[level].check()
                record_progress(reporter, "reasoning_started")
                response = provider.generate(snapshot, lane, children[level], reporter)
                messages.put((level, "result", response))
            except Exception as error:
                from otsc.preparation import PreparationComplete
                if self.preparing and isinstance(error, PreparationComplete):
                    messages.put((level, "result", NoAnswerUpdate(reason="Context prepared.")))
                else:
                    if not children[level].event.is_set():
                        from otsc.providers import invalidate_provider_context
                        try:
                            invalidate_provider_context(provider, snapshot, lane)
                        except Exception as reset_error:
                            record_progress(reporter, "context_reset_failed", error_type=type(reset_error).__name__)
                    messages.put((level, "error", error))

        threads = [threading.Thread(target=run, args=(level, provider), daemon=True,
                                    name=f"otsc-{lane}-{level}") for level, provider in self.providers.items()]
        for thread in threads:
            thread.start()
        start.set()
        selected = None
        finished, results, errors, usable = set(), {}, {}, set()

        def publish(level, message, *, completed=False):
            nonlocal selected
            if not visible_content(message, lane, completed=completed) or (selected == "preferred" and level == "fast"):
                return
            if selected != level:
                previous, selected = selected, level
                record_progress(progress, "reasoning_selected", **metadata(level), previous=previous,
                                preview_hash=digest(message))
                if level == "preferred":
                    children["fast"].cancel()
            # Both streams use cumulative previews. The new preferred prefix replaces
            # the fast prefix; no fast text or final result can subsequently append.
            progress(message)

        try:
            while True:
                token.check()
                try:
                    level, kind, value = messages.get(timeout=.05)
                except queue.Empty:
                    continue
                if kind == "progress":
                    publish(level, value)
                    continue
                finished.add(level)
                if kind == "error":
                    errors[level] = value
                    record_progress(progress, "reasoning_finished", **metadata(level), outcome="error",
                                    error_type=type(value).__name__)
                else:
                    results[level] = value
                    record_progress(progress, "reasoning_finished", **metadata(level),
                                    outcome="unchanged" if isinstance(value, NoAnswerUpdate) else "success")
                    if not isinstance(value, NoAnswerUpdate):
                        message = completed_preview(value, lane)
                        if visible_content(message, lane, completed=True):
                            usable.add(level)
                            publish(level, message, completed=True)
                if selected == "preferred" and "preferred" in finished:
                    if "preferred" in usable:
                        return results["preferred"]
                    raise ResponseIncomplete("Preferred response interrupted; received text remains available.") from errors.get("preferred")
                if "preferred" not in finished or "fast" not in finished:
                    continue
                # Preferred supplied no visible text. Keep any available fast answer.
                if "fast" in usable:
                    return results["fast"]
                if selected == "fast":
                    raise ResponseIncomplete("Response interrupted; received draft remains available.") from errors.get("fast")
                unchanged = next((value for value in results.values() if isinstance(value, NoAnswerUpdate)), None)
                if unchanged is not None:
                    return unchanged
                raise errors.get("preferred") or errors.get("fast") or RuntimeError("No answer was received")
        finally:
            for child in children.values():
                child.cancel()
            # Do not wait for a slow/failed sibling before displaying the winner.
            # Providers receive cancellation and close their own blocked transport.


def category_provider(settings, credentials, lane, *, preparing=False, fast_model=None, allow_parallel=True):
    """Create the category's provider. Archived benchmarks can replay paired profiles."""
    from otsc.parallel_assistance import VisualProvider, WorkJSONProvider, WorkProvider
    from otsc.planning import CombinedTaskProvider, TaskPlanningProvider
    from otsc.preparation import PreparationProvider
    from otsc.providers import provider_for
    from otsc.quick import QuickProvider

    def build(level=""):
        role = "planner" if lane == "visual" and settings.combined_deep else ("deep" if lane == "visual" else lane)
        choice = getattr(settings, role).model_copy(deep=True)
        if settings.capture_filter_enabled:
            choice.send_images = False
        if level == "fast":
            choice = choice.model_copy(update={"fast_tier": "priority", **(FAST_MODEL if fast_model is None else fast_model)})
        provider = provider_for(choice, credentials, transport_scope=level)
        if preparing and hasattr(provider, "generate_json"):
            provider = PreparationProvider(provider)
        if lane == "quick" and hasattr(provider, "generate_json"):
            return QuickProvider(provider, verbal_only=True)
        if lane == "visual" and hasattr(provider, "generate_json"):
            return VisualProvider(provider)
        if lane == "deep" and hasattr(provider, "generate_json"):
            if settings.combined_deep:
                provider = CombinedTaskProvider(WorkJSONProvider(provider))
            else:
                choice = settings.planner.model_copy(deep=True)
                if level == "fast":
                    choice = choice.model_copy(update={"fast_tier": "priority", **(FAST_MODEL if fast_model is None else fast_model)})
                planner = provider_for(choice, credentials, transport_scope=level)
                if preparing and hasattr(planner, "generate_json"):
                    planner = PreparationProvider(planner)
                provider = TaskPlanningProvider(WorkJSONProvider(provider), WorkJSONProvider(planner))
            if settings.inspection_enabled and not preparing:
                from otsc.inspection import InspectionProvider
                provider = InspectionProvider(provider)
            return WorkProvider(provider)
        return provider

    if (allow_parallel and lane in {"quick", "deep"} and settings.parallel_reasoning
            and getattr(settings, lane).provider != "disabled"):
        return ParallelReasoningProvider(build("fast"), build("preferred"), preparing=preparing)
    return build()
