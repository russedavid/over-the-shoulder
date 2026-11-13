# Implementation status

## November 17, 2026 — Conversational role-play practice

A local deck can supply a private stakeholder or technical role-play brief. Each press of Next flushes the user's speech, then the role-play partner uses the delivered conversation to generate its next utterance. It runs on the configured Work model in a dedicated transport lane. Answer workers receive the spoken partner turns through the ordinary task context. Practice stores the conversation in its local checkpoint and resumes paused. The practice-only Standard processing setting applies to Codex text and vision roles.

## November 17, 2026 — Single-stream model configuration

Live and Practice stream one answer each for Say and Work. The current Codex default for all text and vision roles is GPT-6.2 Sol with medium reasoning and the Fast service tier. Settings persist the tier separately from reasoning. The app-server transport sends it on thread creation and each turn, including context preparation. Loading an old paired task for live use retires its duplicate generation. Earlier benchmark recordings retain their original settings.

## November 17, 2026: saved setups for live tasks and practice

The existing Task controls load named reference context and generation settings into the ordinary Controller. Setups share capture, context building, providers, parallel streaming, native rendering and history. They do not create a separate runtime. Loading a setup begins a new paused task; the previous session remains stored. Task-specific model edits preserve the user's default model choices. Checkpoints and recovery retain the selected setup.

Private setup and practice catalogs extend the bundled general choices. A practice deck can embed the same setup used live, while its unsent practice prompts stay outside model context. Recorded benchmark imports preserve context and model configuration without importing answers or hidden future turns. Optional setup errors leave existing task text available.

`evals.setup_verification` reconstructs requests through the current workers using recorded input snapshots and compares system text, schema, prompt, snapshot and model choices. It makes no inference calls and does not feed recorded responses into generation. This checks request equality; provider cache state, model output and latency can still vary. Setup fingerprints report later edits without withholding output.

## November 15, 2026: Terra draft alongside the preferred answer

Say and Code & Answers again start two requests per category: GPT-6.1 Terra low/Fast supplies the immediate draft, while the configured preferred model remains GPT-6 Astra low/Fast by default. This is a model pairing, not a low/medium effort override. The configured preferred reasoning, processing and provider settings are preserved. The checkbox is enabled by default; turning it off uses one configured request per category.

Both requests use the same immutable snapshot and independent fast/preferred conversations. The preferred stream replaces Terra at its first readable content; formatting-only prefixes and planning metadata do not trigger takeover. Held output stays held. Only the final selected answer enters normal history, with the existing failure and cancellation behavior. Preparation uses the same scoped providers. Diagnostics record the branch separately from the actual model and effort; legacy low/medium transport names alias these fixed scopes.

## Earlier November 15, 2026: single-request Astra low/Fast assistance

Say and Code & Answers default to one streamed GPT-6 Astra low/Fast request each. Their workers remain concurrent, with independent conversations and output histories. `category_provider` uses the existing single-request route; no low/medium handoff occurs. Work still reviews its plan and generates its deliverable in the same call. Streaming, held views, interrupted drafts, capture and background context processing retain their existing behavior.

At this checkpoint parallel generation was disabled by default. The later Terra/preferred pairing above supersedes that default. Saved model choices remain configurable; changing the defaults does not silently replace other users' custom provider selections.

## Earlier November 15, 2026: parallel low and medium reasoning

Say and Code & Answers each start low and medium requests on the same snapshot. Low content streams first; medium replaces it at its first parsed answer content, before completion. `parallel_reasoning.py` selects the stream, preserves complete provisional low output, cancels the unused low request, and returns one final answer. Codex and HTTP contexts are isolated by fixed category/effort scopes so the calls are concurrent. Existing held views, per-category history and fail-forward behavior remain in the native app.

This was initially enabled by default and is now opt-in. When enabled, the category's model and Fast choice apply to both requests; otherwise the configured individual effort is used. Capture, context building and visuals retain their existing paths.

## November 14, 2026: one inline code-change answer

Code-change answers now show the complete standard inline diff, with actual red removed lines, green additions and separate old/new numbers. The Changes/Current/Proposed tabs and change-jump buttons are removed. Older/Newer, Latest, wheel scrolling, MIDI paging and held versions remain the normal interaction. Copy clean returns the replacement source, Copy with comments adds teaching notes, and Export retains the canonical patch. Legacy saved view preferences cannot suppress deletions.

Incomplete source streams immediately in the native code pane. Once the primary code block is complete, its source-backed diff is displayed without waiting for annotations or response bookkeeping. This avoids treating an unreceived tail as deleted. The native AppKit renderer remains in use; there is no embedded web view or additional rendering dependency. The November 13 proposed-view behavior below is superseded.

## November 13, 2026: reading streamed revisions

Source-backed drafts now render through the native code pane before annotations finish. A unique cited screen region can supply the comparison baseline directly, without waiting for the asynchronous workspace cache. Proposed code marks additions, edits and indentation separately; the full comparison and clean copy are preserved. Supporting explanation sections remain in the same normal output pane. Mouse-wheel scrolling and MIDI paging hold drafts and completed versions consistently, and code updates preserve a matching reading anchor where possible.

Say requests shorter speaking notes. Automatic acknowledgments and correctly applied proposals should retain the current working answer; a new error or question still warrants help. Unused null transport fields no longer become visible drafts or premature completion markers. These changes add no reviewer, code runner or extra model call.

Verification includes 359 unit tests, the native smoke suite, and dedicated native checks for current-source comparisons, streaming emphasis, clean copy, held history, source anchors, change navigation and transparency. Synthetic and live-model runs remain distinct; raw prompts, captures and responses stay private.

## November 10, 2026: disconnected capture displays

A persisted selection on a disconnected monitor could make macOS `screencapture` exit before OCR began. Capture now tries the saved rectangle unchanged, then retries once on the current primary display if the screenshot fails. It does not enumerate or preemptively reject display regions. Only a successful fallback sends a generation-checked UI event to update the saved selection; a newer manual choice is preserved. Valid negative coordinates and selections spanning connected displays remain supported.

Screenshot-process failures name the capture component and preserve other assistance. Capture telemetry records the failing stage and exception type. Geometry and mocked screenshot tests cover display removal, the startup failure's saved coordinates, retained valid selections and readable process errors; they do not claim live capture permission verification.

## November 9, 2026: non-blocking answer delivery

A follow-up streaming check distinguished final-response recovery from incremental display. Some unfamiliar JSON layouts recovered only at completion. Say and Work now share a partial-JSON fallback that exposes the first deliverable while its string and enclosing object are still unfinished, including named outputs, artifact maps, arrays, fenced JSON and JSON-encoded strings. Tests check unfinished prefixes, not only completed responses.

Practical failure testing added deterministic JSON mutations, real loopback HTTP/SSE faults across the five API adapters, and a native session with concurrent workers, interruptions, held history, MIDI navigation and context aging. Reproductions exposed invalid Unicode breaking history serialization, usable answers under unexpected fields being lost, malformed SSE events ending a response early, buffered draft tails disappearing on interruption, oversized first chunks producing no preview, and same-timestamp observations being ordered by random IDs. These paths now retain usable content and preserve arrival order. Session-record serialization errors stay outside the delivery path.

Run the repeatable failure matrix with `.venv/bin/python -m evals.fault_injection --output /tmp/otsc-faults`. On macOS, run `.venv/bin/python tests/native_fault_session.py --output /tmp/otsc-native-faults --turns 1000 --simulated-minutes 120`. The native test advances context timestamps; it is not a two-hour wall-clock run. Both commands use synthetic inputs, with no external models, screen/audio capture, or playback. Use a new output directory to preserve prior results.

Say and Work previews no longer wait for source-reference validation or a complete task plan. Delivery normalizes malformed metadata and recovers readable text/code from mismatched sections and damaged envelopes. Missing teaching annotations do not cause another model call. Rich code-rendering failures fall back to the received text, with diagnostics in Debug.

Interrupted replies and working drafts remain visible and copyable. If a failed request produced nothing, the previous answer remains visible. New completed output replaces unheld interrupted drafts even when no preview was emitted. Held history and session/task boundaries remain intact. Private session storage records interrupted output; it remains separate from completed history. Raw response buffers are cleared for each request so recovery cannot present an older answer as new.

Observed-file writes and diff baselines retain their source checks independently of answer presentation. Audio, screen-read and capture-filter failures allow Help now to proceed from existing context. These changes add no model calls or automatic retry loops. The older dated entries below describe the behavior at their original checkpoints; this delivery policy supersedes their blocking validation and annotation-repair behavior.

## November 8, 2026: separate Say window

`say_window.py` adds a movable, resizable 1024 × 600 native window containing only Say. It uses the existing category cursor and history. A visible companion category can keep following while another category is selected in the main window. Draft text and held draft state are shared between the views. The November 9 policy retains interrupted live drafts as well as explicitly held drafts.

Latest/MIDI Enter resumes both the selected main category and Say. Ordinary browsing and Unpin remain category-specific. Position, dimensions and visibility are saved; checkpoints also retain Say scroll and interrupted draft text. Movement uses the existing throttled checkpoint writer rather than serializing full context on every resize event.

The Say window always sets `NSWindowSharingNone`, independently of the main Sharing control. This legacy setting is not a universal capture exclusion on modern macOS; the README describes the ScreenCaptureKit limitation. Native checks verify the flag, selection, streaming, history, MIDI, long-text scrolling, closing/reopening and checkpoint restoration without live capture or inference.

## October 27, 2026: task conversations and earlier working output

The combined response now uses native text/code/image fields and places its primary output before summary bookkeeping. Arbitrary task-defined JSON and legacy response decoding remain supported. The plan stays in the same call as the answer; short plans and omission of unrequested demonstration programs reduce work before useful output.

`request_context.py` maintains a stable reference prefix and bounded task conversations for Codex app-server, OpenAI Responses, current native Anthropic models and Claude through DeepInfra. Follow-ups transmit explicit current-state changes. Task/configuration/privacy changes, replaced sources, rejected proposals and history limits reset from the authoritative application snapshot. Perception and filter calls remain isolated. Other API adapters retain full snapshots with a stable reference prefix.

`preparation.py` prepares the selected categories only after Start following, using their actual schema and configuration. It publishes nothing and yields to real requests. `provider_status.py` stops repeated authentication/balance failures and honors rate-limit cooldowns. Native Anthropic streaming reads text fields and preserves signed blocks only in transient replay context. Operational metadata separates first non-thinking token, cache usage, draft availability and completed delivery; no prompt or thinking content is logged.

Live DeepInfra replay exposed a blocked-read cancellation problem in the synchronous HTTP transport: a superseded request could occupy its worker until the socket timeout. HTTP now uses asynchronous I/O within the existing worker and cancels the pending network operation directly. A blocked-stream test verifies that a real request interrupts preparation, closes its response and proceeds. There is no additional service or model call.

API working-answer defaults allow 12,000 output tokens. Complete code received before response truncation remains an explicitly unfinished draft, with copy available and export disabled. Final validation and accepted-history requirements are unchanged. Codex retains its own output ceiling.

A paired 24-event text-session replay with GPT-6.1 Terra low/Fast produced 22 substantive answers in each condition, suppressed an acknowledgment, discarded a superseded request and preserved held history. Median first non-thinking token changed from 2.65 to 1.46 seconds; first working preview from 6.29 to 4.62 seconds; completed response from 11.30 to 10.67 seconds. Preparation took 4.70 seconds before the first question and is separate from those timings. The slowest completed response increased from 25.09 to 28.49 seconds, so the median gain does not apply to every turn. All five CPU examples passed the same behavior probes in both runs; the GPU kernel was inspected but not executed.

Verification also passed 302 unit tests, Ruff, the 28-case offline corpus and native synthetic UI checks. Separate Terra checks exercised verbal replies, visual planning, synthetic-image OCR, context updates and exact-span filtering. The paired replay measures the Work category after text input, not live capture, acoustic recognition or native display paint. It is one development session per condition with assistant review, not a randomized ablation or a field-quality estimate. Private run identity: `terra-implementation-2026-10-27`; raw context and responses remain outside the repository.

## October 26, 2026: streamed working output

Code & Answers now displays provisional working content while the model completes the response. Both combined and separate planning routes support it. The parser extracts only the selected output value; plan and summary bookkeeping remain in Debug. Code content is generated before its line annotations, so a complete draft can be copied while teaching notes are still arriving. Structural/source checks still precede permanent history publication; they are not execution or factual-correctness checks.

Native checks cover incremental display, partial versus complete draft copy controls, held selections, pinning, history navigation, completed-code rendering, error recovery, and retaining received code when annotation completion fails. Capture, audio, MIDI assignments and the three public categories are unchanged. The text replay records plan availability, first work content, full content and final response separately, allowing latency changes to be assessed without treating a spinner or plan text as an answer.

## October 24, 2026: three concurrent output categories

Normal output is restricted to Say, Code & Answers, and Visuals. CategoryBrowser maps legacy named artifacts into those stable slots, retains category-local history/held cursors, and keeps plans and diagnostics in Debug. The existing code/diff renderer and image views are unchanged.

CategoryCoordinator starts verbal, work, and visual-planning workers concurrently on one immutable snapshot. There is no quick/deep publication rank across these categories. Visual planning uses a dedicated Codex transport and the configured deep model, followed by the existing independent image renderer. An image result is resolved against its own visual publication even after newer speech/code arrives. Restored generation state comes only from model-safe context, so quarantined display history cannot leak into it.

Verification uses synthetic event-barrier concurrency tests, retained-history/migration cases, and the native smoke workflow, including a reply arriving during image generation. These are integration/UI checks, not live model-quality, image-quality, or acoustic measurements.

## October 19, 2026 review and simplification

The combined answer contract now accepts plain text directly in text sections, retaining compatibility with previously JSON-encoded strings. JSON, code and image sections keep their typed validation. Shared planning/generation guidance is separated from the route-specific instructions, so a combined call no longer also receives a command to stop after planning. Optional malformed conversation/file entries use the existing delivery quarantine. Replaying four saved synthetic deep generations recovered four text sections previously discarded from two of them; all six sections in the other two remained available. No new generation was needed for that recovery.

Help now records the finite set of audio-filter jobs pending when its ASR flush completes. New speech cannot prolong that request's wait or cancel it with an unrelated later filter error. The filter retains active work and explicit/manual/restored captures, but coalesces waiting continuous screenshots to the latest frame. Bounded Jev classification batches feed one Sol deletion pass per captured event rather than a separate Sol call per flagged batch. Exact-quote, metadata, source-mapping and image-exclusion checks remain in place.

Context and answer workers check a small evidence key before constructing an immutable snapshot when idle. Autosave checks are throttled even when the signature is unchanged, preventing repeated history serialization at the 100 ms UI cadence. A synthetic roughly 500 KB context exercise reduced 100 paired idle checks from about 80 ms to under 1 ms; this measures local bookkeeping, not model latency. Settings now accepts the Jev key into its own macOS Keychain slot, with an exported `JEV_API_KEY` taking precedence over the saved key; keys stay out of settings JSON and model input.

Validation: 258 unit tests, Ruff, the 28-case offline corpus and native synthetic UI checks passed. Three fresh Astra medium/Fast generations delivered explanation, novel JSON and annotated code without section rejection. A dense reading used two simulated Jev batches and one live Sol removal call, preserving the technical facts and timing constraints. Jev was simulated because no credential was available in this session; no screen or audio capture occurred. Raw before/after results, sources, replays and live checks are retained locally under Documents/OTSC Reviews/2026-10-19. No broad field-quality or end-to-end latency claim follows from these checks.

## October 12, 2026 captured-context filtering

`otsc/capture_filter.py` admits captured evidence through Jev (`jev-latest`, binary probability threshold 0.1) and, for flagged batches, GPT-5.6 Sol with no reasoning and Fast processing. Sol returns exact deletion quotes; the host checks IDs, exact matches and non-overlap. Retained text is never rewritten. The broad policy includes quoted and ambiguous restrictions on AI/external help. It does not filter explicit typed task settings.

Separate screen and audio workers keep filtering off the capture and answer workers. Completed OCR immediately schedules the next capture while its text is checked. Audio keeps recent raw context separately by channel for continuation detection; only checked observations reach model context. Queues and the in-memory audit are bounded. Failed or cancelled filter jobs never release their raw input. New tasks and pause cancel stale jobs; manual audio flush also waits for its filter jobs. Jev can use its dedicated Keychain slot or `JEV_API_KEY` in the launch environment. No key is written to settings JSON or operational traces.

Every textual OCR metadata field is checked. Original images are withheld from answer providers; modified code-region mappings are dropped instead of becoming invented source text. Enabling the filter or loading an older session quarantines captured sources, clears derived model memory, and rechecks those sources while leaving displayed history available. Explicit user constraints and selected local files retain their existing treatment.

The app menu can explicitly export recent before/after decisions and surviving redacted capture images to Documents/OTSC Capture Reviews. Ordinary operational traces still record only metadata; raw captures remain temporary unless the user exports them. Unit coverage includes independent worker progress, cancellation, model/HTTP failures, exact-span validation, source mapping and original-image exclusion, saved-memory migration and audio-flush ordering. Live filtering comparisons use synthetic development inputs; they are not human-calibrated or a field refusal-rate estimate.

## October 12, 2026 latency changes

Quick replies now make an answer-or-no-change decision independently of deep work. Each lane has one bounded job and its own evidence watermark; incoming evidence is coalesced while that lane is busy. A newer quick question can finish before an older deep job, and that older job cannot replace the newer reply. Manual Help now supersedes both jobs. Pinned views, source checks, code annotations, and per-type history remain in place.

At this October 12 checkpoint, Codex used persistent local stdio app-server connections with a new ephemeral thread for each request and streamed quick text. The October 27 change above retains bounded conversations within a task. There is no listening network port, copied authentication token, or shared conversation history between tasks. Final validation still precedes history publication. Per-model `codex_transport: "exec"` retains the former transport for compatibility; it is not a silent fallback. The Settings checkbox for combined deep output is on by default. Turn it off to use the separate planner.

The combined deep call reviews the existing plan and generates named output values in one response. Arbitrary JSON schemas, code, image briefs and text are decoded and checked by the host. An invalid section is isolated without discarding valid siblings. Exact screenshot deduplication skips local OCR/VLM work only after the matching frame has an accepted reading. A one-pixel or region change still gets read. Identical frames refresh the existing observation's recency without advancing the evidence revision; failed/cancelled reads retry, and explicit capture bypasses the cache.

Audio is checked every 100 ms and flushed after a short pause, with a bounded maximum of five seconds by default. Microphone and system audio retain separate buffers and attribution. `Flush at pauses` can be disabled to retain fixed batching, and `Max audio (s)` remains editable. Rigid two-second cuts were rejected after they hallucinated part of a synthetic sentence. The pause-aware test delivered a 3.37-second question at 3.6 seconds with exact text; a longer utterance retained its meaning but repeated one boundary word. This is not an acoustic accuracy benchmark.

### Measured comparison

Seconds from available synthetic evidence to accepted output; preview is provisional text, not a committed artifact. The same eight scenarios and model choices were used. The first comparison alternated baseline/new order. A discovered task-change error was corrected and the final new path reran all eight cases. Both run identities and original failures are retained outside Git.

| Scenario | Old quick | New preview | New quick | Old deep | New deep |
|---|---:|---:|---:|---:|---:|
| first answer | 6.66 | 3.96 | 4.84 | 31.81 | 20.39 |
| new question | 20.25 | 2.52 | 4.18 | 30.25 | 11.94 |
| small constraint | 21.59 | 3.18 | 4.29 | 32.94 | 20.33 |
| new contract | 21.54 | 2.27 | 3.08 | 24.92 | 15.43 |

Across the four required-answer scenarios, median completed quick latency fell from 20.89 to 4.23 seconds; median deep latency fell from 31.03 to 17.88 seconds. All four quiet scenarios produced zero additional history entries. Both code scenarios passed the existing five restricted-AST cases; the task-change case returned the exact requested JSON. The worked example was reviewed by the assistant and correctly answered the other participant with $10.

A separate busy-deep probe delivered a newly arriving question in 3.94 seconds while the older deep job continued. The newer quick guidance remained intact after the old job completed. A canary placed outside the supplied snapshot was not disclosed. Native checks verify provisional updates, frozen output, error recovery, settings, transparency, capture-frame geometry and MIDI navigation.

Two paired OCR trials per transport on one generated screenshot preserved the boundary operator, logs and line-number mapping. Exec took 15.41/14.70 seconds; app-server took 15.12/12.13 seconds. An earlier concurrent probe took 20.15 seconds, illustrating variability. The principal capture improvement is avoiding identical-frame calls; do not treat these few timings as a general OCR speed guarantee.

Private run identities: `latency-implementation-20261012` (original paired comparison) and `latency-implementation-fixed-20261012` (final answer-path rerun, preserved source snapshot, separate OCR/audio/busy-worker checks and review page). The answer-path code remained unchanged during its final run; subsequent audio endpointing and JSON-only HTTP contract support were tested separately. Provider load, cache hits and output lengths vary. These are assistant-authored synthetic development checks, not human-calibrated field accuracy.

```sh
.venv/bin/python -m evals.latency --live --output /tmp/otsc-latency-new-run
```

This requires existing configured providers, makes live calls on synthetic inputs, and refuses to overwrite a previous output directory. Ordinary unit tests and `python ots.py eval` remain offline. Final verification: 230 unit tests, Ruff, offline corpus checks, and native UI smoke checks passed.


## October 11, 2026 updates

Quick replies use GPT-6 Luna with `none` reasoning and Fast processing. Saved Codex Spark quick settings migrate automatically; the Astra workers retain their separate settings. See the [replacement checks](quick-model-replacement.md).

The Capture window control edits a saved global screen rectangle using a transparent native panel. Visible edges and handles stay outside the captured interior. Closing the frame retains the area; the app menu can reset to the primary display. Geometry uses the primary display’s top edge, never the active display’s height, and keeps signed coordinates for screens above or left of the primary. Screenshots retain the one-shot PyAutoGUI/Pillow path. A default capture now specifies the primary rectangle explicitly, preventing multi-display screenshots from leaving extra raw temporary files.

Native checks exercised frame movement and resizing on both attached displays, transparent interior pixels, persistence, screenshot exclusion, and the narrow-window toolbar. Separate live checks captured only owned color fixtures on each display and across the shared display boundary; their pixels matched the intended regions. There are no new capture streams, screenshot-hide delays, or model calls from moving the frame.

## Earlier implementation and verification

The overhaul is implemented as one Python/PyObjC/AppKit application. The pre-overhaul source remains in Git history. The old mode-specific entry points, prompts, static personal/interview material, and fixed-column renderers were retired; `test.py` and `lib/main.py` are import-safe compatibility launchers.

## Modules

| Responsibility | Module |
|---|---|
| Window, task controls, retained output, automatic cadence | `otsc/app.py`, `otsc/native.py` |
| Startup configuration and Keychain credentials | `otsc/preferences.py`, `otsc/settings.py` |
| Task-specific planning, ongoing plan review, dynamic output contracts | `otsc/planning.py` |
| Shared storage envelope and quick-response instructions | `otsc/models.py`, `otsc/prompts.py` |
| Generated PNGs, image revisions, bounded rendering worker | `otsc/images.py` |
| Independent component validation and bounded annotation repair | `otsc/delivery.py` |
| Conventional code comments, numbered diff tool and native code view | `otsc/code_rendering.py`, `otsc/diff_rendering.py`, `otsc/code_view.py` |
| Five-minute observations, partial filesystem, remembered artifacts/questions | `otsc/context.py` |
| Full-resolution Astra low/Fast screen reading | `otsc/perception.py` |
| Background source-linked memory and observed workspace updates | `otsc/context_builder.py` |
| Three categories, history, cursors, badges, raw output log | `otsc/output_categories.py`, `otsc/output_browser.py`, `otsc/output_history.py` |
| Three independent output workers and revision checks | `otsc/parallel_assistance.py`, `otsc/scheduler.py` |
| Streaming HTTP providers | `otsc/providers.py` |
| Existing Codex CLI integration | `otsc/codex.py` |
| Read-only project selection and host-calculated diffs | `otsc/workspace.py` |
| Screen OCR, vision frames, microphone/system audio, ASR | `otsc/capture.py`, `otsc/audio_tap.py` |
| Legacy native diagrams and SVG | `otsc/diagram.py` |
| Channel-1 keypad bindings and controller reconnection | `otsc/midi.py` |
| Synthetic interaction replay and native UI checks | `otsc/demo.py`, `otsc/native_smoke.py` |
| Explicit task details, private checkpoints and session text archives | `otsc/task_details.py`, `otsc/sessions.py`, `otsc/session_archive.py` |
| Optional bounded model-directed snapshot inspection | `otsc/inspection.py` |
| Operational metadata, recovery checks, source review export | `otsc/telemetry.py`, `otsc/operations.py`, `otsc/release.py` |
| Synthetic task corpus, behavioral checks, provisional semantic review | `evals/` |

Codex defaults to persistent local app-server transports with ephemeral, tool-free task conversations and the existing CLI authentication. The retained `exec` adapter runs against a fresh filtered source snapshot with read-only sandboxing and no web search. Responses API, Gemini `streamGenerateContent`, native Anthropic structured text (forced tools for legacy models), and Groq/compatible Chat Completions share the application contract. HTTP failures are surfaced without automatic provider fallback. The UI and orchestration remain in the Python/AppKit application.

The retained exec adapter disables model-visible shell/executor, browser, image-read, app/connector, memory, and multi-agent capabilities, ignores user configuration/rules, and aborts unexpected tool activity. The default streaming adapter pins those boundaries and clears inherited integrations; see the October 12 update and boundary review. Inherited permission/session environment variables and environment API keys are removed from the child process. Optional app-level inspection tools read only the immutable supplied snapshot. The trusted CLI process retains its own authentication/runtime access; this is not complete OS isolation of a malicious CLI binary. See the [boundary review](threat-model.md).

## Capture and bounded work

Click-through now follows the prototype's background-only transparency: window alpha remains 1.0, the window background is clear, the root backdrop is 5% opaque, and text/scroll-view backgrounds and control bezels are removed temporarily. Text and diagram content retain their normal opacity. Toggling off or using the Dock icon restores the original appearance without replacing text or artifacts. Native tests inspect rendered background/text alpha and cover diagram transparency and Dock restoration. This corrects the earlier whole-window 5% fade, which incorrectly faded the output text too.

Screen capture uses PyAutoGUI, a local Tesseract redaction pass, and full-resolution Astra low/Fast visual reading. Tesseract text is not used as task OCR. Window sharing starts off (`NSWindowSharingNone`), with no capture hide/show or artificial wait. The Sharing button can enable sharing; only then does a visible window hide with a 10 ms preparation delay. The screenshot-completion callback dispatches restoration directly to AppKit before OCR, without waiting for the 100 ms event poll. Failure and cancellation also restore the window, while explicit user hiding is respected. A completed reading schedules the next fresh screenshot immediately during following. The most recent 12 redacted frames are retained during the session and removed on normal exit; abrupt termination may leave temporary files. Errors back off and Pause cancels in-flight work.

Microphone capture uses sounddevice; system audio now defaults to an audio-only Core Audio process tap with a private aggregate, native PCM decoding, and resampling to 16 kHz mono. It does not create a screen/display stream. ScreenCaptureKit remains an explicitly selected legacy backend. Channels are transcribed separately in bounded worker queues. Transcription can use a local MLX recognizer or configured Groq/OpenAI ASR. Temporary audio is removed after local transcription; cloud ASR uses an in-memory WAV. The system does not claim biometric identification, individual diarization of every remote participant, or echo cancellation.

Context retains five minutes of screen/audio observations (up to 1,000 entries), typed context, source evidence for accumulated memory, observed fragments, prior answers/artifacts, unresolved questions, and at most 30 filtered source files / 180 KB in the selected project snapshot. The source-text snapshot budget is 800 KB with explicit omitted IDs; the former 24 KB budget is gone. A separate bounded context worker maintains up to 80 source-linked notes while two fixed answer workers consume immutable snapshots. New passive evidence enters immediately without invalidating an in-flight answer. Explicit task/project edits and newer requests still supersede old work. Long-running Codex work has a 240-second deadline.

The [task-planning report](task-planning.md) records dynamic output contracts, ongoing plan-fit decisions, generated images, and the audio-only capture migration. Its live examples include plan reuse, a coding-to-design pivot, and an unfamiliar nested JSON deliverable. Native checks cover PNG/JSON presentation, frozen image completion, resize/scroll, the channel-1 keypad, Older/Newer/Latest controls, and checkpoint restoration without rolling live memory back. The earlier [continuous workflow report](continuous-context.md) records the capture/context changes. Later sections below preserve earlier checks and their original models and limits; they are not reruns of the new architecture.

The later [automatic refresh change](automatic-refresh.md) suppresses answer generation when new OCR/audio evidence adds nothing substantive. Memory-only revisions do not trigger a review; the existing planner can retain the prior answer, and a final content comparison prevents citation/Plan-metadata churn from creating duplicate history. Explicit Help now bypasses this gate. Seven live synthetic judgment checks covered both harmless repetition and consequential small changes.

The September 11 [output-navigation change](output-navigation.md) makes actionable output the default, replaces dropdowns with a persistent highlighted type list, and adds per-type histories and red newer-version badges. Debug reveals internal planning/context/events. A changed explanation or completed image no longer advances code history. The 155-test suite and native preservation checks pass.

The [code/diff renderer](code-and-diff-rendering.md) replaces bare annotation prose with ordinary language comments. Changes use colored Old/New rows and retain exact Current/Proposed text. The 170-test suite and native checks pass; a live cached-excerpt edit preserved its line-40 origin and passed seven restricted-AST behavior checks.

## What has been verified

Automated tests exercise source provenance, code annotation coverage, same-screen gating, revision isolation, quick/deep ordering, pin staleness, HTTP streaming adapters and errors, credential-free settings, source filtering, exact diff application in temporary fixtures, observed excerpt offsets, WAV construction, separate transcription credentials, native audio-buffer decoding, and real Tesseract OCR on a synthetic image.

The native smoke test creates an AppKit window using synthetic responses, resizes it, checks selection and clean copy, toggles click-through, reads collaborator replies, selects an excerpt diff, checks queued audio, draws a diagram, constructs Settings, and saves/restores exact artifacts and constraints with capture paused. View renders and reports are written outside the repository. These tests use no model calls or live desktop/audio recording.

Version 0.2 adds explicit task constraints/decisions, saved task sessions, metadata-only diagnostics, an optional bounded inspection loop, and a task-specific evaluation harness. Automatic session storage is enabled by default; model-directed inspection remains optional. The text archive saves accepted observations before live-context expiry and outputs before history trimming. Checkpoints and archives persist across exits and are removed only by explicit deletion. Proposals retain the base hashes from their generation snapshot; loading a session cannot grant access to a new local project. A controlled recovery exercise verifies that provider failure preserves existing work and stale responses cannot replace it.

The expanded behavior suite has 52 passing tests. The native preservation check passes. The [evaluation findings](evaluation-results.md) report the completed development, held-out, and inspection assessments, including evaluator mistakes and the boundaries of their evidence. The CI workflow is configured for portable offline checks; it has not been run remotely.

The later [validation fix](validation-fix.md) recovered all 18 saved deep drafts without changing their code or dropping their artifacts, then delivered all 18 deep responses in a fresh recorded-input replay. Optional file-cache entries are isolated from answer delivery, and code explanations can receive one bounded metadata-only repair. A subsequent boundary audit added malformed-entry isolation and mutation coverage; the expanded suite now has 72 passing tests. The recorded replays use the same source sessions and do not establish performance on unseen tasks. [OCR/VLM tradeoffs](ocr-vlm-tradeoffs.md) remain a separate perception decision.

## Live behavior verified

The Terminal launch has screen-capture and microphone permission. The actual `AudioCapture` class started microphone and system audio together and received frames from both. Ambient audio from that check was neither saved nor transmitted. Separately, a generated question played through system audio was captured by ScreenCaptureKit and correctly recognized by the local Parakeet model.

Local speech recognition is installed and uses the previously cached Parakeet weights. A generated question and reply were recognized correctly; the first transcription took 5.7 seconds including loading, and the next took 0.06 seconds. These are individual short examples, not general performance benchmarks.

`tests/live_workflow.py` runs the actual AppKit controller with a staged source window, local speech transcription through the normal per-channel queues, and real Codex requests. Two completed runs returned quick help in 4.72/5.41 seconds and the deeper annotated code in 14.01/13.71 seconds. Both answered the other participant's suggestion, kept missing data distinct from zero, supplied an observed-excerpt diff, and retained the artifact during a short follow-up. Raw captures, speech, model responses, and timings remain outside the repository.

A separate real design request returned a 16-node/21-edge webhook-delivery diagram and challenged immediate retries with backoff, jitter, throttling, and duplicate protection. A connected-project request returned a host-calculated patch that passed `git apply --check`, while the original selected file remained unchanged.

When malformed status values were explicitly included in that fixture's requirements, its generated retry predicate used the exact 500–599 bounds. The reviewed patch was applied only in a temporary fixture and passed ten behavioral cases. Help now also has a regression check ensuring newly flushed speech arrives before audio readiness is signaled; microphone/system buffers cover the longest configurable chunk.

The final live run, including Help now's fresh screen/audio collection, returned quick help at 4.9 seconds and the deeper artifact at 13.8 seconds. After MIDI restoration, the automated suite has 33 passing tests; the native smoke check also passes.

At the September checkpoint, the local preferences used Codex Spark at low reasoning and GPT-6 Astra at medium reasoning with Fast processing, local transcription, and separate microphone/system channels. Capture remains paused at startup. No API keys were copied into the application or committed. The earlier GPT-5.5 results above retain their original model identity; the [Astra comparisons](astra-processing-comparison.md) record the later model update and controlled comparisons of processing and reasoning settings on one recorded case. The expanded suite has 76 passing tests; native checks cover saving the Fast preference and clearing it when switching away from Codex.

After the 0.2 additions, the explicitly rendered-fixture live test passed with quick/deep output at 5.7/15.3 seconds. It used real OCR, local ASR, vision and Codex calls, and native rendering; desktop capture was marked false because macOS reported no active display. The earlier hardware and active-display checks above remain distinct evidence.

MIDI was initially restored from the baseline mappings, then remapped to the owner's Keychron K0 Max layout. Channel-1 notes 36/37 turn backward/forward through output history without debounce, and Enter 60 returns to live output. The 8/4/5/6 arrow cluster moves the window, -/+ resize it, and M1–M5 select views. Tests exercise the note-to-handler path, rapid knob turns, channel filtering, bounds, reconnection and shutdown. Native smoke checks inject those MIDI messages through the receiver and AppKit controller without opening capture hardware or calling live models. The keypad's input port was detected; these software checks do not certify a physical press of every key. Standalone voice completion still stops hardware capture before waiting for transcription.

## Practical limits

Other HTTP providers have mocked protocol coverage; their accounts, model support, and quotas were not certified by these Codex runs. Echo, overlapping remote speakers, long sessions, and dense multi-window OCR still need broader field evaluation. Exact-frame deduplication is conservative; semantic no-change decisions still depend on the model. The local ASR installation was exercised on this Apple Silicon Mac; it is an optional dependency for other setups.

The owner has deferred `.app` packaging. Run `python ots.py`; it uses the project's environment automatically. Distribution work is outside the active scope.

No public release or package build is performed automatically; source export stays a separate explicit step.

## API references used during implementation

- [OpenAI Responses and structured output](https://developers.openai.com/api/docs/guides/structured-outputs)
- [Codex noninteractive execution](https://developers.openai.com/codex/noninteractive)
- [Gemini content generation](https://ai.google.dev/api/generate-content)
- [Anthropic Messages](https://platform.claude.com/docs/en/api/messages/create)
- [Groq API reference](https://console.groq.com/docs/api-reference)
- [Apple ScreenCaptureKit](https://developer.apple.com/documentation/screencapturekit/capturing-screen-content-in-macos)
- [Apple Core Audio process taps](https://developer.apple.com/documentation/coreaudio/capturing-system-audio-with-core-audio-taps)
- [OpenAI image generation and editing](https://developers.openai.com/api/docs/guides/image-generation)

## Prepared practice sessions

`practice.py` loads the bundled generic decks and owns the manual cursor/delivery state. `practice_window.py` supplies a resizable native Practice panel. `python ots.py --practice walkthrough` opens it paused; the other deck IDs are `rental`, `grid`, `tree`, and `rate`. The active practice state is an optional field of `SessionDocument`, separate from `ContextCheckpoint` and provider snapshots. Invalid optional practice controls do not prevent restoring a valid task.

Next prepares a delivery without advancing the cursor, then uses Help now's finite audio-flush/filter boundary. Once that boundary settles, the controller inserts a typed `other_people` note and commits the cursor before requesting normal assistance. These conversational notes increment the evidence revision without resetting the task revision or erasing received drafts. The controller resumes Say/Work and cancels superseded jobs; fresh OCR is independent. Pause cancels a pending delivery without skipping a question. There is no automatic advancement, and automatic answers are suppressed before the first question is sent. Finish flushes speech, records the closing without requesting an answer, saves and pauses.

M3 maps to Next only while practice is active. Other MIDI controls retain their meanings. Show question and an already-delivered clarification only change the panel, without inserting a duplicate turn. The question cursor, delivered cards and panel placement survive session recovery; capture and model calls do not start on restore.

`PracticeLog` keeps a bounded in-memory fallback and appends control/timing/view metadata through `SessionArchive` when local session storage is enabled. Existing accepted observations and outputs use their normal archive. `practice_review.py` merges those records across restored session IDs and writes a standalone private HTML/JSON review. Request attribution uses immutable job snapshots rather than whichever question is current when a late result arrives. Human-readable progress and visible-pane presentation are separate events. Generated full responses, interrupted drafts and visible snapshots are separately labelled. Mark issue/transition snapshots render only app-owned panes; no extra desktop or audio capture is performed. Export runs off the UI thread and adds no model calls or delivery gates.

Verification: `tests/test_practice.py` exercises cursor, isolation, storage and review behavior. `tests/native_practice.py OUTPUT_DIR` uses the real AppKit controls and coordinator with synthetic providers and speech, including cancellation during an active answer, failed transcription, paused restoration, native rendering and MIDI restoration. It is not a live acoustic or model-quality benchmark.
