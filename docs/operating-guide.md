# Operating and recovering a task

Run `python ots.py`. Screen/audio controls, MIDI notes, copying, pinning, and click-through remain available. Click-through makes pane backgrounds at most 5% opaque while keeping the text opaque; it never fades the whole window. The decimal key, Cmd-Shift-I, or Dock icon restores interaction and normal backgrounds.

For the Keychron MIDI keypad, use channel 1 and the [keypad layout](midi-keypad.txt). Turn the knob counterclockwise for Older or clockwise for Newer; Enter resumes Latest. Movement uses 8 up with 4/5/6 as left/down/right. Minus shrinks and plus enlarges. The decimal key toggles click-through, X toggles visibility, and 0 starts/finishes a voice question. The knob's press is reserved for the hardware keyboard/MIDI mode switch.

The always-visible output list replaces both pick lists. Selecting a type holds its current version. Older/Newer and the MIDI knob browse only that type's versions. Latest / MIDI Enter resumes the selected type and Say; Unpin resumes only the selected type. Each type remembers its own cursor, and its red badge counts newer available versions. Capture, context updates, and answers continue while a version is held. Each history retains 24 recent versions plus an older held anchor. Checkpoints preserve all cursors and badges separately from the newest model context.

Normal mode shows actionable outputs. **Task…** opens the task/context editor. **Debug** (or Cmd-Shift-D) reveals Plan, response details, raw Context, Observed files, and Events. Select **Plan** there to inspect the approach, output sections, quality checks, and keep/revise reason. M3 sends Next question during practice and opens Context otherwise; M4 opens Observed files. M5 toggles the capture frame. M1/M2 return to actionable output. A task can introduce new section names and nested JSON without changing the UI code.

During following, unchanged task information keeps the existing answer. Capture and transcription continue; the app does not repeatedly publish answers because OCR or memory prose was reworded. **Debug → Context** shows the latest refresh decision. New relevant questions, requirements, code changes, or progress can trigger another answer. **Help now** (Circle / MIDI 38 or Cmd-Return) forces a response when you want another pass. Initial/manual quick requests start without waiting for the review; automatic follow-up quick requests start after the planner approves an update.

Generated images appear after their accompanying text and have their own history entries. **Copy clean** copies the image, and Export saves PNG. Structured sections copy/export as JSON. Images fit the pane width; 7/9 page through tall images. If image generation fails, the section shows the error while the rest of the answer remains available. Planning and image providers are configurable by scrolling down in Settings. Generated PNGs are retained privately in the app's `generated-images` directory so saved proposals can refer to them; they are not raw screen captures.

The default `coreaudio` system-audio backend records sound without opening a screen stream. It requires macOS 14.2+ and Terminal's audio permission. Use the explicit `screencapturekit` alternative only when needed; that legacy path can show a screen-sharing indicator. Ordinary screenshots remain one-shot. Capture is paused at launch. OTSC tries the saved capture area first. If that screenshot fails, it retries once on the current primary display. A successful retry switches subsequent captures to the primary display; a failed retry preserves the selection and reports the error. Use **Capture window** / M5 to choose another area.

The **Comments** checkbox renders notes as normal source comments. Code-change answers show a single inline diff with Old/New line-number columns, actual red removals and green additions. Scroll and browse history as for any other answer. Copy clean gives the replacement code, Copy with comments includes its teaching notes, and Export saves the patch. Source offsets are preserved when known, and unknown fragment offsets remain excerpt-relative.

MIDI **7 / 9** scroll up or down by half the visible pane. Each press retains 50% of the previous view, making a block near the bottom easier to bring into the middle. The step follows the current pane size, holds the answer for reading and stops at the document edges.

## Task memory

**Task details…** records explicit constraints and decisions, one per line. Those fields are maintained by the user; model suggestions do not update them automatically.

**Save task session** creates a local checkpoint. **Remember sessions locally** is on by default and saves periodic per-session checkpoints. It also appends accepted speech, OCR text, typed context, and published outputs to `sessions/session-<id>.jsonl`, independently of the five-minute live context window and the bounded visible output history. The archive keeps timestamps, speaker/channel attribution, and source IDs. Files are private to the local user and remain until explicit deletion. Raw screenshots/audio, provider credentials, and running capture state are excluded. Checkpoint serialization and archive disk writes run in a background thread; storage failures appear in the app.

Use **Open task session…** or **Resume last saved task** to restore work. Restore creates a new session identity, cancels old jobs, and leaves capture paused. A project path in the file is a hint, not new permission to read it. Saved proposals retain their original base metadata and are labeled as saved. Refresh or reconnect the selected project to compare with current files.

**Delete saved task sessions…** removes app-owned checkpoints after an explicit confirmation and turns automatic memory off. It preserves the current in-memory task and provider settings.

### Automatic stall recovery

Settings has **Recover frozen windows**. Enable it and launch with `python ots.py`; it is separate from long-term session memory and is off until enabled. The launcher monitors a heartbeat from the native UI. After 20 seconds without a heartbeat, it restarts the application from the latest complete checkpoint. Slow model responses do not trigger a restart while the UI remains responsive. Startup has a separate 60-second allowance, sleep/wake grants a fresh interval, and two recovery attempts within ten minutes is the limit. Quit and Ctrl-C stop the application without restarting it.

Window position, size and display are saved as they change, including when recovery is disabled. Recovery also restores the selected category, each category's history cursor, held output, scroll position, comments setting, click-through, task context, and unsent task/context text. Window bounds use native screen coordinates. A disconnected or rearranged display is handled by moving the window onto an available screen. An interrupted visible draft is marked as such and kept out of accepted history and model context; Latest returns to the completed output.

Recovery writes private rolling checkpoints under the application data directory's `recovery` folder, retaining the current and previous complete version for that run. Serialization and disk writes run in a background thread. Checkpoints normally update every two seconds and before rendering completed output. The last unsaved interval, unfinished transcription, and model work not yet received cannot be recovered. Raw audio, screenshots and credentials are excluded. The restored app starts with capture paused and does not resume interrupted model requests. Press **Start following** when ready.

Quit and interrupted exits retain recovery copies until explicit deletion; there is no automatic age or session-count pruning. **Resume last saved task** can reopen a prior checkpoint. **Delete saved task sessions…** also removes recovery copies and text archives and disables automatic storage and recovery. Window placement contains only geometry and is kept separately. If saving fails, the app shows a notice and preserves the previous complete checkpoint. Recovery checkpoints contain the current task state; the separate session archive preserves accepted text and outputs from earlier in the session. Neither is an audio recording, and a transcript is limited to what transcription and the configured context filter accepted.

## Operational record

The app records local metadata for requests, providers, versions, timing, usage when supplied, accepted/discarded results, inspection steps, and explicit useful/needs-work feedback. Raw context, code, audio, images, and credentials are not serialized into that stream. Generation identity includes the source-code hash, not just a possibly dirty Git commit.

When operational diagnostics are enabled, a UI heartbeat also runs during mouse tracking. If it stops advancing for five seconds, a background monitor saves Python thread stacks under `~/Library/Application Support/Over The Shoulder Coder/diagnostics/ui-stalls`. Only the latest three reports are kept. They contain stack locations and timing, not local variable values, captured content, or credentials. Stack collection is independent of the optional restart monitor, which lives outside the UI process so a frozen Python/native event loop cannot disable it.

```sh
python ots.py ops
python ots.py ops --output /tmp/otsc-operations.html
python ots.py ops --recovery-exercise --output /tmp/otsc-recovery
```

Latency is separated by quick/deep lanes. Token counts are reported only when returned by the provider. Dollar costs are not fabricated from subscription access or missing pricing data. Recovery exercises are labeled as controlled exercises, not field incidents.

If a provider fails, existing useful work remains available. If diagnostics storage fails, capture/inference continues. If a session file is corrupt or unsupported, the current task is kept. Restoring an older task does not permit an old in-flight model response to replace it.

## Optional bounded inspection

**Inspect context before deep responses** adds a single model-directed loop over the supplied snapshot. It can read selected complete files, look up observed fragments or relevant observations, validate a previous patch against a fixture, and stop. It cannot obtain new host paths, capture targets, shell execution, writes, or network access.

The default remains the existing standard workflow. Inspection has a three-step and 30-second inspection budget, followed by the normal response generation. Its latency and outcomes can be compared with the standard path using the eval runner.

## Evaluations

```sh
python ots.py eval
python ots.py eval --live --split development --output /tmp/otsc-development
python ots.py eval --live --split holdout --output /tmp/otsc-holdout
python ots.py eval --live --inspection --limit 4 --output /tmp/otsc-inspection
```

The first command validates the offline corpus without model calls. Live runs create private inputs/outputs, checks, critiques, manifests, and an HTML report. A matching saved judge reference check can be supplied with `--reference-check`. See `evals/protocol.md` for reference-label provenance and limitations.

Current deep-text evals and recording replays include task planning and record the plan decision. They do not invoke the separate image renderer; manifests identify this limit, and image briefs alone do not count as successful drawings. The separate [task-planning development review](task-planning.md) includes actual image API generation/revisions and native image presentation checks.

Use `--cases missing-02,bounds-01` for a targeted development run. After correcting an evaluator, `--replay /path/to/original-run --reference-check /path/to/judge-reference-check.json --output /path/to/new-run` rechecks recorded development responses without generating replacements. It retains previous judgments and refuses to overwrite the original or replay holdout cases. Semantic review may still call the configured reviewer.

## Release and recovery identity

Keep the application code, prompt/schema hashes, model choices, dependencies, and eval corpus/rubric version together when comparing releases. The source-only exporter prepares reviewable code without Git history, captures, model caches, or credentials:

```sh
python ots.py export-source --output /tmp/otsc-source.zip
```

This prepares an archive; it does not publish anything. `.app` packaging is outside the current scope.

## Separate Say window

The Say window opens at approximately 1024 × 600 and can be moved and resized. Use **Say window** in the toolbar or app menu to show or hide it. It mirrors Say’s selected history entry and held/live state; while following, it keeps streaming even when the main window shows another category. Closing it leaves OTSC running. Its location, size and visibility are remembered.

Its native window-sharing flag always stays Off. Modern ScreenCaptureKit recorders can ignore this legacy flag, so it does not guarantee invisibility in OBS; use target-app/window capture when exclusion is necessary.
