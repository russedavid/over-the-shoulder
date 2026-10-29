# Over The Shoulder Coder

**You operate the tools. The AI follows your work.**

Over The Shoulder Coder (OTSC) offers a third approach alongside computer-use agents and coding agents: contextual AI assistance while the human stays in complete control. Computer-use agents can operate interfaces; coding agents can work directly in a repository and shell. OTSC builds context from what you see and hear, then helps you decide what to do next.

You navigate applications, run commands, and apply changes. OTSC follows screen captures and the conversation to explain errors, suggest next steps, write annotated code, propose source-backed diffs, and develop system designs. Questions and objections from other people become part of the task context, with your microphone and the other audio channel kept separate. You choose when to start or pause capture and which suggestions to use.

[Source repository](https://github.com/russedavid/over-the-shoulder) · [Project page](https://davidrussell.dev/projects/otsc)

## Help wherever the work happens

The AI does not need direct access to the target shell, repository, or filesystem to help. OTSC runs on your Mac and follows the work visible on your screen, including environments reached through a browser or remote session.

- **Debugging in a cloud provider's console.** Work through logs, metrics, settings, and deployment status while OTSC helps interpret the evidence and suggests the next check. A teammate's explanation of a recent change can inform the investigation alongside the screen.
- **Working on an edge device through browser-based SSH.** Read remote command output or a visible code excerpt, get an explanation or proposed correction, and decide what to run yourself. No agent needs to be installed on the device or given direct access to its filesystem.
- **Working through a design or debugging session with other people.** Bring their questions, constraints, and objections into the code, explanation, or diagram you are creating while retaining control of the decisions and changes.

A local project connection is optional. Without one, OTSC works from captured visual and spoken evidence; it keeps observed code fragments distinct from verified files and proposed changes. You can inspect a suggestion, hold it on screen, or return to it later while the task continues.

## Run it

macOS 13 or later, Python 3.13, and [uv](https://docs.astral.sh/uv/). Install Tesseract (`brew install tesseract`) for the local credential-redaction pass. The screen text used for assistance is read by Astra, not that local pass.

```sh
uv sync --python 3.13 --extra mac
python ots.py
```

`ots.py` uses this checkout's `.venv` automatically, so there is no activation step. The former `test.py` and `lib/main.py` entry points launch the same application without starting anything when imported.

To try the interaction without credentials or capture:

```sh
python ots.py --demo
python ots.py --design-demo
```

These are explicitly synthetic examples. The app menu can load either example; they exercise the same response and rendering paths as live assistance. Quit and relaunch normally to leave the synthetic demo.

## Configure once, then work

Settings lets you choose separate quick and deep models: Codex CLI, OpenAI, Google Gemini, Anthropic, Groq, or an OpenAI-compatible endpoint. The defaults use GPT-6 Luna with `none` reasoning and Fast processing for quick replies and GPT-6 Astra at medium reasoning with Fast processing for deeper work, through the existing Codex sign-in. The **Codex Fast** checkbox saves processing speed separately from reasoning effort. Saved Codex Spark quick-reply settings migrate automatically to Luna; other custom model choices remain editable. API keys are saved in macOS Keychain; a blank key field preserves an existing key. Standard provider environment variables are also supported.

Continuous screen reading uses **GPT-6 Astra, low reasoning, Fast processing**, at full screenshot resolution. A separate Astra low/Fast worker maintains accumulated context and the observed workspace. These workers use the existing Codex sign-in; the `ocr` and `context_builder` preferences are saved separately from the answer models.

Each deep call first reviews the task plan, then produces the named outputs in the same call. Minor clarifications keep the contract, while a different deliverable can change it. The **Review the plan and generate deep output in one call** setting is on by default; turn it off to use the separately configured planner. Enable **Debug** and select **Plan** to read the decision and reason. Plans can define unfamiliar JSON structures as well as text, annotated code, and generated images. The separate planner and image models are editable in the lower part of Settings.

Quick and deep follow-ups independently check whether another answer is warranted at all. A quick reply can address new evidence while an older deep answer is still running. Repeated OCR, inconsequential conversation, and changes to the context builder's wording keep the current output and do not add history entries. New questions, changed requirements, relevant code/errors, or meaningful task progress can release a new quick/deep response. **Help now** always bypasses this gate. The latest decision is visible under **Debug → Context**; see [automatic refresh checks](docs/automatic-refresh.md).

1. Let the captured work establish the task, or open **Task…** to describe it and add typed context as yourself, another person, an uncertain speaker, or a screen/code excerpt. The task editor is collapsed by default.
2. **Capture now** reads one screen with Astra. **Help now** (Cmd-Return) finishes the current speech chunk and asks from the latest available context while a fresh screen reading runs. If there is no context yet, it waits for that first reading. **Start following** continuously checks the selected screen alongside audio capture and transcription. Changed pixels go through Astra OCR; byte-identical frames with an accepted reading skip OCR and are checked again after half a second. Explicit Capture now and Help now request a fresh reading.
3. Choose an output from the always-visible list: code, changes, instructions, images, suggested replies, or other task-defined sections. The selected type is highlighted. Red badges count available versions newer than that type's viewing position. **Copy clean** omits teaching notes; **Copy with comments** includes them. Images export as PNG, structured sections as JSON, and changes as diffs.
4. **Older** and **Newer** browse only the selected type's history and keep the version held—even at the newest entry. **Latest** resumes updates for that type. Every type remembers its own position; changing an explanation does not advance code history. Selecting a type, Pin, and selecting output text hold the pane. Cmd-Shift-I toggles click-through while keeping text and badges opaque; the Dock icon restores interaction.
5. **Debug** reveals Plan, response details, raw Context, Observed files, and Events. Normal mode shows actionable content and relevant error notices. **Sharing: Off**, available inside Task… or Debug, is the default on every launch. The window stays visible during screenshots. Sharing On hides it for this app's screenshots with a 10 ms preparation delay, then restores it before OCR.

**Capture window** opens a transparent, movable, resizable frame. Drag its title bar to any display and grab an edge or corner to resize it. The clear area inside the border is the screenshot area; the border and title bar are excluded. Changes apply to subsequent captures. Click **Hide frame** or close the frame when done: the selected area stays active and is saved. Reopen **Capture window** to adjust it. Choose **Capture primary display** from the app menu to return to full-primary-display capture. Selecting or resizing the frame does not start capture or call a model. Displays above or left of the primary use signed global coordinates; a selection can span displays.

Capture starts only from an explicit control. Screen, microphone, and system audio can be enabled separately. macOS may request Screen & System Audio Recording and Microphone permissions for the launcher/Python application. After changing permissions, relaunch if capture still fails.

System audio now defaults to an **audio-only Core Audio process tap** on macOS 14.2+. It does not create a display or ScreenCaptureKit stream. Screenshots retain the original one-shot PyAutoGUI/Pillow path. macOS can still show its normal recording/privacy indicators. The `screencapturekit` option in Settings preserves the legacy system-audio backend for older Macs; it can activate a screen-sharing indicator.

Image generation uses the configured OpenAI image API account, separately from Codex subscription access. It is called only when the task plan requests a new or revised image. Provider failures stay visible without discarding usable text. See [task planning and image checks](docs/task-planning.md) for measured examples and current quality limits.

Microphone and system audio remain separate channels with configurable speaker roles. These are attribution hints, not voice identification; headphones reduce the chance of remote speech also entering your microphone. Choose Groq/OpenAI transcription with its own credential, or install the optional local recognizer:

```sh
uv sync --python 3.13 --extra mac --extra local-asr
```

Local transcription loads its model on first use and may download model weights. No model download or audio transcription starts during ordinary app launch.

Code is displayed with ordinary language comments and a separate source-line gutter. **Changes** opens a colored diff with Old/New line numbers and **Current / Proposed** views. **Copy patch** exports only real edits; **Copy with comments** copies the proposed code with teaching comments. See [code and diff rendering](docs/code-and-diff-rendering.md).

## MIDI controls

A dedicated MIDI controller keeps OTSC controls out of the Cmd/Ctrl/Option (Alt) keyboard-shortcut space used by your editor, terminal, browser, and macOS. It gives you physical controls for requesting help, browsing output, and moving or resizing the overlay. In MIDI mode, the keypad suppresses its normal keyboard, macro, Fn, and volume actions, so operating OTSC does not type into the active application or trigger those shortcuts.

These bindings match the note map in the [custom Keychron K0 Max MIDI firmware](https://github.com/russedavid/k0-max-midi). Install that firmware following its instructions, connect the keypad over **USB in Cable mode**, and press the knob to enter MIDI mode; cyan lighting indicates that it is active. The keypad starts in keyboard mode after power-up, and another knob press returns to keyboard mode. This firmware's MIDI transport requires USB; Bluetooth and the 2.4 GHz receiver carry keyboard input only.

The layout below shows each physical control, its MIDI note number, and its OTSC function. Knob turns browse older/newer versions within the selected output type; `/` and `*` switch types, and Enter resumes live updates for the selected type. M3/M4/M5 open Debug views; M1/M2 return to actionable output.

```text
MIDI channel 1. Bracketed numbers are MIDI note numbers.

+-------------------+-----------------+-----------------+-----------------+-----------------+
| KNOB              | Circle [38]     | Triangle [39]   | Square [40]     | X [41]          |
| CCW 36: Older     | Help now        | Follow/pause    | Freeze/unfreeze | New task        |
| CW 37: Newer      |                 |                 |                 |                 |
| Press: MIDI/keys  |                 |                 |                 |                 |
+-------------------+-----------------+-----------------+-----------------+-----------------+
| M1 [42]           | Num/Clear [43]  | / [44]          | * [45]          | - [46]          |
| Outputs           | Show/hide       | Prev type       | Next type       | Smaller         |
+-------------------+-----------------+-----------------+-----------------+-----------------+
| M2 [47]           | 7 [48]          | 8 [49]          | 9 [50]          | + [51]          |
| Replies           | Page up         | Move up         | Page down       | Bigger          |
+-------------------+-----------------+-----------------+-----------------+                 |
| M3 [52]           | 4 [53]          | 5 [54]          | 6 [55]          |                 |
| Context           | Move left       | Move down       | Move right      |                 |
+-------------------+-----------------+-----------------+-----------------+-----------------+
| M4 [56]           | 1 [57]          | 2 [58]          | 3 [59]          | Enter [60]      |
| Observed files    | Copy clean      | Center window   | Capture now     | Latest / live   |
+-------------------+-----------------------------------+-----------------+                 |
| M5 [61]           | 0 [62]                            | . [63]          |                 |
| Debug events      | Voice start/stop                  | Click-through   |                 |
+-------------------+-----------------------------------+-----------------+-----------------+
```

OTSC listens on **MIDI channel 1** (channel `0` in mido). Only note-on messages with positive velocity trigger actions. Knob detents are never debounced; other buttons retain per-note 150 ms duplicate protection. Pressing the knob changes keyboard/MIDI mode in the hardware and is not assigned an app action. The app connects to the first input and reconnects when it returns; set `OTSC_MIDI_PORT` to choose a specific input.

| Key | MIDI note | Action |
|---|---:|---|
| Knob counterclockwise / clockwise | 36 / 37 | Older / Newer version of the selected type; remain held. |
| Circle | 38 | Help now. |
| Triangle | 39 | Start / pause following. |
| Square | 40 | Freeze / unfreeze output. |
| X | 41 | Clear and start a new task. |
| M1 / M2 | 42 / 47 | Return to actionable outputs / suggested replies (or quick guidance); leave Debug. |
| M3 / M4 / M5 | 52 / 56 / 61 | Enter Debug and select Context / Observed files / Events. |
| Num/Clear | 43 | Show / hide window. |
| / and * | 44 / 45 | Previous / next output type; preserve each type's viewing position. |
| - and + | 46 / 51 | Shrink / enlarge in 50-pixel steps, respecting minimum size. |
| 7 and 9 | 48 / 50 | Page up / down in the current pane; freeze it and stop at its edges. |
| 8 / 4 / 5 / 6 | 49 / 53 / 54 / 55 | Move up / left / down / right in the traditional arrow arrangement. |
| 1 | 57 | Copy clean output. |
| 2 | 58 | Center window. |
| 3 | 59 | Capture now. |
| Enter | 60 | Latest output; resume live updates. |
| 0 | 62 | Start / finish a voice question and request help. |
| . | 63 | Toggle click-through: at most 5% background opacity, fully opaque output text. |

See the [printable keypad layout](docs/midi-keypad.txt). M1–M5 select output views within the one task workflow.

Voice controls use the configured audio inputs. When following continuously, finishing a voice question keeps that capture running; a standalone voice recording closes its inputs when the question ends. MIDI callbacks enqueue actions for the AppKit thread and do not touch the window from the MIDI thread.

## Context and proposed changes

Observed files are bounded, versioned **fragments**, with source observations and known line positions. A spoken description cannot become an observed file. When an example replaces a visible excerpt, the app shows an excerpt diff and preserves its partial status.

**Project…** explicitly connects a folder. The app reads a bounded selection of text source files, respects Git ignore rules, skips symlinks, binary files, common credential files, and detected secrets. The selected snapshot may be sent to the configured model. Verified diffs are calculated by the app against the exact file contents in that snapshot. The app does not apply edits to your actual project.

Each answer uses an immutable snapshot: the last five minutes of screen readings and separately attributed transcripts, accumulated context, the observed/selected workspace, and the previous substantive answer. Initial assistance and Help now start both lanes immediately. During automatic following, each idle lane can take the latest evidence independently. Quick assistance makes its answer-or-no-change decision in its own call; it does not wait for deep planning. An older deep result can publish its artifacts without replacing a newer quick reply. The background context builder adds, revises, or retires source-linked working notes and observed fragments. It cannot edit your project or change user-confirmed constraints and decisions.

Capture, context building, and answers progress independently. Incoming evidence is available immediately for the next snapshot and does not cancel a useful answer already in progress. A newer request or explicit task/project change still supersedes old work; a late quick response cannot replace deep output. Memory rewrites without new evidence do not request another answer. When new evidence is semantically equivalent, each lane can retain its current answer without publishing another version. An additional publication check suppresses identical automatic outputs whose only changes are citations or plan-review metadata. Help now uses available context without waiting behind an OCR or context-building call. Resizing and copying never invoke a model.

Diagrams remain first-class artifacts. A system-design request produces an image brief and a generated PNG; follow-ups can edit the existing image using its stable section identity. Legacy saved node/edge diagrams retain SVG support. Code retains line-by-line teaching notes and clean copy. The five-minute stream and accumulated memory supply evidence for any of these outputs.

Quick replies answer the pressing question without generating a second code proposal. Existing artifacts stay visible during those replies; deeper work supplies the annotated code, diff, or drawing. Editor line numbers are separated from source code during OCR, and indentation changes count as meaningful changes.

Each named output has its own history, with up to 24 recent versions plus an older held version. Red badges count versions newer than its cursor; a never-opened type counts all its retained versions. Completed images add image versions without duplicating code history. Pending renders do not count as available versions. Debug Events retains the raw recent response timeline. Saved sessions preserve all per-type cursors and badges separately from the latest task context. See [output navigation](docs/output-navigation.md).

Optional file-cache updates are validated separately from the answer. Unconfirmed entries are excluded without discarding useful assistance or creating a misleading diff. Code with missing or misaligned explanations receives at most one bounded annotation-only repair; the code itself is preserved. See the [validation fix and replay results](docs/validation-fix.md).

Local transcription flushes at speech pauses, checking audio every 100 ms, with a five-second maximum by default. Microphone/system queues remain separate, and Help now still flushes immediately. In Settings, **Flush at pauses** enables this behavior and **Max audio (s)** sets the ceiling. Disable pause flushing to retain fixed batching.

Codex responses stream over a local stdio connection using the existing sign-in. Each turn is ephemeral and uses only the supplied context; there is no listening network server or shared conversation history between tasks. Quick guidance and suggested replies can show provisional text while their selected type is following Latest. Only validated completions enter history; a held view is not replaced by a draft.

The hourly assistance limit counts answer requests, not OCR, context-building, transcription calls, or dollars. Continuous following makes ongoing OCR and context calls as well as answers. One successful OCR call starts the next immediately; failed OCR/context calls back off, and Pause cancels in-flight work. A request normally uses quick/deep models and can add one annotation-repair call when needed. Provider quotas still apply. Failed requests retain existing work; the app does not silently switch providers.

## Keep and inspect a task

The app menu adds **Task details…** for constraints and confirmed decisions, **Save task session**, and **Open task session…**. **Remember sessions locally** is on by default. It saves restorable checkpoints and a separate text archive of accepted speech, OCR, typed context, and published outputs, preserving earlier discussion after it leaves the live context window. Files stay in `~/Library/Application Support/Over The Shoulder Coder/sessions/` until explicitly deleted; closing the window does not delete them. Raw audio, screenshots, and credentials are excluded. **Resume last saved task** restores the latest prior checkpoint with capture paused. **Delete saved task sessions…** removes the saved files after confirmation and disables further saving.

**Inspect context before deep responses** is optional and off by default. A single model can choose a few read-only operations on the already supplied snapshot before producing the normal deep response. The app enforces three inspection steps and a 30-second inspection budget. See the [operating guide](docs/operating-guide.md) for controls, storage, recovery, and deletion.

Local diagnostics record bounded operational metadata: versions, request timing, token usage when supplied, errors, stale responses, and explicit useful/needs-work feedback. Captured content and proposals are excluded from this diagnostic stream. It does not estimate dollar costs from missing pricing data.

```sh
python ots.py ops --output /tmp/otsc-operations.html
python ots.py ops --recovery-exercise --output /tmp/otsc-recovery
```

## Verification and implementation

The desktop application uses **Python, PyObjC, and AppKit**, with one task workflow, independent quick and deep assistance, and optional click-through presentation.

```sh
uv run --extra mac python -m unittest discover -s tests -v
uvx ruff check ots.py otsc evals tests
python ots.py --smoke-test /tmp/otsc-smoke
python ots.py eval
```

Core tests can run outside macOS with `uv sync --extra test`. The native smoke test exercises synthetic quick/deep responses, annotations, clean copy, collaborator replies, excerpt diffs, resizing, selection, click-through, audio queuing, diagrams, and settings construction. It renders only the app's own views under `/tmp`; it does not capture the desktop. Test reports distinguish these checks from live provider, permission, and acoustic testing.

`python ots.py eval` validates the 28-case synthetic corpus without inference. Explicit live evaluations produce a local HTML report containing inputs, responses, checks, and case-specific critiques:

```sh
python ots.py eval --live --split development --output /tmp/otsc-development
python ots.py eval --live --split holdout --output /tmp/otsc-holdout
```

The [evaluation protocol](evals/protocol.md) follows the task-specific error-analysis approach of Hamel Husain and Shreya Shankar. Reference examples and model judgments are assistant-authored and provisional; they are not human calibration or an estimate of field accuracy. The portable CI workflow runs offline checks only.

The [recorded-input evaluation](evals/recordings-protocol.md) covers the archived audio and screenshots with new ASR, OCR, visual interpretation, and current-system quick/deep replays. Its local review UI links each output to its source media and keeps manual verdicts, reference approvals, and corrections separate. Launch it with `.venv/bin/python -m evals.recording_review --port 8767` after preparing the private dataset. Raw recordings and generated evaluation data remain excluded from Git.

The [current native task-continuity study](docs/task-continuity-results.md) exercises continuous OCR, separate-channel transcription, planning, task changes, suppression and native output together. It caught an OCR-to-workspace line-number mismatch, measured the delay before automatic quick answers, and verified stale-result rejection. Held history was checked separately using the exact newly generated code responses. The study uses synthetic inputs and provisional assistant review; application defaults remain unchanged.

The [OCR source-mapping fix](docs/ocr-source-mapping.md) addresses that line-number mismatch. Fresh runs of both failing screenshots now populate the observed workspace and produce correctly numbered diffs. Mapped source preserves indentation and remains subject to exact region, filename and line-origin checks.

An explicit live run is available with `.venv/bin/python tests/live_workflow.py`. It uses a staged code window, locally generated speech, the real local recognizer, and real Codex requests, then verifies the result in the AppKit window. It requires the local-ASR extra, cached speech weights, Codex sign-in, and screen-recording permission. It is not part of the ordinary offline test suite.

`.venv/bin/python tests/live_continuous.py` runs a finite design-and-revision example through full-resolution Astra OCR, actual local speech transcription, the background context builder, and quick/deep answers. Its screen and speech are generated fixtures; it does not open capture hardware. The private report includes both diagrams, exact generation inputs/outputs, memory deltas, audio, and timings. See [continuous context and visual reading](docs/continuous-context.md).

If macOS has no active display, use `.venv/bin/python tests/live_workflow.py --rendered-screen`. This explicitly renders the owned code fixture into an image before running the real OCR, vision, speech-recognition, and model paths. Its report marks desktop capture as untested; it is not an acoustic hardware test.

- [Current implementation and verification boundaries](docs/implementation.md)
- [Evaluation findings, including disputed judgments](docs/evaluation-results.md)
- [Recorded-input findings and review limits](docs/recorded-evaluation-findings.md)
- [Astra medium: Standard/Fast comparison and current models](docs/astra-processing-comparison.md)
- [Interactive walkthrough](docs/portfolio/index.html) and [technical case study](docs/portfolio/case-study.md)
- [Information and action boundaries](docs/threat-model.md)
- [Response contract](docs/assistance-contract.md)
- [Development review and follow-up cases](docs/development-review.md)
- [Product plan](docs/over-the-shoulder-coder-plan.md)
- [Pre-overhaul audit](docs/current-system-audit.md)

Preferences and temporary redacted vision frames use `~/Library/Application Support/Over The Shoulder Coder`; credentials use Keychain. Raw screenshot and cloud-transcription audio files are not persisted. Local ASR and Codex use temporary directories removed after each operation. OCR redaction is a best-effort filter, not a guarantee that every secret in an image is recognizable. Enable vision only for screen content you intend to send to that provider.

Local recordings and captures remain excluded from Git.

`python ots.py export-source --output /tmp/otsc-source.zip` prepares a filtered source archive for review without Git history. It does not publish or package the application.
