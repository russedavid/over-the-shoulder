"""Selectable AppKit code/diff text with a separate source-line gutter."""

import difflib
import math
from bisect import bisect_left, bisect_right

import AppKit as A
import objc
from Foundation import NSMakeRect, NSNotificationCenter
from pygments.token import Comment, Keyword, Name, Number, String
from PyObjCTools import AppHelper

from otsc.code_rendering import language_info
from otsc.native import ReadingScrollView, color
from otsc.telemetry import digest


def utf16_offsets(text):
    offsets = [0]
    for char in text:
        offsets.append(offsets[-1] + (2 if ord(char) > 0xffff else 1))
    return offsets


class CodeTextView(A.NSTextView):
    @objc.python_method
    def queue_document_layout(self):
        if not getattr(self, "code_document", None) or getattr(self, "document_layout_busy", False):
            return
        key = (self.document_signature, self.textContainer().containerSize().width)
        if getattr(self, "complete_layout_key", None) == key or getattr(self, "document_layout_pending", False):
            return
        self.document_layout_pending = True
        AppHelper.callAfter(self.finish_document_layout)

    @objc.python_method
    def finish_document_layout(self):
        self.document_layout_pending = False
        if getattr(self, "document_layout_busy", False) or not getattr(self, "code_document", None):
            return
        container = self.textContainer()
        key = (self.document_signature, container.containerSize().width)
        if getattr(self, "complete_layout_key", None) == key:
            return
        scroll = self.enclosingScrollView()
        position = scroll.contentView().bounds().origin if scroll else None
        previous_key = getattr(self, "complete_layout_key", None)
        at_bottom = bool(scroll and previous_key and previous_key[0] == self.document_signature
                         and self.frame().size.height > scroll.contentView().bounds().size.height + 1
                         and position.y + scroll.contentView().bounds().size.height >= self.frame().size.height - 2)
        self.document_layout_busy = True
        try:
            # Set the complete scroll extent once per edit or width change.
            # Painting still measures and draws only visible rows.
            layout = self.layoutManager()
            layout.ensureLayoutForTextContainer_(container)
            used, extra = layout.usedRectForTextContainer_(container), layout.extraLineFragmentRect()
            height = math.ceil(max(used.origin.y + used.size.height, extra.origin.y + extra.size.height)
                               + 2 * self.textContainerInset().height)
            self.setFrameSize_((self.frame().size.width, max(self.minSize().height, height)))
            self.complete_layout_key = (self.document_signature, container.containerSize().width)
            self.row_geometry_key = None
            if scroll and position is not None:
                clip = scroll.contentView()
                limit = max(0, self.frame().size.height - clip.bounds().size.height)
                left = clip.constrainBoundsRect_(NSMakeRect(-1_000_000, 0, clip.bounds().size.width, clip.bounds().size.height)).origin.x
                clip.scrollToPoint_((left, limit if at_bottom else min(position.y, limit)))
                scroll.reflectScrolledClipView_(clip)
        finally:
            self.document_layout_busy = False

    def drawViewBackgroundInRect_(self, rect):
        A.NSGraphicsContext.saveGraphicsState()
        try:
            A.NSBezierPath.bezierPathWithRect_(self.bounds()).addClip()
            self.draw_code_background(rect)
        finally:
            A.NSGraphicsContext.restoreGraphicsState()

    @objc.python_method
    def draw_code_background(self, rect):
        overlay = bool(self.window() and self.window().ignoresMouseEvents())
        inverted = bool(self.window() and getattr(self.window().contentView(), "inverted", False))
        (A.NSColor.clearColor() if overlay else color("000000" if inverted else "fffdf9")).setFill()
        A.NSRectFillUsingOperation(rect, A.NSCompositingOperationCopy)
        row_fills = ({"add": "10331c", "remove": "3b1416", "change": "3a2e08"} if inverted
                     else {"add": "e6f3e8", "remove": "fbe8e7", "change": "fff0bd"})
        markers = ({"add": "4ee07a", "remove": "ff6b6b", "change": "f2c94c", "indent": "b5aa96"} if inverted
                   else {"add": "18703b", "remove": "aa3438", "change": "896500", "indent": "857a63"})
        for row, bounds in self.visible_row_rects():
            if row.kind in {"add", "remove", "change", "indent"}:
                if not overlay and row.kind != "indent":
                    color(row_fills[row.kind]).setFill()
                    A.NSRectFill(NSMakeRect(0, bounds.origin.y, self.bounds().size.width, bounds.size.height))
                # Keep an opaque, narrow change marker in transparent mode.
                color(markers[row.kind]).setFill()
                A.NSRectFill(NSMakeRect(1, bounds.origin.y, 3, bounds.size.height))

    @objc.python_method
    def row_rects(self, row_slice=None):
        document = getattr(self, "code_document", None)
        if not document or not self.textStorage().length():
            return []
        layout, container = self.layoutManager(), self.textContainer()
        if row_slice is None:
            layout.ensureLayoutForTextContainer_(container)
        inset = self.textContainerInset()
        geometry_key = (getattr(self, "document_signature", None), container.containerSize().width, inset.width, inset.height)
        if getattr(self, "row_geometry_key", None) != geometry_key:
            self.row_geometry_key = geometry_key
            self.row_geometry = {}
        start_row, end_row = row_slice if row_slice is not None else (0, len(document.rows))
        result = []
        for index in range(start_row, end_row):
            row = document.rows[index]
            start, length = self.row_ranges[index]
            if index in self.row_geometry:
                result.append((row, self.row_geometry[index]))
                continue
            if start == self.textStorage().length() and not row.text:
                bounds = layout.extraLineFragmentRect()
                rect = NSMakeRect(inset.width, bounds.origin.y + inset.height, 0, max(17, bounds.size.height))
            elif start >= self.textStorage().length():
                continue
            else:
                glyphs, _ = layout.glyphRangeForCharacterRange_actualCharacterRange_((start, max(1, length)), None)
                bounds = layout.boundingRectForGlyphRange_inTextContainer_(glyphs, container)
                rect = NSMakeRect(bounds.origin.x + inset.width, bounds.origin.y + inset.height,
                                  bounds.size.width, max(bounds.size.height, 17))
            self.row_geometry[index] = rect
            result.append((row, rect))
        return result

    @objc.python_method
    def visible_row_rects(self):
        document = getattr(self, "code_document", None)
        if not document or not document.rows or not self.textStorage().length():
            return []
        scroll = self.enclosingScrollView()
        if scroll is None:
            return self.row_rects()
        visible = scroll.documentVisibleRect()
        origin = self.textContainerOrigin()
        rect = NSMakeRect(max(0, visible.origin.x - origin.x), max(0, visible.origin.y - origin.y),
                          visible.size.width, visible.size.height)
        layout, container = self.layoutManager(), self.textContainer()
        layout.ensureLayoutForBoundingRect_inTextContainer_(rect, container)
        glyphs = layout.glyphRangeForBoundingRect_inTextContainer_(rect, container)
        characters, _ = layout.characterRangeForGlyphRange_actualGlyphRange_(glyphs, None)
        start = max(0, bisect_right(self.row_character_starts, characters.location) - 1)
        end = min(len(document.rows), bisect_left(self.row_character_starts, characters.location + characters.length) + 1)
        return self.row_rects((start, end))

    @objc.python_method
    def set_document(self, document, language, path):
        inverted = bool(self.window() and getattr(self.window().contentView(), "inverted", False))
        signature = digest({"text": document.text, "rows": [vars(row) for row in document.rows],
                            "language": language, "inverted": inverted})
        if getattr(self, "document_signature", None) == signature:
            return
        self.document_signature = signature
        self.source_language = language
        self.row_geometry_key = None
        selection = self.selectedRange()
        scroll = self.enclosingScrollView()
        origin = scroll.contentView().bounds().origin if scroll else None
        anchor = None
        previous = getattr(self, "code_document", None)
        if previous and origin and origin.y > 0 and getattr(self, "source_path", None) == path:
            visible = self.visible_row_rects()
            first = next(((row, rect) for row, rect in visible if rect.origin.y + rect.size.height > origin.y), None)
            if first:
                old_index = next((i for i, row in enumerate(previous.rows) if row is first[0]), None)
                if old_index is not None:
                    matches = difflib.SequenceMatcher(None, [r.text for r in previous.rows], [r.text for r in document.rows],
                                                     autojunk=max(len(previous.rows), len(document.rows)) > 500)
                    for old_start, new_start, length in matches.get_matching_blocks():
                        if old_start <= old_index < old_start + length:
                            anchor = (new_start + old_index - old_start, origin.y - first[1].origin.y)
                            break
        self.source_path = path
        self.code_document = document
        text = document.text
        offsets = utf16_offsets(text)
        paragraph = A.NSMutableParagraphStyle.alloc().init()
        paragraph.setLineSpacing_(2)
        font = A.NSFont.monospacedSystemFontOfSize_weight_(14, A.NSFontWeightRegular)
        space = A.NSString.stringWithString_(" ").sizeWithAttributes_({A.NSFontAttributeName: font}).width
        paragraph.setDefaultTabInterval_(space * 4)
        paragraph.setTabStops_([])
        attrs = {A.NSFontAttributeName: font,
                 A.NSForegroundColorAttributeName: color("ffffff" if inverted else "30291f"), A.NSParagraphStyleAttributeName: paragraph}
        rendered = A.NSMutableAttributedString.alloc().initWithString_attributes_(text, attrs)
        if not document.diff:
            lexer = language_info(language, path)[2]
            if lexer:
                c_cmt, c_kw, c_str, c_num, c_fn = (
                    ("7ee09b", "e29eff", "ffb870", "7cc7ff", "66e3f0") if inverted
                    else ("477356", "8d4d8d", "9d5528", "2b6592", "246778")
                )
                for start, token, value in lexer.get_tokens_unprocessed(text):
                    tone = c_cmt if token in Comment else c_kw if token in Keyword else c_str if token in String else c_num if token in Number else c_fn if token in Name.Function else None
                    if tone and value and 0 <= start < start + len(value) <= len(text):
                        rendered.addAttribute_value_range_(A.NSForegroundColorAttributeName, color(tone),
                                                           (offsets[start], offsets[start + len(value)] - offsets[start]))
        self.row_ranges = []
        position = 0
        row_tones = ({"comment": "7ee09b", "hunk": "c8bfb2", "note": "e0d8cc", "add": "78f09c", "remove": "ff8585"} if inverted
                     else {"comment": "477356", "hunk": "74634e", "note": "74634e", "add": "185d32", "remove": "9b3034"})
        for row in document.rows:
            start, end = offsets[position], offsets[position + len(row.text)]
            self.row_ranges.append((start, end - start))
            tone = row_tones.get(row.kind)
            if tone and end > start:
                rendered.addAttribute_value_range_(A.NSForegroundColorAttributeName, color(tone), (start, end - start))
            for begin, finish in row.emphasis:
                if 0 <= begin < finish <= len(row.text):
                    emphasis_range = (offsets[position + begin], offsets[position + finish] - offsets[position + begin])
                    rendered.addAttribute_value_range_(A.NSUnderlineStyleAttributeName, A.NSUnderlineStyleSingle, emphasis_range)
                    rendered.addAttribute_value_range_(A.NSFontAttributeName, A.NSFont.monospacedSystemFontOfSize_weight_(14, A.NSFontWeightBold), emphasis_range)
            if end > start and row.kind not in {"hunk", "note"}:
                wrapped = paragraph.mutableCopy()
                indent = len(row.text.expandtabs(4)) - len(row.text.expandtabs(4).lstrip())
                wrapped.setHeadIndent_(space * (indent + (2 if row.kind == "comment" else 4)))
                rendered.addAttribute_value_range_(A.NSParagraphStyleAttributeName, wrapped, (start, end - start))
            position += len(row.text) + 1
        self.row_character_starts = [start for start, _ in self.row_ranges]
        self.textStorage().setAttributedString_(rendered)
        self.row_geometry_key = None
        count = self.textStorage().length()
        self.setSelectedRange_((min(selection.location, count), min(selection.length, max(0, count - selection.location))))
        if scroll:
            if origin:
                scroll.contentView().scrollToPoint_(origin)
                scroll.reflectScrolledClipView_(scroll.contentView())
            ruler = scroll.verticalRulerView()
            digits = max((len(str(n)) for row in document.rows for n in (row.old_line, row.new_line) if n is not None), default=2)
            ruler.column_width = max(32, digits * 8 + 8)
            ruler.setRuleThickness_((ruler.column_width * 2 + 20) if document.diff else (ruler.column_width + 24))
            ruler.setNeedsDisplay_(True)
        self.finish_document_layout()
        if scroll and anchor:
            bounds = self.row_rects((anchor[0], anchor[0] + 1))
            if bounds:
                clip = scroll.contentView()
                y = max(0, min(bounds[0][1].origin.y + anchor[1], self.frame().size.height - clip.bounds().size.height))
                clip.scrollToPoint_((origin.x, y))
                scroll.reflectScrolledClipView_(clip)
        self.setNeedsDisplay_(True)



class LineNumberRuler(A.NSRulerView):
    def isFlipped(self):
        return True

    def isOpaque(self):
        return False

    def redraw_(self, notification):
        self.setNeedsDisplay_(True)

    def drawRect_(self, rect):
        A.NSGraphicsContext.saveGraphicsState()
        try:
            A.NSBezierPath.bezierPathWithRect_(self.bounds()).addClip()
            if self.window() and self.window().ignoresMouseEvents():
                self.draw_numbers(rect)
            else:
                objc.super(LineNumberRuler, self).drawRect_(rect)
        finally:
            A.NSGraphicsContext.restoreGraphicsState()

    def drawHashMarksAndLabelsInRect_(self, rect):
        A.NSGraphicsContext.saveGraphicsState()
        try:
            A.NSBezierPath.bezierPathWithRect_(self.bounds()).addClip()
            self.draw_numbers(rect)
        finally:
            A.NSGraphicsContext.restoreGraphicsState()

    @objc.python_method
    def draw_numbers(self, rect):
        overlay = bool(self.window() and self.window().ignoresMouseEvents())
        inverted = bool(self.window() and getattr(self.window().contentView(), "inverted", False))
        (A.NSColor.clearColor() if overlay else color("111111" if inverted else "f3eee5")).setFill()
        A.NSRectFillUsingOperation(rect, A.NSCompositingOperationCopy)
        text = self.clientView()
        document = getattr(text, "code_document", None)
        if not document:
            return
        column = getattr(self, "column_width", 32)
        paragraph = A.NSMutableParagraphStyle.alloc().init()
        paragraph.setAlignment_(A.NSTextAlignmentRight)
        font = A.NSFont.monospacedSystemFontOfSize_weight_(11, A.NSFontWeightRegular)
        tones = ({"add": "5ee886", "remove": "ff7a7a", "change": "f2c94c", "default": "b8b8b8"} if inverted
                 else {"add": "18703b", "remove": "aa3438", "change": "896500", "default": "776956"})
        for row, bounds in text.visible_row_rects():
            point = self.convertPoint_fromView_((0, bounds.origin.y), text)
            if point.y + bounds.size.height < 0 or point.y > self.bounds().size.height:
                continue
            tone = tones.get(row.kind, tones["default"])
            attrs = {A.NSFontAttributeName: font, A.NSForegroundColorAttributeName: color(tone), A.NSParagraphStyleAttributeName: paragraph}
            values = (row.old_line, row.new_line) if document.diff else (row.new_line if row.new_line is not None else row.old_line,)
            for index, number in enumerate(values):
                if number is not None:
                    A.NSString.stringWithString_(str(number)).drawInRect_withAttributes_(NSMakeRect(index * column, point.y + 2, column - 5, 17), attrs)
            if row.marker:
                A.NSString.stringWithString_(row.marker).drawInRect_withAttributes_(NSMakeRect(column * (2 if document.diff else 1), point.y + 1, 14, 18), attrs)


class CodeScrollView(ReadingScrollView):
    def tile(self):
        if getattr(self, "tiling", False):
            return
        self.tiling = True
        try:
            objc.super(CodeScrollView, self).tile()
            ruler = self.verticalRulerView()
            document = self.documentView()
            if not self.rulersVisible() or ruler is None or document is None:
                return
            # AppKit owns clip geometry and ruler insets. Changing its clip
            # frame after super.tile() makes the scrollbar and text disagree.
            clip = self.contentView()
            frame = clip.frame()
            minimum = document.minSize()
            if abs(minimum.height - frame.size.height) > .01:
                document.setMinSize_((minimum.width, frame.size.height))
            document.queue_document_layout()
        finally:
            self.tiling = False


def code_scroll(parent):
    scroll = CodeScrollView.alloc().initWithFrame_(NSMakeRect(0, 0, 400, 300))
    scroll.setHasVerticalScroller_(True)
    scroll.setAutohidesScrollers_(True)
    scroll.setBorderType_(A.NSBezelBorder)
    scroll.setAutomaticallyAdjustsContentInsets_(True)
    scroll.contentView().setAutomaticallyAdjustsContentInsets_(True)
    text = CodeTextView.alloc().initWithFrame_(NSMakeRect(0, 0, 350, 300))
    text.setEditable_(False)
    text.setSelectable_(True)
    text.setRichText_(False)
    text.setVerticallyResizable_(False)
    text.setHorizontallyResizable_(False)
    text.setAutoresizingMask_(A.NSViewWidthSizable)
    text.textContainer().setWidthTracksTextView_(True)
    text.textContainer().setHeightTracksTextView_(False)
    text.textContainer().setContainerSize_((350, 10_000_000))
    text.setTextContainerInset_((12, 12))
    text.setBackgroundColor_(color("fffdf9"))
    scroll.setDocumentView_(text)
    ruler = LineNumberRuler.alloc().initWithScrollView_orientation_(scroll, A.NSVerticalRuler)
    ruler.setClientView_(text)
    ruler.setRuleThickness_(48)
    scroll.setVerticalRulerView_(ruler)
    scroll.setHasVerticalRuler_(True)
    scroll.setRulersVisible_(True)
    scroll.contentView().setPostsBoundsChangedNotifications_(True)
    NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(ruler, "redraw:", A.NSViewBoundsDidChangeNotification, scroll.contentView())
    parent.addSubview_(scroll)
    return scroll, text
