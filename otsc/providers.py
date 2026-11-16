"""Provider adapters with cancellable streaming and a common validated response."""

import asyncio
import base64
import copy
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import quote

import httpx

from otsc.models import decode_json, response_schema
from otsc.privacy import app_directory, redact
from otsc.prompts import SYSTEM, build_prompt
from otsc.provider_status import ResponseIncomplete, check_provider, provider_identity, remember_failure
from otsc.request_context import CONTEXT_GUIDANCE, Conversation, native_schema, request_lane
from otsc.settings import Credentials, ModelChoice
from otsc.telemetry import digest, record_progress
from otsc.workspace import verified_from_snapshot

_contexts = {}
_contexts_lock = threading.Lock()


class HTTPContext:
    def __init__(self):
        self.lock = threading.Lock()
        self.conversation = Conversation()
        self.credential_identity = None
        self.warmup_token = None


def modern_anthropic(model):
    return bool(re.match(r"claude-(?:haiku|sonnet|opus|fable|mythos)-(?:5|4-[5-9])", model))


def explicit_openai_cache(model):
    return bool(re.match(r"gpt-(?:6|5\.[6-9])", model))


def deepinfra_claude(choice):
    return (choice.provider == "compatible" and choice.endpoint() == "https://api.deepinfra.com/v1/openai"
            and choice.model.startswith("anthropic/") and modern_anthropic(choice.model.removeprefix("anthropic/")))


def conversation_messages(prompt, packet=None, history=()):
    messages = []
    if packet and packet.reference:
        messages.append({"role": "user", "content": "REFERENCE\n" + packet.reference})
    for question, answer in history:
        messages.extend([{"role": "user", "content": "CURRENT\n" + question},
                         {"role": "assistant", "content": answer}])
    message = (("CURRENT\n" if packet.data is not None else "") + packet.current) if packet else prompt
    messages.append({"role": "user", "content": message})
    return messages


def latest_image(snapshot, enabled):
    if not enabled:
        return None
    for item in reversed(snapshot.observations):
        if item.image_path:
            # The private original can contain text removed from the reading.
            # Do not let vision bypass the captured-evidence filter.
            if item.capture_filter_version:
                return None
            path = Path(item.image_path)
            root = (app_directory() / "captures").resolve()
            if (
                not path.is_symlink()
                and path.resolve().is_relative_to(root)
                and path.exists()
                and path.stat().st_size < 8_000_000
            ):
                return base64.b64encode(path.read_bytes()).decode()
            break
    return None


def make_request(choice, prompt, key, image_data=None, *, lane="deep", schema=None, system=SYSTEM, packet=None, history=()):
    schema = response_schema(lane) if schema is None else schema
    provider, root = choice.provider, choice.endpoint()
    if not choice.model.strip():
        raise ValueError(f"Choose a model for {provider} in Settings")
    if not root:
        raise ValueError("Set the API base URL, including /v1 where required")
    headers = {"Content-Type": "application/json"}
    if packet and packet.data is not None:
        system += CONTEXT_GUIDANCE
    if deepinfra_claude(choice):
        # This gateway can return a valid JSON object while omitting required
        # schema fields. Supply the contract explicitly as well as response_format.
        system += "\n\nRESPONSE SCHEMA\n" + json.dumps(schema, separators=(",", ":"))
    messages = conversation_messages(prompt, packet, history)
    if provider == "openai":
        headers["Authorization"] = "Bearer " + key
        content = [{"type": "input_text", "text": messages[-1]["content"]}]
        if image_data:
            content.append({"type": "input_image", "image_url": "data:image/png;base64," + image_data})
        body = {
            "model": choice.model,
            "instructions": system,
            "input": [*copy.deepcopy(messages[:-1]), {"role": "user", "content": content}],
            "stream": True,
            "store": False,
            "max_output_tokens": choice.max_tokens,
            "text": {"format": {"type": "json_schema", "name": "assistance", "strict": True, "schema": schema}},
        }
        if choice.reasoning:
            body["reasoning"] = {"effort": choice.reasoning}
        if packet and packet.reference and explicit_openai_cache(choice.model):
            body["prompt_cache_options"] = {"mode": "explicit"}
            body["input"][0]["content"] = [{"type": "input_text", "text": messages[0]["content"],
                                           "prompt_cache_breakpoint": {"mode": "explicit"}}]
            if packet.reusable and not image_data:
                content[0]["prompt_cache_breakpoint"] = {"mode": "explicit"}
        return root + "/responses", headers, body
    if provider == "gemini":
        headers["x-goog-api-key"] = key
        contents = []
        for message in messages:
            role = "model" if message.get("role") == "assistant" else "user"
            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].append({"text": message["content"]})
            else:
                contents.append({"role": role, "parts": [{"text": message["content"]}]})
        if image_data:
            contents[-1]["parts"].append({"inline_data": {"mime_type": "image/png", "data": image_data}})
        generation_config = {
            "maxOutputTokens": choice.max_tokens,
            "responseMimeType": "application/json",
            "responseJsonSchema": native_schema(schema),
        }
        level = choice.reasoning.strip().lower()
        if level in {"minimal", "low", "medium", "high"}:
            generation_config["thinkingConfig"] = {"thinkingLevel": level.upper()}
        elif level in {"none", "off"}:
            generation_config["thinkingConfig"] = {"thinkingBudget": 0}
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": contents,
            "generationConfig": generation_config,
        }
        model = quote(choice.model.removeprefix("models/"), safe="")
        return root + f"/models/{model}:streamGenerateContent?alt=sse", headers, body
    if provider == "anthropic":
        headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        native = modern_anthropic(choice.model)
        content = [{"type": "text", "text": messages[-1]["content"]}]
        if image_data:
            content.append(
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": image_data}}
            )
        body = {
            "model": choice.model,
            "system": system,
            "messages": [*copy.deepcopy(messages[:-1]), {"role": "user", "content": content}],
            "max_tokens": choice.max_tokens,
            "stream": True,
            "tools": [
                {
                    "name": "submit_assistance",
                    "description": "Return the task assistance to the desktop app.",
                    "input_schema": schema,
                    "eager_input_streaming": True,
                }
            ],
            "tool_choice": {"type": "tool", "name": "submit_assistance"},
        }
        if native:
            body.pop("tools")
            body.pop("tool_choice")
            body["output_config"] = {"format": {"type": "json_schema", "schema": native_schema(schema)}}
            if choice.reasoning == "none":
                body["thinking"] = {"type": "disabled"}
            elif choice.reasoning:
                body["output_config"]["effort"] = choice.reasoning
            if packet and packet.reference:
                body["messages"][0]["content"] = [{"type": "text", "text": messages[0]["content"],
                                                   "cache_control": {"type": "ephemeral"}}]
                if packet.reusable:
                    body["cache_control"] = {"type": "ephemeral"}
        return root + "/messages", headers, body
    if key:
        headers["Authorization"] = "Bearer " + key
    content = messages[-1]["content"]
    if image_data:
        content = [
            {"type": "text", "text": content},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + image_data}},
        ]
    body = {
        "model": choice.model,
        "messages": [{"role": "system", "content": system}, *messages[:-1], {"role": "user", "content": content}],
        "stream": True,
        "max_completion_tokens": choice.max_tokens,
        "response_format": {"type": "json_object"},
    }
    if choice.reasoning:
        body["reasoning_effort"] = choice.reasoning
    if deepinfra_claude(choice):
        body["max_tokens"] = body.pop("max_completion_tokens")
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "assistance", "strict": True, "schema": schema}}
        body["stream_options"] = {"include_usage": True}
        if packet and packet.reusable:
            body["prompt_cache_key"] = "otsc-" + digest(packet.scope)
            if packet.reference:
                body["messages"][1]["cache_control"] = {"type": "ephemeral"}
            body["messages"][-1]["cache_control"] = {"type": "ephemeral"}
    return root + "/chat/completions", headers, body


async def sse_events(lines):
    data = []
    async for line in lines:
        if not line:
            if data:
                yield "\n".join(data)
                data = []
        elif line.startswith("data:"):
            data.append(line[5:].lstrip())
    if data:
        yield "\n".join(data)


def event_text(provider, event):
    if event.get("type") == "response.incomplete":
        raise ResponseIncomplete("The provider stopped before completing the response.")
    if event.get("error") or event.get("type") in {"error", "response.failed"}:
        raise RuntimeError("Model did not complete its response: " + redact(json.dumps(event))[:350])
    if provider == "openai":
        if event.get("type") == "response.output_text.delta":
            return event["delta"] if isinstance(event.get("delta"), str) else ""
        if event.get("type") == "response.refusal.delta":
            raise RuntimeError("The model declined this request")
    elif provider == "gemini":
        return "".join(
            p.get("text", "")
            for c in event.get("candidates", [])
            if isinstance(c.get("content"), dict) and isinstance(c["content"].get("parts"), list)
            for p in c["content"]["parts"]
            if isinstance(p, dict) and isinstance(p.get("text"), str) and not p.get("thought")
        )
    elif provider == "anthropic":
        delta = event.get("delta", {})
        delta = delta if isinstance(delta, dict) else {}
        if delta.get("type") == "input_json_delta":
            return delta["partial_json"] if isinstance(delta.get("partial_json"), str) else ""
        if delta.get("type") == "text_delta":
            return delta["text"] if isinstance(delta.get("text"), str) else ""
        if delta.get("stop_reason") == "max_tokens":
            raise ResponseIncomplete("The response reached its token limit, including thinking and annotations; increase the API output limit in Settings.")
    else:
        for item in event.get("choices", []):
            delta = item.get("delta")
            content = delta.get("content") if isinstance(delta, dict) else ""
            content = content if isinstance(content, str) else ""
            if item.get("finish_reason") == "length":
                # The caller records a last content fragment before raising.
                if content:
                    return content
                raise ResponseIncomplete("The response reached its token limit; increase the API output limit in Settings.")
            return content
    return ""


def summary_preview(text):
    match = re.search(r'"summary"\s*:\s*("(?:[^"\\]|\\.)*")', text)
    if match:
        try:
            return json.loads(match.group(1))[:1000]
        except ValueError:
            pass
    return ""


class HTTPProvider:
    def __init__(self, choice: ModelChoice, credentials=None, *, transport=None, transport_scope=""):
        self.choice = choice.model_copy(deep=True)
        self.credentials = credentials or Credentials()
        self.transport = transport
        self.transport_scope = transport_scope
        self.last_raw_response = None
        self.last_raw_text = ""
        self.local_contexts = {} if transport is not None else None

    def context_for(self, lane):
        scope = {"low": "fast", "medium": "preferred"}.get(self.transport_scope, self.transport_scope)
        if scope in {"fast", "preferred"}:
            lane = (lane, scope)
        with _contexts_lock:
            contexts = self.local_contexts if self.local_contexts is not None else _contexts
            if lane not in contexts:
                contexts[lane] = HTTPContext()
            return contexts[lane]

    def invalidate_context(self, snapshot, lane):
        state = self.context_for(lane)
        with state.lock:
            if state.conversation.belongs_to(snapshot):
                state.conversation.clear()

    def prepare_context(self, snapshot, lane, token, progress, *, schema, system, prompt):
        supported = (self.choice.provider == "anthropic" and modern_anthropic(self.choice.model)
                     or self.choice.provider == "openai" and explicit_openai_cache(self.choice.model)
                     or deepinfra_claude(self.choice))
        if supported and self.choice.prepare_context:
            self._generate(snapshot, lane, token, progress, schema=schema, system=system, prompt=prompt, prepare_only=True)

    def generate(self, snapshot, lane, token, progress):
        files = verified_from_snapshot(snapshot)
        raw = self.generate_json(
            snapshot,
            lane,
            token,
            progress,
            schema=response_schema(lane),
            system=SYSTEM,
            prompt=build_prompt(snapshot, lane, verified_files=files),
        )
        self.last_raw_response = raw
        from otsc.delivery import prepare_response

        return prepare_response(raw, snapshot, lane, token, progress, provider=self)

    def generate_json(self, snapshot, lane, token, progress, *, schema, system, prompt):
        return self._generate(snapshot, lane, token, progress, schema=schema, system=system, prompt=prompt)

    def _generate(self, snapshot, lane, token, progress, *, schema, system, prompt, prepare_only=False):
        role = request_lane(lane, schema)
        state = self.context_for(role)
        if prepare_only:
            if not state.lock.acquire(blocking=False):
                return None
            state.warmup_token = token
        else:
            if state.warmup_token:
                state.warmup_token.cancel()
            while not state.lock.acquire(timeout=.1):
                token.check()
        try:
            return self._locked_generate(state, snapshot, role, token, progress, schema=schema,
                                         system=system, prompt=prompt, prepare_only=prepare_only)
        except Exception:
            state.conversation.clear()
            raise
        finally:
            if state.warmup_token is token:
                state.warmup_token = None
            state.lock.release()

    def _locked_generate(self, state, snapshot, lane, token, progress, *, schema, system, prompt, prepare_only=False):
        key = self.credentials.get(self.choice, "deep" if lane in {"visual", "interviewer", "annotation_repair"} else lane)
        if not key and self.choice.provider != "compatible":
            raise ValueError(f"Add the {lane} {self.choice.provider} API key in Settings")
        identity = provider_identity(self.choice, key, self.transport)
        check_provider(identity)
        if state.credential_identity != identity:
            state.conversation.clear()
            state.credential_identity = identity
        picture = latest_image(snapshot, self.choice.send_images)
        # Generic/legacy adapters keep the current snapshot authoritative and
        # benefit from a stable prefix without assuming a replayable native history.
        retained = (self.choice.provider == "openai" or self.choice.provider == "anthropic" and modern_anthropic(self.choice.model)
                    or deepinfra_claude(self.choice))
        choice = self.choice.model_copy(update={"reuse_context": self.choice.reuse_context and retained})
        packet = state.conversation.prepare(snapshot, choice, lane, system, schema, prompt, picture=picture or False)
        if hasattr(progress, "context_sources"):
            progress.context_sources(packet.source_ids)
        if not packet.include_picture:
            picture = None
        if prepare_only:
            if not packet.reference or state.conversation.prepared:
                return None
            packet.current = '{"request_kind":"prepare_context"}'
        if self.choice.provider in {"groq", "compatible"} and not deepinfra_claude(self.choice) and "\n\nRESPONSE SCHEMA\n" not in prompt:
            # JSON-object-only endpoints also need the dynamically chosen contract.
            prompt += "\n\nRESPONSE SCHEMA\n" + json.dumps(schema)
            packet.current += "\n\nRESPONSE SCHEMA\n" + json.dumps(schema)
        url, headers, body = make_request(
            self.choice,
            prompt,
            key,
            picture,
            lane=lane,
            schema=schema,
            system=system,
            packet=packet,
            history=state.conversation.history,
        )
        if prepare_only:
            if self.choice.provider == "openai":
                body["prompt_cache_options"] = {"mode": "explicit", "prewarm": True}
                body["input"] = body["input"][:1]
                body["stream"] = False
            elif self.choice.provider == "anthropic":
                body["max_tokens"] = 1
                body.pop("cache_control", None)  # Warm only the stable explicit boundary.
        text, preview = "", ""
        usage = {}
        blocks = {}
        first_answer = False
        completed = False
        stopped_for_length = False
        started = time.monotonic()
        record_progress(
            progress,
            "provider_request",
            provider=self.choice.provider,
            model=self.choice.model,
            prompt_hash=digest(system + prompt),
            schema_hash=digest(schema),
            conversation_turns=state.conversation.turns,
            context_action=packet.reset_reason or "reused",
            preparation=prepare_only,
            projected_input_tokens=packet.projected_input_tokens,
            input_token_limit=packet.input_token_limit,
        )
        async def receive():
            nonlocal text, preview, first_answer, completed, stopped_for_length
            loop, task = asyncio.get_running_loop(), asyncio.current_task()
            token.on_cancel(lambda: loop.call_soon_threadsafe(task.cancel) if not loop.is_closed() else None)
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(90, connect=15), transport=self.transport, follow_redirects=False
            ) as client:
                token.check()
                async with client.stream("POST", url, headers=headers, json=body) as stream:
                    if stream.status_code >= 300:
                        message = (await stream.aread()).decode(errors="replace")[:1200]
                        remember_failure(identity, stream.status_code, stream.headers.get("retry-after"))
                        raise RuntimeError(f"{self.choice.provider} HTTP {stream.status_code}: {redact(message)[:500]}")
                    if prepare_only and self.choice.provider == "openai":
                        event = json.loads(await stream.aread())
                        usage.update(event_usage(self.choice.provider, event))
                        state.conversation.prepared = True
                        record_progress(progress, "context_prepared", duration_ms=round((time.monotonic()-started)*1000))
                        return None
                    if not prepare_only:
                        progress("Connected; preparing assistance…")
                    async for raw in sse_events(stream.aiter_lines()):
                        token.check()
                        if raw == "[DONE]":
                            completed = True
                            break
                        try:
                            event = json.loads(raw)
                        except (ValueError, RecursionError):
                            record_progress(progress, "stream_event_ignored", reason="invalid_json")
                            continue
                        if not isinstance(event, dict):
                            record_progress(progress, "stream_event_ignored", reason="non_object")
                            continue
                        for field in ("choices", "candidates"):
                            values = event.get(field, [])
                            event[field] = [item for item in values if isinstance(item, dict)] if isinstance(values, list) else []
                        usage.update(event_usage(self.choice.provider, event))
                        kind = event.get("type") if isinstance(event.get("type"), str) else ""
                        event["type"] = kind
                        delta = event.get("delta", {})
                        delta = delta if isinstance(delta, dict) else {}
                        if self.choice.provider == "anthropic":
                            index = event.get("index", 0)
                            if not isinstance(index, int) or not 0 <= index < 1000:
                                record_progress(progress, "stream_event_ignored", reason="invalid_block_index")
                                continue
                            if kind == "content_block_start":
                                block = event.get("content_block")
                                if isinstance(block, dict) and index not in blocks:
                                    blocks[index] = copy.deepcopy(block)
                                    for field in ("text", "thinking"):
                                        if field in blocks[index] and not isinstance(blocks[index][field], str):
                                            blocks[index][field] = ""
                            if kind == "content_block_delta":
                                if delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                                    block = blocks.setdefault(index, {"type": "text"})
                                    block["text"] = (block.get("text") if isinstance(block.get("text"), str) else "") + delta["text"]
                                elif delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
                                    block = blocks.setdefault(index, {"type": "thinking"})
                                    block["thinking"] = (block.get("thinking") if isinstance(block.get("thinking"), str) else "") + delta["thinking"]
                                elif delta.get("type") == "signature_delta" and isinstance(delta.get("signature"), str):
                                    blocks.setdefault(index, {"type": "thinking", "thinking": ""})["signature"] = delta.get("signature", "")
                        length = (delta.get("stop_reason") == "max_tokens"
                                  or any(item.get("finish_reason") == "length" for item in event.get("choices", []))
                                  or kind == "response.incomplete"
                                  or any(c.get("finishReason") == "MAX_TOKENS" for c in event.get("candidates", [])))
                        if length:
                            stopped_for_length = True
                            content = "".join(item["delta"]["content"] for item in event.get("choices", [])
                                              if isinstance(item.get("delta"), dict) and isinstance(item["delta"].get("content"), str))
                            if self.choice.provider == "gemini":
                                content = event_text(self.choice.provider, event)
                        else:
                            content = event_text(self.choice.provider, event)
                        if content and not first_answer:
                            first_answer = True
                            record_progress(progress, "provider_first_answer", first_answer_ms=round((time.monotonic()-started)*1000), preparation=prepare_only)
                        text += content
                        oversized = len(text) > 200000
                        if oversized:
                            text = text[:200000]
                        current = "" if prepare_only else getattr(progress, "preview_parser", summary_preview)(text)
                        if current and current != preview:
                            preview = current
                            progress("Draft: " + preview)
                        if oversized:
                            raise ResponseIncomplete("The response exceeded the app's size limit; received text remains available.")
                        if kind in {"message_stop", "response.completed"}:
                            completed = True
                        if any(item.get("finish_reason") in ("stop", "tool_calls") for item in event.get("choices", [])):
                            completed = True
                        if self.choice.provider == "gemini" and any(c.get("finishReason") for c in event.get("candidates", [])):
                            completed = True
        try:
            asyncio.run(receive())
        except asyncio.CancelledError as error:
            token.check()
            raise ResponseIncomplete("The provider connection was cancelled before completion.") from error
        except httpx.TransportError as error:
            token.check()
            if text:
                raise ResponseIncomplete("The connection ended before the response completed. A received code draft may still be available.") from error
            raise
        finally:
            self.last_raw_text = text
            if usage:
                record_progress(progress, "provider_usage", **usage)
        token.check()
        if prepare_only:
            if deepinfra_claude(self.choice):
                if stopped_for_length or not completed:
                    raise ResponseIncomplete("Context preparation did not finish.")
                value = decode_json(text)
                decision = value.get("decision", value)
                inactive = decision.get("answer_needed") is False or value.get("needed") is False
                if not inactive or value.get("outputs") or value.get("response") or value.get("visual"):
                    raise RuntimeError("Context preparation returned an unexpected assistance proposal")
            state.conversation.prepared = True
            record_progress(progress, "context_prepared", duration_ms=round((time.monotonic()-started)*1000))
            return None
        if stopped_for_length:
            raise ResponseIncomplete("The response reached its output limit, including thinking and annotations. Increase the API output limit in Settings.")
        if not completed and not text:
            raise ResponseIncomplete("The provider ended without a completed response.")
        try:
            result = decode_json(text)
        except ValueError as error:
            if not completed:
                raise ResponseIncomplete("The stream ended before a complete JSON response was received.") from error
            raise
        assistant = [blocks[i] for i in sorted(blocks)] if self.choice.provider == "anthropic" and blocks else text
        if isinstance(assistant, list) and "".join(block.get("text", "") for block in assistant if block.get("type") == "text") != text:
            # Malformed or misindexed block metadata must not truncate the
            # assistant turn supplied to the next request.
            assistant = text
        state.conversation.commit(packet, text, assistant=assistant, input_tokens=usage.get("input_tokens"),
                                  output_tokens=usage.get("output_tokens"), model_window=usage.get("model_context_window"))
        return result


def event_usage(provider, event):
    if provider == "gemini":
        source = event.get("usageMetadata", {})
        mapping = {
            "promptTokenCount": "input_tokens",
            "candidatesTokenCount": "output_tokens",
            "cachedContentTokenCount": "cached_tokens",
        }
    else:
        source = event.get("usage")
        if not isinstance(source, dict):
            source = next((event[name]["usage"] for name in ("response", "message", "x_groq")
                           if isinstance(event.get(name), dict) and isinstance(event[name].get("usage"), dict)), {})
        mapping = {
            "input_tokens": "input_tokens",
            "prompt_tokens": "input_tokens",
            "output_tokens": "output_tokens",
            "completion_tokens": "output_tokens",
            "model_context_window": "model_context_window",
            "cached_input_tokens": "cached_tokens",
        }
    source = source if isinstance(source, dict) else {}
    result = {
        target: source[key]
        for key, target in mapping.items()
        if isinstance(source.get(key), int) and not isinstance(source[key], bool) and 0 <= source[key] <= 10**12
    }
    details = (source.get("input_tokens_details") or source.get("prompt_tokens_details") or {}) if provider != "gemini" else {}
    details = details if isinstance(details, dict) else {}
    if provider != "gemini":
        cached = source.get("cache_read_input_tokens", details.get("cached_tokens"))
        written = source.get("cache_creation_input_tokens", details.get("cache_write_tokens"))
        output_details = source.get("output_tokens_details") or source.get("completion_tokens_details") or {}
        output_details = output_details if isinstance(output_details, dict) else {}
        thinking = output_details.get("thinking_tokens", output_details.get("reasoning_tokens"))
        for name, value in (("cached_tokens", cached), ("cache_write_tokens", written), ("thinking_tokens", thinking)):
            if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                result[name] = value
        if provider == "anthropic" and "input_tokens" in result and (cached is not None or written is not None):
            result["input_tokens"] += sum(value for value in (cached, written) if isinstance(value, int) and not isinstance(value, bool) and value >= 0)
    return result


class DisabledProvider:
    def generate(self, snapshot, lane, token, progress):
        from otsc.scheduler import Cancelled

        raise Cancelled()


def invalidate_provider_context(provider, snapshot, lane):
    """Rejected proposals must not become retained model conversation state."""
    seen = set()
    while id(provider) not in seen:
        seen.add(id(provider))
        base = getattr(provider, "__dict__", {}).get("base")
        if base is None:
            break
        provider = base
    invalidate = getattr(type(provider), "invalidate_context", None)
    if callable(invalidate):
        invalidate(provider, snapshot, lane)


def reset_provider_contexts():
    from otsc.codex_server import close_servers

    close_servers()
    with _contexts_lock:
        _contexts.clear()


def provider_for(choice, credentials, *, transport_scope=""):
    if choice.provider == "disabled":
        return DisabledProvider()
    if choice.provider == "codex":
        from otsc.codex import CodexProvider

        return CodexProvider(choice, transport_scope=transport_scope)
    return HTTPProvider(choice, credentials, transport_scope=transport_scope)
