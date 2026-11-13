"""Manual practice controls using the existing AppKit application."""

import AppKit as A
import objc
from Foundation import NSMakeRect, NSObject

from otsc.native import FlippedView, button, color, frame, label, popup, retain_text, scroll_text
from otsc.practice import load_decks
from otsc.settings import save_settings
from otsc.window_state import capture_placement, restore_placement


class PracticeWindow(NSObject):
    def initWithController_(self, controller):
        self = objc.super(PracticeWindow, self).init()
        if self is None:
            return None
        self.controller = controller
        deck_errors = []
        self.decks = load_decks(errors=deck_errors)
        self.cards = []
        self.note = ""
        self.notice = ("Some local decks could not be loaded: " + "; ".join(deck_errors))[:300]
        self.render_key = None
        self.window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(200, 180, 760, 590),
            A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable | A.NSWindowStyleMaskResizable,
            A.NSBackingStoreBuffered, False,
        )
        self.window.setTitle_("Practice session")
        self.window.setReleasedWhenClosed_(False)
        self.window.setSharingType_(A.NSWindowSharingNone)
        self.window.setMinSize_((620, 480))
        self.window.setLevel_(A.NSFloatingWindowLevel)
        self.window.setDelegate_(self)
        self.window.setBackgroundColor_(color("f8f4ec"))
        self.root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 760, 590))
        self.window.setContentView_(self.root)
        self.heading = label(self.root, "Practice at your own pace", size=19, bold=True)
        self.standard_speed = button(self.root, "Standard speed for mocks", self, "standardSpeed:", checkbox=True)
        self.standard_speed.setState_(int(controller.settings.practice_standard_speed))
        self.standard_speed.setToolTip_("Use standard Codex processing for mock requests. Turn off to use the configured live tiers.")
        self.selector = popup(self.root, [d.title for d in self.decks])
        self.start = button(self.root, "Start new practice", self, "start:")
        self.progress = label(self.root, "", bold=True)
        self.instructions = label(self.root, "Choose a problem. Questions arrive only when you press Next. Use your own editor and microphone.")
        self.prompt_scroll, self.prompt = scroll_text(self.root)
        self.card_selector = popup(self.root, ["No clarification selected"])
        self.send = button(self.root, "Send fact / example", self, "send:")
        self.next = button(self.root, "Next question · M3", self, "next:")
        self.repeat = button(self.root, "Show question", self, "repeat:")
        self.mark = button(self.root, "Mark issue", self, "mark:")
        self.review = button(self.root, "Open review", self, "review:")
        self.finish = button(self.root, "Finish", self, "finish:")
        self.status = label(self.root, "", size=12)
        self.next.setToolTip_("Advance to the next prompt and resume live Say and Work.")
        self.repeat.setToolTip_("Show the current question again without another model request.")
        self.finish.setToolTip_("Finish, save the private review, and pause following.")
        self.root.layout_owner = self
        self.relayout()
        state = getattr(controller, "practice", None)
        if state and state.panel:
            restore_placement(self.window, state.panel)
        else:
            self.window.center()
        self.refresh()
        return self

    @objc.python_method
    def relayout(self):
        w, h = self.root.bounds().size
        frame(self.heading, 18, 14, w - 254, 30)
        frame(self.standard_speed, w - 230, 14, 214, 28)
        frame(self.selector, 16, 52, w - 210, 30)
        frame(self.start, w - 188, 52, 170, 30)
        frame(self.progress, 18, 94, w - 36, 24)
        frame(self.instructions, 18, 121, w - 36, 42)
        frame(self.prompt_scroll, 18, 168, w - 36, h - 310)
        frame(self.card_selector, 16, h - 131, w - 210, 30)
        frame(self.send, w - 188, h - 131, 170, 30)
        controls = [(self.next, 164), (self.repeat, 124), (self.mark, 110), (self.review, 106), (self.finish, 74)]
        x = 16
        for item, width in controls:
            frame(item, x, h - 90, width, 30)
            x += width + 4
        frame(self.status, 18, h - 49, w - 36, 42)

    @objc.python_method
    def refresh(self):
        state = getattr(self.controller, "practice", None)
        pending = getattr(self.controller, "practice_pending", None)
        active = bool(state and state.active)
        adaptive = bool(state and state.deck.interviewer)
        self.selector.setEnabled_(not active and not pending)
        self.start.setEnabled_(not active and not pending)
        self.next.setEnabled_(bool(active and (adaptive or state.next_prompt) and not pending))
        self.send.setEnabled_(bool(active and state.cursor and not pending))
        self.repeat.setEnabled_(bool(state and state.current))
        self.mark.setEnabled_(bool(state and state.current and not pending))
        self.review.setEnabled_(bool(state and state.deliveries and not pending))
        self.finish.setEnabled_(bool(active and (not pending or getattr(self.controller, "interviewer_token", None))))
        if state and (active or self.render_key is None):
            self.selector.selectItemWithTitle_(state.deck.title)
        self.progress.setStringValue_(
            f'{state.deck.title} · Question {state.cursor}' + ("" if adaptive else f" of {len(state.deck.prompts)}") + (" · Finished" if not active else "")
            if state else "No practice session started"
        )
        self.instructions.setStringValue_(
            "Answer aloud while following or type as You. Next question (M3) asks the practice partner to respond to your answer."
            if active and adaptive else
            "M3 advances questions; the knob and 7/9 still browse/scroll outputs. Start following (Triangle) when ready to capture your speech and workspace."
            if active else "Choose a problem. Start creates a new task and keeps your previous task saved when session storage is enabled."
        )
        cards = state.available_cards() if active else []
        self.card_selector.setHidden_(adaptive)
        self.send.setHidden_(adaptive)
        if [c.id for c in cards] != [c.id for c in self.cards]:
            self.cards = cards
            self.card_selector.removeAllItems()
            self.card_selector.addItemsWithTitles_([c.label for c in cards] or ["Clarifications appear after a question is sent"])
        self.send.setEnabled_(bool(active and cards and not pending))
        text = (state.current.text if state and state.current else
                "Press Next question to send the first prompt. Nothing advances automatically." if active else
                "Choose a problem and press Start new practice. No microphone or screen capture starts until you choose Start following.")
        if self.note:
            text += "\n\n" + self.note
        key = (state.run_id if state else None, state.cursor if state else 0, text)
        if key != self.render_key:
            retain_text(self.prompt, text)
            self.prompt.scrollRangeToVisible_((0, 0))
            self.render_key = key
        self.status.setStringValue_(
            "Practice partner is responding…" if getattr(self.controller, "interviewer_token", None) else
            "Finishing the current speech chunk before sending…" if pending else self.notice or
            ("Following is active. Take as long as you need." if active and self.controller.running else
             "Capture is paused. Next can also be used with typed context." if active else "Practice reviews stay on this Mac.")
        )

    def standardSpeed_(self, sender):
        self.controller.settings.practice_standard_speed = bool(sender.state())
        if not self.controller.demo:
            try:
                save_settings(self.controller.settings)
            except OSError:
                self.controller.refresh_practice("Mock speed updated for this session. The preference could not be saved.")
                return
        self.controller.refresh_practice("Mock speed updated for the next request.")

    def start_(self, sender):
        self.note = self.notice = ""
        self.controller.start_practice(self.decks[self.selector.indexOfSelectedItem()])

    def next_(self, sender):
        self.note = self.notice = ""
        self.controller.practiceNext_(sender)

    def send_(self, sender):
        index = self.card_selector.indexOfSelectedItem()
        if 0 <= index < len(self.cards):
            self.controller.send_practice_card(self.cards[index].id)

    def repeat_(self, sender):
        self.note = ""
        self.render_key = None
        self.refresh()
        self.prompt.scrollRangeToVisible_((0, 0))

    def mark_(self, sender):
        self.controller.practiceMark_(sender)

    def review_(self, sender):
        self.controller.practiceReview_(sender)

    def finish_(self, sender):
        self.controller.practiceFinish_(sender)

    def windowDidMove_(self, notification):
        self.remember()

    def windowDidResize_(self, notification):
        self.remember()

    def windowWillClose_(self, notification):
        self.remember()
        self.controller.checkpoint_if_enabled(force=True)

    @objc.python_method
    def remember(self):
        state = getattr(self.controller, "practice", None)
        if state:
            state.panel = capture_placement(self.window)

    @objc.python_method
    def dispose(self):
        self.remember()
        self.window.setDelegate_(None)
        self.window.orderOut_(None)
