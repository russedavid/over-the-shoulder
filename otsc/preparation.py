"""Prepare task context only after an explicit start; never publish warm-up output."""

import threading

from otsc.scheduler import Cancellation, Cancelled
from otsc.telemetry import Progress, digest


class PreparationComplete(Exception):
    pass


class PreparationProvider:
    def __init__(self, base):
        self.base, self.choice = base, base.choice

    def __getattr__(self, name):
        return getattr(self.base, name)

    def generate_json(self, snapshot, lane, token, progress, **request):
        prepare = getattr(self.base, "prepare_context", None)
        if prepare:
            prepare(snapshot, lane, token, progress, **request)
        raise PreparationComplete()


class ContextPreparer:
    def __init__(self, provider_for_lane, trace=None):
        self.provider_for_lane, self.trace = provider_for_lane, trace
        self.key = None
        self.tokens = []
        self.lock = threading.Lock()

    def start(self, snapshot):
        key = (snapshot.session_id, snapshot.task_revision, digest(snapshot.goal))
        with self.lock:
            if self.key == key:
                return False
        self.cancel()
        with self.lock:
            self.key = key
            tokens = [(lane, Cancellation()) for lane in ("quick", "deep", "visual")]
            self.tokens = [token for _, token in tokens]
        for lane, token in tokens:
            threading.Thread(target=self._run, args=(snapshot, lane, token), daemon=True, name="otsc-prepare-" + lane).start()
        return True

    def _run(self, snapshot, lane, token):
        progress = Progress(lambda _: None, self.trace, lane=lane, session_id=snapshot.session_id, preparation=True)
        try:
            token.check()
            self.provider_for_lane(lane).generate(snapshot, lane, token, progress)
        except (PreparationComplete, Cancelled):
            pass
        except Exception as error:
            progress.record("context_preparation_failed", error_type=type(error).__name__)
        finally:
            with self.lock:
                if token in self.tokens:
                    self.tokens.remove(token)

    def cancel(self, *, reset=False):
        with self.lock:
            tokens, self.tokens = self.tokens, []
            if reset:
                self.key = None
        for token in tokens:
            token.event.set()
            # Closing a blocked transport must not block the AppKit event loop.
            threading.Thread(target=token.cancel, daemon=True).start()
