"""Extract only a named JSON string, including its safely decoded partial prefix."""

import json
import re


def _field_start(text, key, start=0):
    decoder = json.JSONDecoder()
    index = start
    try:
        while index < len(text) and text[index].isspace():
            index += 1
        if index >= len(text) or text[index] != "{":
            return None
        index += 1
        while index < len(text):
            while index < len(text) and (text[index].isspace() or text[index] == ","):
                index += 1
            name, index = decoder.raw_decode(text, index)
            if not isinstance(name, str):
                return None
            while index < len(text) and text[index].isspace():
                index += 1
            if index >= len(text) or text[index] != ":":
                return None
            index += 1
            while index < len(text) and text[index].isspace():
                index += 1
            if name == key:
                return index
            _, index = decoder.raw_decode(text, index)
    except (ValueError, IndexError):
        return None
    return None


def _path_start(text, path):
    start = 0
    for key in path:
        if isinstance(key, int):
            while start < len(text) and text[start].isspace():
                start += 1
            if start >= len(text) or text[start] != "[" or key < 0:
                return None
            start += 1
            try:
                for _ in range(key):
                    while start < len(text) and text[start].isspace():
                        start += 1
                    _, start = json.JSONDecoder().raw_decode(text, start)
                    while start < len(text) and text[start].isspace():
                        start += 1
                    if text[start] != ",":
                        return None
                    start += 1
            except (ValueError, IndexError):
                return None
            while start < len(text) and text[start].isspace():
                start += 1
        else:
            start = _field_start(text, key, start)
        if start is None:
            return None
    return start


def completed_field(text, key):
    start = _path_start(text, (key,) if isinstance(key, str) else key)
    if start is not None:
        try:
            return json.JSONDecoder().raw_decode(text, start)[0]
        except ValueError:
            pass
    return None


def string_preview(text, path=("summary",), *, limit=1000):
    start = _path_start(text, path)
    if start is None:
        return ""
    return _string_prefix(text, start, limit)


def _string_prefix(text, start, limit):
    if start >= len(text) or text[start] != '"':
        return ""
    result, index = [], start + 1
    while index < len(text) and len(result) < limit:
        char = text[index]
        if char == '"':
            break
        if char == "\\":
            length = 6 if index + 1 < len(text) and text[index + 1] == "u" else 2
            escaped = text[index:index + length]
            if len(escaped) < length:
                break
            try:
                result.append(json.loads('"' + escaped + '"'))
            except ValueError:
                break
            index += length
        elif ord(char) < 32:
            break
        else:
            result.append(char)
            index += 1
    if result and len(result[-1]) == 1 and 0xD800 <= ord(result[-1]) <= 0xDBFF:
        result.pop()  # An incomplete surrogate pair must wait for its next delta.
    return "".join(result).encode("utf-16", errors="surrogatepass").decode("utf-16", errors="replace")


_BOOKKEEPING = frozenset({"decision", "plan", "_assistance_plan", "reason", "answer_reason", "reasoning", "thinking",
                          "analysis", "source_id", "source_ids", "output_sources", "observed_files", "annotations",
                          "task", "summary", "title", "key", "id", "language", "path", "basis", "artifact_effect", "action",
                          "answer_needed", "needed", "reuse_previous", "kind", "nodes", "edges", "asset_id", "sha256"})


def json_stream_text(text):
    """Recognize an object, array, quoted value or JSON fence during generation."""
    value = text.lstrip()
    if value.startswith("```"):
        match = re.match(r"```(?:json)?[ \t]*\n", value, re.IGNORECASE)
        if match:
            value = value[match.end():].lstrip()
        elif "\n" not in value and ("```json".startswith(value.lower()) or value.lower().startswith("```json")):
            return ""
        else:
            return None
    return value if value.startswith(("{", "[", '"')) else None


def content_preview(text, *, limit=200000, _depth=0):
    """Read the first deliverable value from incomplete, unfamiliar JSON layouts.

    Keep protocol/planning fields out of the pane. This is display extraction,
    not a schema validator; closing braces are not required to show received text.
    """
    document = json_stream_text(text)
    if document is None or not document or _depth > 3:
        return None
    decoder = json.JSONDecoder()

    def space(index):
        while index < len(document) and document[index].isspace():
            index += 1
        return index

    def walk(index, path, depth):
        index = space(index)
        if index >= len(document) or depth > 64:
            return None
        if path and path[-1] in _BOOKKEEPING:
            try:
                return decoder.raw_decode(document, index)[1]
            except (ValueError, RecursionError):
                return None
        opening = document[index]
        if opening in "{[":
            closing = "}" if opening == "{" else "]"
            index, position = space(index+1), 0
            while index < len(document) and document[index] != closing:
                if opening == "{":
                    try:
                        key, index = decoder.raw_decode(document, index)
                    except (ValueError, RecursionError):
                        return None
                    index = space(index)
                    if not isinstance(key, str) or index >= len(document) or document[index] != ":":
                        return None
                    index = space(index+1)
                else:
                    key = position
                index = yield from walk(index, (*path, key), depth+1)
                if index is None:
                    return None
                index = space(index)
                if index < len(document) and document[index] == ",":
                    index = space(index+1)
                    position += 1
                elif index >= len(document) or document[index] != closing:
                    return None
            return index+1 if index < len(document) else None
        try:
            value, end = decoder.raw_decode(document, index)
            complete = True
        except (ValueError, RecursionError):
            if opening != '"':
                return None
            value, end, complete = _string_prefix(document, index, limit), None, False
        if isinstance(value, str):
            nested = content_preview(value, limit=limit, _depth=_depth+1)
            if nested:
                yield {**nested, "path": (*path, *nested["path"]), "complete": complete and nested["complete"]}
            elif value and (json_stream_text(value) is None or path and path[-1] in {"content", "text", "code", "data_json", "value_json"}):
                yield {"content": value[:limit], "path": path, "complete": complete}
        elif not (value is None and (path == ("response",) or len(path) == 3 and path[0] == "outputs"
                                     and isinstance(path[1], int) and path[-1] in {"text", "code", "image", "data_json", "value_json"})):
            # Unused envelope payloads are null, not a completed deliverable.
            # A null inside actual task data (or at the root) remains data.
            yield {"content": json.dumps(value, ensure_ascii=False)[:limit], "path": path, "complete": complete}
        return end

    candidate = next(walk(0, (), 0), None)
    if candidate:
        names = [name for name in candidate["path"] if isinstance(name, str)]
        generic = {"response", "outputs", "artifacts", "conversation", "text", "content", "code", "data_json", "value_json"}
        key = next((name for name in reversed(names) if name not in generic), "answer")
        candidate.update(key=key, title=key.replace("_", " ").capitalize(),
                         presentation="code" if "code" in names else "text")
    return candidate
