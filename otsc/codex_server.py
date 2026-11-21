"""Persistent local stdio Codex transports with ephemeral, tool-free turns.

One process per worker role keeps OCR/context/answers independent. Answer lanes
retain bounded task conversations; perception stays isolated. No network listener,
credential copy, API key, or user plugin is involved.
"""

import atexit
import json
import os
import queue
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from uuid import uuid4

from otsc.models import decode_json
from otsc.privacy import redact
from otsc.provider_status import check_provider, provider_identity, remember_failure
from otsc.request_context import CONTEXT_GUIDANCE, Conversation
from otsc.streaming import string_preview
from otsc.telemetry import digest, record_progress

DISABLED_FEATURES = (
    "hooks", "plugins", "remote_plugin", "shell_tool", "unified_exec", "code_mode", "js_repl", "view_image",
    "multi_agent", "multi_agent_v2", "apps", "enable_mcp_apps", "memory_tool", "memories", "browser_use",
    "image_generation", "tool_search", "request_permissions_tool", "shell_snapshot",
)
MAX_EVENT_BYTES = 32 * 1024 * 1024
LARGE_EVENT_BYTES = 2_000_000
_cleanup_threads = []
_cleanup_lock = threading.Lock()


def terminate_process(proc):
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def release_process(proc, stderr, directory):
    """Run after detaching the transport; never hold its state lock during I/O."""
    if proc:
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=2)
        for stream in (proc.stdin, proc.stdout):
            if stream:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
    if stderr:
        stderr.close()
    if directory:
        directory.cleanup()


def read_events(proc, messages):
    try:
        while True:
            # Images can be echoed in userMessage items. Bound the transport
            # frame separately from the much smaller generated-answer limit.
            line = proc.stdout.readline(MAX_EVENT_BYTES + 1)
            if not line:
                break
            if len(line) > MAX_EVENT_BYTES:
                raise RuntimeError(f"Codex streaming event exceeded {MAX_EVENT_BYTES} bytes")
            message = json.loads(line)
            if not isinstance(message, dict):
                raise ValueError("Expected a protocol object")
            if len(line) > LARGE_EVENT_BYTES:
                params = message.get("params", {})
                item = params.get("item", {}) if isinstance(params, dict) else {}
                messages.put({"method": "otsc/largeEvent", "params": {
                    "event_bytes": len(line), "event_method": str(message.get("method", "response"))[:100],
                    "item_type": str(item.get("type", ""))[:80] if isinstance(item, dict) else "",
                }})
            messages.put(message)
    except (OSError, ValueError, RuntimeError) as error:
        reason = str(error) if isinstance(error, RuntimeError) else type(error).__name__
        messages.put(RuntimeError("Codex streaming connection failed: " + reason))
        # A dead reader can leave the child blocked on stdout and the request
        # writer blocked on stdin. Release both pipes immediately.
        terminate_process(proc)
    finally:
        messages.put(RuntimeError("Codex streaming process disconnected"))


def server_command(executable):
    command = [executable, "app-server", "--listen", "stdio://", "--strict-config"]
    for feature in DISABLED_FEATURES:
        command += ["--disable", feature]
    # Root-table overrides replace user integrations, including obsolete MCP
    # definitions that the current app-server cannot parse even when disabled.
    for value in ('mcp_servers={}', 'plugins={}', 'model_providers={}', 'model_provider="openai"',
                  'web_search="disabled"', 'agents.enabled=false', 'project_doc_max_bytes=0',
                  'history.persistence="none"', 'notify=[]', 'developer_instructions=""'):
        command += ["-c", value]
    return command


def child_environment():
    return {k: v for k, v in os.environ.items()
            if not any(marker in k.upper() for marker in ("API_KEY", "ACCESS_TOKEN", "SECRET", "PASSWORD"))
            and k not in {"CODEX_PERMISSION_PROFILE", "CODEX_SESSION_ID", "CODEX_THREAD_ID"}}


class CodexServer:
    def __init__(self):
        self.lock = threading.Lock()
        self.state_lock = threading.RLock()
        self.write_lock = threading.Lock()
        self.proc = None
        self.directory = None
        self.stderr = None
        self.messages = queue.Queue()
        self.identity = None
        self.serial = 0
        self.conversation = Conversation()
        self.conversation_thread = None
        self.warmup_token = None

    def close(self, identity=None, *, wait=True):
        with self.state_lock:
            if identity is not None and self.identity != identity:
                return
            proc, self.proc = self.proc, None
            stderr, self.stderr = self.stderr, None
            directory, self.directory = self.directory, None
            self.identity = None
            self.conversation.clear()
            self.conversation_thread = None
        terminate_process(proc)
        if not (proc or stderr or directory):
            return
        if wait:
            release_process(proc, stderr, directory)
        else:
            worker = threading.Thread(target=release_process, args=(proc, stderr, directory),
                                      name="otsc-codex-cleanup", daemon=True)
            with _cleanup_lock:
                _cleanup_threads[:] = [thread for thread in _cleanup_threads if thread.is_alive()]
                worker.start()
                _cleanup_threads.append(worker)

    def _send(self, message):
        payload = (json.dumps(message) + "\n").encode()
        with self.write_lock:
            with self.state_lock:
                proc = self.proc
                if proc is None or proc.poll() is not None:
                    raise RuntimeError("Codex streaming process is not running")
            # Cancellation must be able to detach/terminate this process even
            # when a large request fills its input pipe.
            proc.stdin.write(payload)
            proc.stdin.flush()

    def _next(self, token, deadline):
        while True:
            token.check()
            if time.monotonic() >= deadline:
                raise TimeoutError("Codex streaming request exceeded its deadline")
            try:
                item = self.messages.get(timeout=.1)
            except queue.Empty:
                continue
            if isinstance(item, Exception):
                raise item
            if "method" in item and "id" in item:
                raise RuntimeError("Unexpected Codex host/tool request was blocked")
            return item

    def _rpc(self, method, params, token, deadline, deferred):
        self.serial += 1
        identity = self.serial
        self._send({"id": identity, "method": method, "params": params})
        while True:
            message = self._next(token, deadline)
            if message.get("id") == identity:
                if "error" in message:
                    raise RuntimeError("Codex streaming: " + redact(str(message["error"].get("message", "request failed")))[:600])
                return message.get("result", {})
            if "method" in message:
                deferred.append(message)

    def _start(self, token, deadline):
        if self.proc and self.proc.poll() is None:
            return
        self.close()
        executable = shutil.which("codex")
        if not executable:
            raise RuntimeError("Codex CLI was not found. Sign in with Codex, or select an API provider.")
        self.directory = tempfile.TemporaryDirectory(prefix="otsc-codex-stream-")
        self.stderr = tempfile.TemporaryFile(mode="w+")
        self.messages = queue.Queue()
        self.proc = subprocess.Popen(server_command(executable), cwd=self.directory.name, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=self.stderr,
                                     env=child_environment(), start_new_session=True)
        proc, messages = self.proc, self.messages

        threading.Thread(target=read_events, args=(proc, messages), daemon=True, name="otsc-codex-events").start()
        self._rpc("initialize", {"clientInfo": {"name": "otsc", "version": "0.2.0"},
                                 "capabilities": {"experimentalApi": True}}, token, deadline, [])
        self._send({"method": "initialized"})

    def invalidate_context(self, snapshot=None):
        with self.state_lock:
            if snapshot is None or self.conversation.belongs_to(snapshot):
                self.close(wait=False)

    def generate(self, choice, lane, token, progress, *, schema, system, prompt, picture=None,
                 snapshot=None, prepare_only=False):
        if prepare_only:
            if not self.lock.acquire(blocking=False):
                return {}, ""
            self.warmup_token = token
        else:
            if self.warmup_token is not None:
                self.warmup_token.cancel()
            while not self.lock.acquire(timeout=.1):
                token.check()
        identity, thread = uuid4().hex, None
        started = time.monotonic()
        try:
            token.check()
            check_provider(provider_identity(choice))
            if self.proc is None:
                self.conversation.clear()
                self.conversation_thread = None
            deadline = time.monotonic() + (30 if prepare_only else 240)
            self._start(token, deadline)
            packet = self.conversation.prepare(snapshot, choice, lane, system, schema, prompt, picture=picture or False)
            if hasattr(progress, "context_sources"):
                progress.context_sources(packet.source_ids)
            if not packet.include_picture:
                picture = None
            if prepare_only and (not packet.reusable or self.conversation.reference_sent):
                return {}, ""
            self.identity = identity
            token.on_cancel(lambda: self.close(identity, wait=False))
            config = {"features.fast_mode": choice.fast_mode}
            if choice.reasoning:
                config["model_reasoning_effort"] = choice.reasoning
            deferred = []
            if packet.reset_reason and self.conversation_thread:
                self._rpc("thread/unsubscribe", {"threadId": self.conversation_thread}, token, deadline, deferred)
                self.conversation_thread = None
            if not self.conversation_thread:
                result = self._rpc("thread/start", {
                "cwd": self.directory.name, "model": choice.model, "modelProvider": "openai",
                "approvalPolicy": "never", "sandbox": "read-only", "ephemeral": True,
                "baseInstructions": system + (CONTEXT_GUIDANCE if packet.data is not None else ""),
                "developerInstructions": "Use only the supplied immutable evidence. Tools, host actions, file edits and network access are unavailable. Return the structured response only.",
                "config": config, "serviceTier": choice.service_tier,
                "allowProviderModelFallback": False,
                }, token, deadline, deferred)
                if result.get("approvalPolicy") != "never" or result.get("sandbox", {}).get("type") != "readOnly":
                    raise RuntimeError("Codex did not honor the read-only assistance boundary")
                if result.get("modelProvider") != "openai" or not result.get("thread", {}).get("ephemeral"):
                    raise RuntimeError("Codex did not create an ephemeral OpenAI session")
                record_progress(progress, "provider_thread", provider="codex", model=result.get("model"),
                                reasoning=result.get("reasoningEffort"), resolved_service_tier=result.get("serviceTier"))
                self.conversation_thread = result["thread"]["id"]
            thread = self.conversation_thread
            request_body = ('{"request_kind":"prepare_context"}' if prepare_only else packet.current)
            message = (("REFERENCE\n" + packet.reference + "\n\n") if packet.reference and not self.conversation.reference_sent else "")
            message += ("CURRENT\n" if packet.data is not None else "") + request_body
            inputs = [{"type": "text", "text": message}]
            if picture:
                inputs.append({"type": "image", "url": "data:image/png;base64," + picture})
            record_progress(progress, "provider_request", provider="codex", model=choice.model,
                            reasoning=choice.reasoning, requested_service_tier=choice.service_tier,
                            transport="app-server", prompt_hash=digest(system + message), schema_hash=digest(schema),
                            conversation_turns=self.conversation.turns, context_action=packet.reset_reason or "reused",
                            preparation=prepare_only, projected_input_tokens=packet.projected_input_tokens,
                            input_token_limit=packet.input_token_limit)
            dispatched = time.monotonic()
            turn = self._rpc("turn/start", {"threadId": thread, "input": inputs, "outputSchema": schema,
                                           "approvalPolicy": "never", "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                                           "model": choice.model, "effort": choice.reasoning or None,
                                           "serviceTierForTurn": choice.service_tier},
                             token, deadline, deferred)["turn"]["id"]
            text, preview, usage, first_answer = "", "", {}, False
            context_window = None
            parser = (lambda _: "") if prepare_only else getattr(progress, "preview_parser", string_preview)
            while True:
                event = deferred.pop(0) if deferred else self._next(token, deadline)
                params = event.get("params", {})
                method = event.get("method")
                if method == "otsc/largeEvent":
                    record_progress(progress, "provider_large_event", **params)
                    continue
                if method == "account/rateLimits/updated":
                    limits = params.get("rateLimits", {})
                    for window in ("primary", "secondary"):
                        quota = limits.get(window) or {}
                        if isinstance(quota.get("usedPercent"), (int, float)):
                            record_progress(progress, "provider_quota", quota_limit_id=limits.get("limitId", "codex"),
                                            quota_window=window, quota_used_percent=quota["usedPercent"],
                                            quota_window_minutes=quota.get("windowDurationMins"), quota_resets_at=quota.get("resetsAt"))
                    continue
                if params.get("threadId") != thread or params.get("turnId", turn) != turn:
                    continue
                if method in {"item/started", "item/completed"}:
                    item = params.get("item", {})
                    if item.get("type") not in {"userMessage", "agentMessage", "reasoning", "plan", "contextCompaction"}:
                        raise RuntimeError("Unexpected Codex tool action was blocked")
                    if method == "item/completed" and item.get("type") == "agentMessage":
                        new_text = item.get("text", text)
                        text_changed = new_text != text
                        text = new_text
                    else:
                        text_changed = False
                elif method == "item/agentMessage/delta":
                    delta = params.get("delta", "")
                    if delta and not first_answer:
                        first_answer = True
                        record_progress(progress, "provider_first_answer", first_answer_ms=round((time.monotonic() - dispatched) * 1000),
                                        setup_ms=round((dispatched - started) * 1000), preparation=prepare_only)
                    text_changed = bool(delta)
                    text += delta
                elif method == "thread/tokenUsage/updated":
                    counters = params.get("tokenUsage", {})
                    usage = counters.get("last") or {}
                    if isinstance(counters.get("modelContextWindow"), int):
                        context_window = counters["modelContextWindow"]
                    text_changed = False
                elif method == "turn/completed":
                    ended = params["turn"]
                    if ended.get("status") != "completed":
                        raise RuntimeError("Codex turn did not complete: " + redact(str(ended.get("error") or ended.get("status")))[:500])
                    break
                else:
                    text_changed = False
                if not text_changed:
                    continue
                oversized = len(text) > 200000
                if oversized:
                    text = text[:200000]
                current = parser(text)
                if current and current != preview:
                    preview = current
                    progress("Draft: " + preview)
                if oversized:
                    from otsc.provider_status import ResponseIncomplete

                    raise ResponseIncomplete("Codex response exceeded the app's size limit; received text remains available.")
            token.check()
            if usage:
                record_progress(progress, "provider_usage", model_context_window=context_window, **{target: usage[key] for key, target in
                                (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"), ("cachedInputTokens", "cached_tokens"))
                                if isinstance(usage.get(key), int)})
            result = decode_json(text)
            if prepare_only:
                decision = result.get("decision", result)
                inactive = decision.get("answer_needed") is False or result.get("needed") is False
                if not inactive or result.get("outputs") or result.get("response") or result.get("visual") or result.get("reply"):
                    raise RuntimeError("Context preparation returned an unexpected assistance proposal")
                self.conversation.reference_sent = True
                self.conversation.prepared = True
                self.conversation.account(packet.projected_input_tokens - len(packet.current.encode()) + len(request_body.encode()),
                                          text, usage.get("inputTokens"), usage.get("outputTokens"), context_window,
                                          output_reserve=packet.output_reserve)
                record_progress(progress, "context_prepared", duration_ms=round((time.monotonic() - started) * 1000))
            elif packet.reusable:
                self.conversation.commit(packet, text, input_tokens=usage.get("inputTokens"),
                                         output_tokens=usage.get("outputTokens"), model_window=context_window,
                                         keep_history=False)
            if not packet.reusable:
                if type(context_window) is int and context_window > 0:
                    self.conversation.model_window = context_window
                self._rpc("thread/unsubscribe", {"threadId": thread}, token, deadline, [])
                self.conversation_thread = None
            self.identity = None
            return result, text
        except Exception as error:
            message = str(error).lower()
            if "401" in message or "authentication" in message or "not logged in" in message:
                remember_failure(provider_identity(choice), 401)
            elif "402" in message or "insufficient_quota" in message:
                remember_failure(provider_identity(choice), 402)
            elif "429" in message or "rate limit" in message:
                remember_failure(provider_identity(choice), 429)
            self.close()
            raise
        finally:
            if self.warmup_token is token:
                self.warmup_token = None
            self.identity = None
            self.lock.release()


_servers = {}
_servers_lock = threading.Lock()


def server_for(lane, scope=""):
    with _servers_lock:
        # Fixed worker roles bound resource use; no arbitrary model-keyed pool.
        key = lane if lane in {"quick", "deep", "visual", "ocr", "context_builder", "planner", "interviewer", "screen_filter", "audio_filter", "annotation_repair"} else "deep"
        scope = {"low": "fast", "medium": "preferred"}.get(scope, scope)
        if scope in {"fast", "preferred"} and key in {"quick", "deep", "planner", "annotation_repair"}:
            key = (key, scope)
        if key not in _servers:
            _servers[key] = CodexServer()
        return _servers[key]


def close_servers():
    with _servers_lock:
        servers = list(_servers.values())
        _servers.clear()
    for server in servers:
        server.close(wait=False)
    with _cleanup_lock:
        pending = list(_cleanup_threads)
    deadline = time.monotonic() + 3
    for worker in pending:
        worker.join(timeout=max(0, deadline - time.monotonic()))


atexit.register(close_servers)
