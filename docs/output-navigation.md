# Actionable outputs and per-type history

September 11, 2026. The native Python/AppKit window now centers on the output the user can act on.

## Normal and Debug views

Normal mode always shows three categories: **Say**, **Code & Answers**, and **Visuals**. Say contains the latest proposed words for the user to speak aloud. Code & Answers contains the current working deliverable; code and its source-backed patch share this category. Visuals contains the latest image or legacy diagram. The selected category is highlighted, with a red count for newer available versions. Empty categories remain visible.

Task inference, response bookkeeping and plans remain hidden by default. Debug adds Plan, response details, Context, Observed files and Events. It does not expose every task-defined artifact as an additional user-output category. Task… opens the existing task/context editor. Important code-scope qualifiers and actionable errors remain visible.

## Versions, cursors, and badges

Each category has a stable key and an independent viewing cursor. Most recent completed outputs are available without waiting for another category. A category opened for the first time starts at its latest version. A held category stays on the selected version until Latest/Unpin.

The red bubble is the number of retained versions newer than that cursor. An unopened type counts all its available versions. Reading an explanation does not mark new code as read. When the active type is following live updates, its cursor advances as new content arrives. Selecting a type, browsing backward/forward, Pin, and selecting output text hold the current version.

Older/Newer and the MIDI knob never cross into another type. Reaching the newest version with Newer still holds it. Latest / MIDI Enter resumes the selected type and Say; Unpin resumes only the selected type. `/` and `*` explicitly switch types. Page controls scroll the current content and stop at its edges.

The separate Say window displays the same Say cursor, not a second response history. Its default content size is 1024 × 600. Say can follow updates while the main view shows another category; selecting another main category does not freeze a Say view that is still visible. Holding or browsing Say applies to both views. Selecting text can also hold an in-progress Say draft until Latest is selected. A completed response still enters the normal history independently.

The toolbar/menu toggles the Say window, and its close button hides only that window. Global hide/show and click-through apply to both output windows. Geometry, scroll position, held drafts and visibility are included in recovery checkpoints. The Say window's sharing flag stays Off even when main-window sharing is enabled; this legacy macOS flag does not guarantee exclusion from ScreenCaptureKit recording.

Only changes to the type's content add a version. Carried artifacts, changed citation IDs, and reworded titles do not inflate counts. Code annotations remain part of its output. Reply comparisons preserve the question, channel, and speaker attribution. A pending image can show progress, but does not count as an available newer version until the PNG finishes. The previous completed image remains available during a revision.

Each type retains 24 recent versions plus an older held anchor. The three public categories are never evicted. Retained internal/legacy type records remain bounded; the oldest inactive internal record is evicted if needed. A separate recent raw-response log remains available in Debug. Model context always follows accepted generation results, not the version being browsed.

## Controls and persistence

M1 returns to actionable artifacts and leaves Debug. M2 returns to suggested replies. M3 sends Next question during active practice and opens Context in Debug otherwise; M4 opens Observed files. M5 toggles the capture frame; Events is available in the UI. All channel-1 note numbers, 8/4/5/6 movement, +/- resizing, voice controls, sharing controls, and click-through remain available. Click-through keeps output text and red badges opaque while pane backgrounds remain at most 5% opaque.

Saved sessions include per-type histories, cursors, counts, and the selected type separately from the latest working context. Loading an older checkpoint projects its retained outputs into type histories. Checkpoints contain no raw captures or credentials and do not start capture or inference on restore.

## Verification

All 155 offline tests passed, including new checks for independent cursors, exact badge counts, held versions, unchanged carried artifacts, image readiness, initial quick/deep handoff, reply attribution, retention, and checkpoint restoration.

The native smoke workflow was updated for the actual controls. It uses owned synthetic fixtures, injects the MIDI messages through their normal handler, renders the normal/Debug/image views, and verifies opacity pixels, sidebar highlights/badges, code copying, resizing, image completion, and saved-session recovery. An initial rendering failure exposed transparent sidebar rows appearing black; the corrected renderer paints a light normal background and retains background-only transparency in click-through mode. The final native run passed.

These UI checks made no model calls, captured no desktop or microphone input, and played no audio. They verify presentation and interaction, not new model-quality results.

## Concurrent generation

The three output lanes receive the same initial context snapshot and run asynchronously. Each idle lane can advance to newer evidence while another remains busy. Image planning and rendering have separate workers; speech or code completion cannot cancel a valid visual or detach its pending request. A finished image updates only Visuals and never changes a held code cursor. Unneeded speech/visuals and unchanged answers do not add versions.

M1 opens Code & Answers, M2 opens Say, and / or * cycles Say → Code & Answers → Visuals. Older/Newer and the knob stay in the selected category. Existing Debug, copy, movement, capture and transparency controls remain unchanged.
