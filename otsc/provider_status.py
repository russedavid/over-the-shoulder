"""Stop repeated authentication/billing failures; honor rate-limit cooldowns."""

import hashlib
import threading
import time


class ProviderUnavailable(RuntimeError):
    pass


class ResponseIncomplete(RuntimeError):
    """A useful streamed draft may exist, but the response is not complete."""


_lock = threading.Lock()
_failures = {}


def provider_identity(choice, key="", transport=None):
    # Credential material and its fingerprint stay in memory, never in diagnostics.
    return choice.provider, choice.endpoint(), choice.model, hashlib.sha256(key.encode()).digest(), id(transport) if transport else None


def check_provider(identity):
    with _lock:
        failure = _failures.get(identity)
        if failure and failure[0] is not None and time.monotonic() >= failure[0]:
            _failures.pop(identity, None)
            failure = None
        if failure:
            raise ProviderUnavailable(failure[1])


def remember_failure(identity, status, retry_after=None):
    if status not in {401, 402, 403, 429}:
        return
    if status == 429:
        try:
            seconds = max(1.0, min(3600.0, float(retry_after)))
        except (TypeError, ValueError):
            seconds = 60.0
        failure = (time.monotonic() + seconds, "Provider rate limit reached. Existing output is retained; requests will resume after the cooldown.")
    elif status == 402:
        failure = (None, "Provider balance is exhausted. Add credit, then press Help now to retry. Existing output is retained.")
    else:
        failure = (None, "Provider authentication or access failed. Update the credential or sign in, then press Help now to retry.")
    with _lock:
        _failures[identity] = failure


def reset_provider_failures():
    """Explicit user retry/settings change; never automatically retry a bad key."""
    with _lock:
        # Respect a provider's active rate-limit window even on manual retries.
        for identity, (deadline, _) in list(_failures.items()):
            if deadline is None or deadline <= time.monotonic():
                _failures.pop(identity, None)
