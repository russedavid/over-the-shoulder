"""A second native view of the existing Say selection."""

import AppKit as A
import objc
from Foundation import NSMakeRect, NSObject

from otsc.native import FlippedView, color, frame, retain_text, scroll_text, set_overlay_appearance
from otsc.window_state import WindowPlacement, restore_placement


class SayWindow(NSObject):
    def initWithController_(self, controller):
        self = objc.super(SayWindow, self).init()
        if self is None:
            return None
        self.controller = controller
        self.display_identity = None
        self.updating = False
        self.inverted = True
        x, y, width, height = controller.settings.say_window_bounds
        style = (A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable
                 | A.NSWindowStyleMaskMiniaturizable | A.NSWindowStyleMaskResizable)
        self.window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(x, y, width, height), style, A.NSBackingStoreBuffered, False)
        self.window.setTitle_("Say · Over The Shoulder Coder")
        self.window.setSharingType_(A.NSWindowSharingNone)
        self.window.setReleasedWhenClosed_(False)
        self.window.setMinSize_((360, 220))
        self.window.setLevel_(A.NSFloatingWindowLevel)
        self.root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, width, height))
        self.window.setContentView_(self.root)
        self.scroll, self.text = scroll_text(self.root)
        self.scroll.on_user_scroll = lambda: self.controller.hold_say_selection(force=True)
        self.text.setFont_(A.NSFont.systemFontOfSize_(18))
        self.text.setDelegate_(self)
        self.scroll.setBorderType_(A.NSNoBorder)
        self.apply_theme()
        self.root.layout_owner = self
        self.relayout()
        bounds = self.window.frame()
        restore_placement(self.window, WindowPlacement(frame=tuple(float(v) for v in (*bounds.origin, *bounds.size))))
        self.window.setDelegate_(self)
        return self

    @objc.python_method
    def relayout(self):
        if hasattr(self, "scroll"):
            width, height = self.root.bounds().size
            frame(self.scroll, 8, 8, width - 16, height - 16)

    @objc.python_method
    def present(self, text, identity):
        self.updating = True
        try:
            if identity != self.display_identity:
                self.text.setSelectedRange_((0, 0))
                self.scroll.contentView().scrollToPoint_((0, 0))
            retain_text(self.text, text)
            self.display_identity = identity
        finally:
            self.updating = False

    @objc.python_method
    def remember_placement(self):
        bounds = self.window.frame()
        self.controller.settings.say_window_bounds = tuple(
            int(v) for v in (*bounds.origin, *self.root.bounds().size))
        self.controller.save_recovery_checkpoint()

    @objc.python_method
    def set_inverted(self, enabled):
        self.inverted = bool(enabled)
        self.apply_theme()

    @objc.python_method
    def apply_theme(self):
        inverted = bool(getattr(self, "inverted", True))
        overlay = bool(self.window.ignoresMouseEvents())
        bg_hex = "000000" if inverted else "ffffff"
        fg_hex = "ffffff" if inverted else "000000"
        self.root.inverted = inverted
        self.root.background_hex = bg_hex
        self.window.setAppearance_(
            A.NSAppearance.appearanceNamed_(A.NSAppearanceNameDarkAqua if inverted else A.NSAppearanceNameAqua)
        )
        fg = color(fg_hex)
        bg = color(bg_hex)
        if overlay:
            self.root.background_alpha = 0.0
        else:
            self.window.setBackgroundColor_(bg)
            self.root.background_alpha = 1.0
            self.scroll.setBackgroundColor_(bg)
            self.text.setBackgroundColor_(bg)
        self.text.setTextColor_(fg)
        self.text.setInsertionPointColor_(fg)
        self.root.setNeedsDisplay_(True)
        self.text.setNeedsDisplay_(True)

    @objc.python_method
    def set_click_through(self, enabled):
        self.window.setIgnoresMouseEvents_(enabled)
        set_overlay_appearance(self.window, self.root, enabled, panes=[(self.scroll, self.text)], root_alpha=0.0)
        self.apply_theme()

    def textViewDidChangeSelection_(self, notification):
        if not self.updating and self.text.selectedRange().length:
            self.controller.hold_say_selection(force=True)

    def windowDidMove_(self, notification):
        self.remember_placement()

    def windowDidResize_(self, notification):
        self.remember_placement()

    def windowShouldClose_(self, sender):
        self.controller.set_say_window_visible(False)
        return False

    @objc.python_method
    def dispose(self):
        self.window.setDelegate_(None)
        self.text.setDelegate_(None)
        self.root.layout_owner = None
        self.window.orderOut_(None)
        self.window.close()
