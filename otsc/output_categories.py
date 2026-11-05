"""The three user-facing output slots; old named artifacts remain available in Debug."""

import json
from types import SimpleNamespace

from otsc.models import Assistance
from otsc.output_browser import DETAILS, GUIDANCE, LIVE_DEBUG, REPLIES, OutputBrowser, OutputType, artifact_key

SAY = REPLIES
WORK = GUIDANCE
VISUAL = "output:visual"
CATEGORIES = ((SAY, "Say", "replies"), (WORK, "Code & Answers", "work"), (VISUAL, "Visuals", "visual"))
CATEGORY_KEYS = {key for key, _, _ in CATEGORIES}


def category_for(artifact):
    return VISUAL if artifact.kind in {"image", "diagram"} else WORK


def primary_work(artifacts):
    candidates = [a for a in artifacts if a.id != "_assistance_plan" and category_for(a) == WORK]
    return next((a for a in candidates if a.kind == "patch"),
                next((a for a in candidates if a.kind == "code"), candidates[0] if candidates else None))


class CategoryBrowser(OutputBrowser):
    """Three stable categories, each with independent history and a held/live cursor."""

    protected_keys = CATEGORY_KEYS

    def __init__(self, state=None):
        super().__init__(state)
        migrate = bool(self.state.types) and not self.state.category_version
        old_active = self.state.active_key
        old_visible = self.visible
        for key, label, kind in CATEGORIES:
            if key not in self.state.types:
                self.state.types[key] = OutputType(key=key, label=label, kind=kind)
            else:
                self.state.types[key].label = label
                self.state.types[key].kind = kind
        if migrate:
            self._migrate(old_active, old_visible)
        for key, stream in self.state.types.items():
            stream.debug = key not in CATEGORY_KEYS
        self.state.category_version = 1
        if not self.state.active_key:
            self.state.active_key = WORK
            self.state.types[WORK].following = True

    def _migrate(self, old_active, old_visible):
        # Reconstitute each old publication before selecting its primary deliverable.
        groups = {}
        for key, stream in list(self.state.types.items()):
            if key == DETAILS:
                continue
            for version in stream.versions:
                group = groups.setdefault(version.parent_id, {"version": version, "artifacts": [], "conversation": [], "summary": ""})
                if key == SAY:
                    group["conversation"] = version.response.conversation
                elif key == WORK:
                    group["summary"] = version.response.summary
                elif version.artifact and version.artifact.id != "_assistance_plan":
                    group["artifacts"].append(version.artifact)
        old_following = self.current.following if self.current else False
        for key, _, _ in CATEGORIES:
            self.state.types[key].versions = []
            self.state.types[key].cursor = None
        selected_category = (category_for(old_visible.artifact) if old_visible and old_visible.artifact
                             else old_active if old_active in CATEGORY_KEYS else WORK)
        for group in sorted(groups.values(), key=lambda value: value["version"].at):
            version = group["version"]
            response = version.response.model_copy(update={"artifacts": group["artifacts"], "conversation": group["conversation"], "summary": group["summary"]}, deep=True)
            entry = SimpleNamespace(id=version.parent_id, response=response, artifacts=response.artifacts, sources=version.sources,
                                    session_id=version.session_id, goal=version.goal, at=version.at, lane="saved")
            self.ingest(entry)
        if old_active.startswith("debug:") or old_active == artifact_key("_assistance_plan"):
            self.state.active_key = old_active
        else:
            self.select_type(selected_category, follow=old_following)
            if old_visible and not old_following:
                stream = self.current
                match = next((v for v in reversed(stream.versions) if v.parent_id == old_visible.parent_id), None)
                if match:
                    if old_visible.artifact and (not match.artifact or match.artifact.id != old_visible.artifact.id):
                        # A saved held code view must not turn into its companion
                        # patch merely because patches now take the primary slot.
                        anchor = old_visible.model_copy(deep=True)
                        stream.versions.insert(stream.versions.index(match), anchor)
                        stream.versions = stream.versions[-24:]
                        if not any(v.id == anchor.id for v in stream.versions):
                            stream.versions.insert(0, anchor)
                        stream.cursor = anchor.id
                    else:
                        stream.cursor = match.id
        # Preserve bounded legacy histories in Debug; make room for the three slots.
        while len(self.state.types) > 64:
            remove = next(key for key in self.state.types if key not in CATEGORY_KEYS and key != self.active_key)
            del self.state.types[remove]

    def rows(self, debug=False):
        result = [(key, label, self.state.types[key].newer_count, self.state.types[key].status) for key, label, _ in CATEGORIES]
        if debug:
            result.extend(row for row in super().rows(True) if row[0] in {*LIVE_DEBUG, DETAILS, artifact_key("_assistance_plan")})
        return result

    def ingest(self, entry):
        source = entry.response
        changed = []
        # Keep raw named outputs for debug/session compatibility, never new visible categories.
        for artifact in source.artifacts:
            response = Assistance(task=source.task, summary="", artifacts=[artifact], conversation=[], observed_files=[], open_questions=[])
            self._record(entry, artifact_key(artifact.id), artifact.title, "artifact", response, debug=True)
        work = primary_work(source.artifacts)
        if work:
            supporting = [a for a in source.artifacts if a.id != "_assistance_plan" and a is not work
                          and a.kind in {"explanation", "checklist", "structured"}]
            response = source.model_copy(update={"artifacts": [work, *supporting], "conversation": [], "observed_files": [], "open_questions": []}, deep=True)
            if self._record(entry, WORK, "Code & Answers", "work", response):
                changed.append(WORK)
        elif source.summary and (entry.lane not in {"visual", "image"}) and not source.conversation:
            response = source.model_copy(update={"artifacts": [], "conversation": [], "observed_files": []}, deep=True)
            if self._record(entry, WORK, "Code & Answers", "work", response):
                changed.append(WORK)
        if source.conversation:
            # One current utterance, not a transcript of prior suggested replies.
            response = source.model_copy(update={"conversation": source.conversation[-1:], "artifacts": [], "observed_files": [], "summary": "", "open_questions": []}, deep=True)
            if self._record(entry, SAY, "Say", "replies", response):
                changed.append(SAY)
        visuals = [a for a in source.artifacts if category_for(a) == VISUAL]
        if visuals:
            visual = visuals[0]
            stream = self.state.types[VISUAL]
            try:
                data = json.loads(visual.content) if visual.kind == "image" else {"status": "ready"}
            except (ValueError, TypeError):
                data = {"status": "failed", "error": "Invalid image descriptor"}
            if not isinstance(data, dict):
                data = {"status": "failed", "error": "Invalid image descriptor"}
            if data.get("status") != "ready":
                stream.status = "failed" if data.get("status") == "failed" else "pending"
                stream.error = data.get("error", "")
            else:
                response = source.model_copy(update={"artifacts": [visual], "conversation": [], "observed_files": [], "summary": "", "open_questions": []}, deep=True)
                if self._record(entry, VISUAL, "Visuals", "visual", response):
                    changed.append(VISUAL)
        if source.task or source.summary:
            detail = source.model_copy(update={"artifacts": [], "conversation": [], "observed_files": []}, deep=True)
            self._record(entry, DETAILS, "Response details", "details", detail, debug=True)
        if not self.active_key:
            self.select_type(changed[0] if changed else WORK, follow=True, automatic=True)
        elif self.state.auto_pick and not self.visible and changed:
            self.select_type(changed[0], follow=True, automatic=True)
        if changed:
            self.state.auto_pick = False

    def select_type(self, key, *, follow=False, automatic=False):
        # Old saved/UI selectors remain usable without adding named public tabs.
        if key.startswith("artifact:") and key != artifact_key("_assistance_plan"):
            stream = self.state.types.get(key)
            latest = stream.versions[-1] if stream and stream.versions else None
            if latest and latest.artifact:
                identity = latest.artifact.id
                key = category_for(latest.artifact)
                selected = super().select_type(key, follow=follow, automatic=automatic)
                if selected and not follow:
                    match = next((v for v in reversed(self.current.versions) if v.artifact and v.artifact.id == identity), None)
                    if match:
                        self.current.cursor = match.id
                return selected
        return super().select_type(key, follow=follow, automatic=automatic)

    def actionable(self, *, artifacts=False):
        if artifacts:
            return WORK
        preferred = self.state.last_actionable
        return preferred if preferred in CATEGORY_KEYS else WORK

    def clear(self):
        self.__init__()
