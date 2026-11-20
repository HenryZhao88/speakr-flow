import unittest
from unittest import mock

from src import paste


class FakeClipboard:
    """Stands in for NSPasteboard: a change counter plus contents."""

    def __init__(self, items):
        self.items = items
        self.count = 1

    def write_text(self, text):
        self.items = [{"public.utf8-plain-text": text.encode()}]
        self.count += 1


class PasteRestoresClipboardTests(unittest.TestCase):
    def setUp(self):
        self.clip = FakeClipboard([{"public.png": b"image-bytes"}])
        self.pasted = []

        def restore(items):
            self.clip.items = items
            self.clip.count += 1

        patches = [
            mock.patch.object(paste, "RESTORE_DELAY", 0),
            mock.patch.object(paste, "_accessibility_trusted", return_value=True),
            mock.patch.object(paste, "_copy_text", side_effect=self.clip.write_text),
            mock.patch.object(paste, "_snapshot_clipboard", side_effect=lambda: list(self.clip.items)),
            mock.patch.object(paste, "_restore_clipboard", side_effect=restore),
            mock.patch.object(paste, "_change_count", side_effect=lambda: self.clip.count),
            mock.patch.object(paste, "_paste_with_quartz",
                              side_effect=lambda: self.pasted.append(self.clip.items)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_pastes_transcript_then_puts_old_clipboard_back(self):
        paste.paste_text("hello")

        self.assertEqual(self.pasted, [[{"public.utf8-plain-text": b"hello"}]])
        self.assertEqual(self.clip.items, [{"public.png": b"image-bytes"}])

    def test_empty_clipboard_is_restored_as_empty(self):
        self.clip.items = []
        paste.paste_text("hello")
        self.assertEqual(self.clip.items, [])

    def test_keeps_a_copy_made_while_pasting(self):
        def user_copies():
            self.pasted.append(self.clip.items)
            self.clip.write_text("copied meanwhile")

        with mock.patch.object(paste, "_paste_with_quartz", side_effect=user_copies):
            paste.paste_text("hello")

        self.assertEqual(self.clip.items, [{"public.utf8-plain-text": b"copied meanwhile"}])

    def test_restore_can_be_turned_off(self):
        paste.paste_text("hello", restore_clipboard=False)
        self.assertEqual(self.clip.items, [{"public.utf8-plain-text": b"hello"}])

    def test_missing_accessibility_leaves_transcript_on_clipboard(self):
        with mock.patch.object(paste, "_accessibility_trusted", return_value=False):
            with self.assertRaises(PermissionError):
                paste.paste_text("hello")
        self.assertEqual(self.clip.items, [{"public.utf8-plain-text": b"hello"}])

    def test_snapshot_failure_still_pastes(self):
        with mock.patch.object(paste, "_snapshot_clipboard", side_effect=RuntimeError("boom")):
            paste.paste_text("hello")
        self.assertEqual(self.pasted, [[{"public.utf8-plain-text": b"hello"}]])


class RealPasteboardRoundTripTests(unittest.TestCase):
    """Exercises the actual NSPasteboard snapshot/restore on a private
    pasteboard, so the user's clipboard is never touched."""

    def test_snapshot_and_restore_preserve_every_type(self):
        try:
            from AppKit import NSPasteboard, NSPasteboardItem
        except ImportError:
            self.skipTest("AppKit not available")
        from Foundation import NSData

        pb = NSPasteboard.pasteboardWithUniqueName()
        self.addCleanup(pb.releaseGlobally)
        item = NSPasteboardItem.alloc().init()
        item.setString_forType_("plain", "public.utf8-plain-text")
        item.setData_forType_(NSData.dataWithBytes_length_(b"\x89PNG", 4), "public.png")
        pb.clearContents()
        pb.writeObjects_([item])

        with mock.patch.object(paste, "_general_pasteboard", return_value=pb):
            snapshot = paste._snapshot_clipboard()
            pb.clearContents()
            pb.setString_forType_("transcript", "public.utf8-plain-text")
            paste._restore_clipboard(snapshot)

        restored = pb.pasteboardItems()[0]
        self.assertEqual(restored.stringForType_("public.utf8-plain-text"), "plain")
        self.assertEqual(bytes(restored.dataForType_("public.png")), b"\x89PNG")


if __name__ == "__main__":
    unittest.main()
