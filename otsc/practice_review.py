"""Local, question-by-question practice review. No scoring or model calls."""

import hashlib
import json
import time
from html import escape
from pathlib import Path

from otsc.practice import practice_directory
from otsc.privacy import app_directory, atomic_private_write

LANES = {"quick": "Say", "deep": "Code & Answers", "visual": "Visual planning"}


def collect_records(state, memory, directory=None):
    directory = Path(directory) if directory else app_directory() / "sessions"
    records, warnings = [], []
    for session_id in state.session_ids:
        path = directory / ("session-" + session_id + ".jsonl")
        if not path.exists() or path.is_symlink():
            continue
        try:
            with path.open() as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue  # A final append may still be in progress.
                    if not isinstance(row, dict) or row.get("session_id") != session_id:
                        continue
                    data, event = row.get("data"), row.get("event")
                    if not isinstance(data, dict):
                        continue
                    if event == "practice":
                        if data.get("run_id") == state.run_id:
                            records.append(data)
                    elif event in {"observation", "output", "partial_output"}:
                        at = data.get("at", row.get("at", 0))
                        if state.started_at <= at <= (state.finished_at or float("inf")):
                            records.append({"event": event, "at": at, "data": data})
        except (OSError, UnicodeError):
            warnings.append("One session archive could not be read; available records are included.")
    records.extend(memory)
    unique = {}
    for row in records:
        event, data = row.get("event"), row.get("data", {})
        if not isinstance(data, dict):
            continue
        if event in {"observation", "output"}:
            key = event, data.get("id")
        elif event == "partial_output":
            key = event, data.get("request_id"), data.get("lane"), hashlib.sha256(data.get("content", "").encode()).hexdigest()
        else:
            key = event, row.get("id")
        unique[key] = row
    records = sorted(unique.values(), key=lambda r: r.get("at", 0))
    requests = {r["data"]["request_id"]: r["question_id"] for r in records
                if r.get("question_id") and r["data"].get("request_id")}
    for row in records:
        row = row.copy()
        data = row["data"]
        request_id = data.get("request_id", data.get("id", "").split(":")[0])
        if row["event"] == "observation":
            row["question_id"] = state.question_at(data.get("at", row["at"]))
        else:
            row["question_id"] = requests.get(request_id, row.get("question_id") or state.question_at(row["at"]))
        yield row
    for warning in dict.fromkeys(warnings):
        yield {"event": "storage_warning", "question_id": "setup", "data": {"message": warning}, "at": time.time()}


def request_timings(records, traces):
    requests = {}
    for row in records:
        data = row["data"]
        if row["event"] not in {"request", "first_readable", "first_visible", "model_result"}:
            continue
        key = data.get("request_id"), data.get("lane")
        request = requests.setdefault(key, {"request_id": key[0], "lane": key[1], "question_id": row["question_id"]})
        event = row["event"]
        if event in {"request", "first_readable", "first_visible"}:
            request.setdefault({"request": "started", "first_readable": "readable", "first_visible": "visible"}[event], row["at"])
        else:
            request.update(finished=row["at"], outcome=data["outcome"], current=data.get("current", True),
                           reason=data.get("reason", ""), duplicate=data.get("duplicate", False))
    for row in traces:
        key = row.get("request_id"), row.get("lane")
        request = requests.get(key)
        if request is None:
            continue
        if row.get("event") == "generation_started":
            request.setdefault("model", row.get("model", ""))
            request["provider_started"] = row["at"]
        elif row.get("event") == "reasoning_selected":
            request.setdefault("selections", []).append({k: row[k] for k in ("at", "model", "reasoning", "branch") if k in row})
    for request in requests.values():
        start = request.get("started")
        for name in ("readable", "visible", "finished"):
            request[name + "_seconds"] = max(0, request[name] - start) if start is not None and name in request else None
    return list(requests.values())


def text_block(text):
    return '<pre>' + escape(str(text)) + '</pre>'


def disclosure(title, body):
    return '<details><summary>' + escape(title) + '</summary>' + body + '</details>'


def timestamp(at):
    return time.strftime("%H:%M:%S", time.localtime(at))


def output_html(data):
    response = data.get("response", {})
    parts = [text_block(item.get("text", "")) for item in response.get("conversation", [])]
    for artifact in response.get("artifacts", []):
        if artifact.get("id", "").startswith("_"):
            continue
        body = '<h4>' + escape(artifact.get("title") or artifact.get("id", "Output")) + '</h4>'
        body += text_block(artifact.get("content", ""))
        if artifact.get("annotations"):
            body += disclosure("Teaching comments", text_block("\n".join(
                f"Line {note.get('line', '?')}: {note.get('explanation', '')}" for note in artifact["annotations"])))
        parts.append(body)
    return ''.join(parts) or text_block(response.get("summary", ""))


def view_html(data, directory):
    body = '<p>' + escape(f"{data.get('reason', '')} · {data.get('main_title', '')}") + '</p>'
    for name, title in (("main", "Main pane"), ("say", "Say pane")):
        path = data.get(name + "_image", "")
        relative = Path(path)
        if (path and len(relative.parts) == 2 and relative.parts[0] == "views" and relative.suffix == ".png"
                and not (directory / relative).is_symlink() and (directory / relative).is_file()):
            body += '<a href="' + escape(path, quote=True) + '"><img loading="lazy" src="' + escape(path, quote=True) + '" alt="' + title + '"></a>'
        body += disclosure(title + " text", text_block(data.get(name + "_visible_text", "")))
        visible = data.get(name + "_window_visible", False)
        body += '<p class="meta">' + escape(
            f"{title}: {'held' if data.get(name + '_held') else 'following'}; "
            f"window {'visible' if visible else 'hidden'}; {data.get(name + '_identity', '')}"
        ) + '</p>'
    return body


def export_review(state, memory, traces=(), *, omitted=0, archive_directory=None):
    directory = practice_directory(state)
    records = list(collect_records(state, memory, archive_directory))
    timings = request_timings(records, traces)
    questions = [item for item in state.deliveries if item.kind == "question"]
    document = {"version": 1, "run_id": state.run_id, "title": state.deck.title, "finished": not state.active,
                "started_at": state.started_at, "finished_at": state.finished_at,
                "deliveries": [item.model_dump() for item in state.deliveries],
                "records": records, "requests": timings, "memory_records_omitted": omitted}
    # Only sent prompts are exported; the checkpoint separately retains the deck/cursor for resumption.
    atomic_private_write(directory / "review.json", json.dumps(document, indent=2, ensure_ascii=True))
    sections, navigation = [], []
    for index, question in enumerate(questions, 1):
        identity = question.question_id
        navigation.append(f'<a href="#{escape(identity, quote=True)}">{index}</a>')
        body = f'<h2 id="{escape(identity, quote=True)}">Question {index} · {timestamp(question.at)}</h2>'
        body += text_block(question.text)
        body += f'<p class="meta">Next → question delivered: {max(0, question.at - question.clicked_at):.2f}s</p>'
        for delivery in state.deliveries:
            if delivery.question_id == identity and delivery.kind != "question":
                body += disclosure(delivery.kind.capitalize() + " · " + timestamp(delivery.at), text_block(delivery.text))
        requests = [r for r in timings if r["question_id"] == identity]
        if requests:
            body += '<div class="table"><table><tr><th>Output</th><th>First readable</th><th>First shown</th><th>Completed / stopped</th><th>Result</th></tr>'
            for request in requests:
                outcome = request.get("outcome", "in progress")
                if not request.get("current", True):
                    outcome += " · superseded"
                if request.get("duplicate"):
                    outcome += " · duplicate suppressed"
                seconds = [request.get(k + "_seconds") for k in ("readable", "visible", "finished")]
                body += '<tr><td>' + escape(LANES.get(request["lane"], request["lane"])) + '</td>'
                body += ''.join('<td>' + (f'{v:.2f}s' if v is not None else '—') + '</td>' for v in seconds)
                body += '<td>' + escape(outcome) + '</td></tr>'
            body += '</table></div>'
            body += disclosure("Request details and model selection", text_block(json.dumps(requests, indent=2)))
        rows = [r for r in records if r["question_id"] == identity]
        for row in rows:
            event, data = row["event"], row["data"]
            when = timestamp(row["at"])
            if event == "observation":
                if data.get("id", "").startswith("practice-" ):
                    continue  # The delivered prompt already appears above.
                speaker = {"primary_user": "Your speech / input", "other_people": "Other speaker", "uncertain": "Uncertain speaker"}.get(data.get("speaker"), "Observed screen / code")
                body += disclosure(f'{when} · {speaker} · {data.get("channel", "")}', text_block(data.get("text", "")))
            elif event == "output":
                body += disclosure(f'{when} · {LANES.get(data.get("lane"), "Assistant")} · Full response', output_html(data))
            elif event == "partial_output":
                body += disclosure(f'{when} · {LANES.get(data.get("lane"), "Assistant")} · Interrupted draft', text_block(data.get("content", "")))
            elif event == "view":
                body += disclosure(f'{when} · {"Marked issue" if data.get("reason") == "issue" else "Displayed view"}', view_html(data, directory))
            elif event == "view_error":
                body += '<p class="meta">A displayed-view snapshot could not be saved. Other records remain available.</p>'
        sections.append('<section>' + body + '</section>')
    warnings = [r["data"]["message"] for r in records if r["event"] == "storage_warning"]
    if omitted:
        warnings.append(f"The bounded in-memory log dropped {omitted} records. Saved session archives were merged where available.")
    page = '''<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Practice review</title><style>
body{margin:0;background:#f7f4e8;color:#292b25;font:16px/1.55 system-ui,sans-serif}
main{max-width:1040px;margin:auto;padding:30px 24px 80px}h1{margin-bottom:6px}h2{scroll-margin-top:80px}
nav{position:sticky;top:0;background:#ede9da;padding:12px;display:flex;gap:10px;flex-wrap:wrap}
nav a{padding:3px 10px;background:#f9f7ee;color:#243d31;border:1px solid #c5c8b2;border-radius:4px}
section{padding:12px 0 30px;border-bottom:2px solid #c5c8b2}pre{white-space:pre-wrap;overflow-wrap:anywhere;
background:#efecdf;padding:14px;border-radius:4px;font:14px/1.55 ui-monospace,monospace}
details{margin:12px 0;border:1px solid #ccc8b7;padding:10px 14px;border-radius:5px}summary{cursor:pointer;font-weight:600}
.meta{font-size:13px;color:#53564a}.table{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px}
td,th{text-align:left;border-bottom:1px solid #c8c5b7;padding:8px}img{max-width:100%;height:auto;border:1px solid #c5c8b2}
</style><main>'''
    page += '<h1>' + escape(state.deck.title) + ' — practice review</h1>'
    page += '<p>' + escape(f'{len(questions)} questions sent · {"Finished" if not state.active else "In progress"}') + '</p>'
    page += '<p>Times start when each answer request was scheduled. First readable means human-readable answer content; first shown requires a visible output window. A dash means no recorded event. Full responses include material beyond the visible pane.</p>'
    page += '<p class="meta">Visual planning completion is the drawing brief, not the finished image; it does not count as readable answer content.</p>'
    page += '<p class="meta">Views are snapshots at question transitions or bookmarks, not a recording of everything read. Speech and screen text come from the actual input streams. No automatic interview score is assigned.</p>'
    page += ''.join('<p>' + escape(warning) + '</p>' for warning in warnings)
    page += '<nav aria-label="Questions">' + ''.join(navigation) + '</nav>' + ''.join(sections)
    page += '<p><a href="review.json">Download the local review data</a></p></main></html>'
    target = directory / "review.html"
    atomic_private_write(target, page)
    return target
