import sys
import unittest


@unittest.skipUnless(sys.platform == "darwin", "AppKit text layout")
class CodeViewTests(unittest.TestCase):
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
