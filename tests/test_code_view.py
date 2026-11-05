import sys
import unittest


@unittest.skipUnless(sys.platform == "darwin", "AppKit text layout")
class CodeViewTests(unittest.TestCase):
    def test_final_annotated_line_fits_at_bottom_after_width_changes(self):
        import AppKit as A
        from Foundation import NSDate, NSMakeRect, NSRunLoop

        from otsc.code_rendering import code_document
        from otsc.code_view import code_scroll
        from otsc.models import LineAnnotation
        from otsc.native import FlippedView

        A.NSApplication.sharedApplication()
        window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 800, 500), A.NSWindowStyleMaskTitled, A.NSBackingStoreBuffered, False)
        window.setReleasedWhenClosed_(False)
        root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 800, 500))
        window.setContentView_(root)
        scroll, text = code_scroll(root)
        code = "\n".join(f"value_{i} = {i}" for i in range(273))
        notes = [LineAnnotation(line=i+1, explanation="This deliberately long annotation wraps onto additional lines and must not hide the source line beneath it. " + str(i)) for i in range(273)]
        document = code_document(code, notes, language="python")
        text.set_document(document, "python", "fixture.py")
        try:
            for width in (774, 500, 900):
                scroll.setFrameSize_((width, 400))
                NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.02))
                clip = scroll.contentView()
                clip.scrollToPoint_((0, max(0, text.frame().size.height - clip.bounds().size.height)))
                scroll.reflectScrolledClipView_(clip)
                last = text.row_rects((len(document.rows)-1, len(document.rows)))[0][1]
                visible = scroll.documentVisibleRect()
                self.assertLessEqual(last.origin.y + last.size.height + 10, visible.origin.y + visible.size.height)
                self.assertIn(273, [row.new_line for row, _ in text.visible_row_rects()])
        finally:
            window.orderOut_(None)

    def test_visible_rows_match_layout_after_scrolling_reflow_and_replacement(self):
        import AppKit as A
        from Foundation import NSMakeRect

        from otsc.code_rendering import code_document
        from otsc.code_view import code_scroll
        from otsc.native import FlippedView

        A.NSApplication.sharedApplication()
        root = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, 600, 300))
        scroll, text = code_scroll(root)
        content = "\n".join(f'value_{i} = "Unicode 🧭 λ and a long line that wraps when the viewport narrows: {i}"' for i in range(90))
        document = code_document(content, language="python")
        text.set_document(document, "python", "fixture.py")
        for width in (600, 280, 520):
            scroll.setFrameSize_((width, 300))
            for origin in (0, 300, 700):
                scroll.contentView().scrollToPoint_((0, origin))
                scroll.reflectScrolledClipView_(scroll.contentView())
                visible = text.visible_row_rects()
                all_rows = text.row_rects()
                expected = {row.new_line: bounds for row, bounds in all_rows}
                self.assertTrue(visible)
                self.assertLess(len(visible), len(all_rows))
                for row, bounds in visible:
                    self.assertAlmostEqual(bounds.origin.y, expected[row.new_line].origin.y, places=1)
                    self.assertAlmostEqual(bounds.size.height, expected[row.new_line].size.height, places=1)
        replacement = code_document("replacement = 1\n", language="python")
        text.set_document(replacement, "python", "fixture.py")
        scroll.contentView().scrollToPoint_((0, 0))
        self.assertEqual(str(text.string()), replacement.text)
        self.assertEqual([row.new_line for row, _ in text.visible_row_rects()], [1])
