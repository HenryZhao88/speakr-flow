import time
import pyperclip

from .diagnostics import logger

V_KEYCODE = 9


def _copy_text(text):
    pyperclip.copy(text)
    # Give the pasteboard a chance to settle; verify when the platform allows.
    for _ in range(3):
        time.sleep(0.03)
        try:
            if pyperclip.paste() == text:
                return
        except Exception:
            return
        pyperclip.copy(text)


def _paste_with_quartz():
    from Quartz import (  # type: ignore[import-not-found]
        CGEventCreateKeyboardEvent,
        CGEventPost,
        CGEventSetFlags,
        kCGEventFlagMaskCommand,
        kCGHIDEventTap,
    )

    down = CGEventCreateKeyboardEvent(None, V_KEYCODE, True)
    up = CGEventCreateKeyboardEvent(None, V_KEYCODE, False)
    CGEventSetFlags(down, kCGEventFlagMaskCommand)
    CGEventSetFlags(up, kCGEventFlagMaskCommand)
    CGEventPost(kCGHIDEventTap, down)
    time.sleep(0.02)
    CGEventPost(kCGHIDEventTap, up)


def _paste_with_pynput():
    from pynput.keyboard import Controller, Key

    kb = Controller()
    with kb.pressed(Key.cmd):
        kb.press("v")
        kb.release("v")


def _accessibility_trusted():
    try:
        import HIServices  # type: ignore[import-not-found]
        return bool(HIServices.AXIsProcessTrusted())
    except Exception:
        # Can't tell — assume yes rather than block pasting.
        return True


# How long to wait after Cmd+V before putting the old clipboard back. The
# target app reads the pasteboard asynchronously when it handles the keystroke;
# restoring too early would paste the old clipboard instead of the transcript.
RESTORE_DELAY = 0.5


def _general_pasteboard():
    from AppKit import NSPasteboard  # type: ignore[import-not-found]
    return NSPasteboard.generalPasteboard()


def _change_count():
    return int(_general_pasteboard().changeCount())


def _snapshot_clipboard():
    """Every item on the clipboard with all its types as raw data, so images,
    rich text and files survive the round trip, not just plain text."""
    items = []
    for item in _general_pasteboard().pasteboardItems() or []:
        types = {}
        for kind in item.types() or []:
            data = item.dataForType_(kind)
            if data is not None:
                types[kind] = data
        if types:
            items.append(types)
    return items


def _restore_clipboard(items):
    from AppKit import NSPasteboardItem  # type: ignore[import-not-found]
    pb = _general_pasteboard()
    pb.clearContents()
    restored = []
    for types in items:
        item = NSPasteboardItem.alloc().init()
        for kind, data in types.items():
            item.setData_forType_(data, kind)
        restored.append(item)
    if restored:
        pb.writeObjects_(restored)


def paste_text(text, restore_clipboard=True):
    """Drop text on the clipboard, fire Cmd+V at whatever has focus, then put
    back whatever was on the clipboard before."""
    snapshot = None
    if restore_clipboard:
        try:
            snapshot = _snapshot_clipboard()
        except Exception as e:
            logger.warning("Could not save clipboard before pasting: %s", e)
    _copy_text(text)
    # CGEventPost (and pynput's Controller) silently discard events when the
    # app lacks Accessibility permission — fail loudly instead so the caller
    # can tell the user.
    if not _accessibility_trusted():
        raise PermissionError(
            "Accessibility permission missing. Enable SpeakrFlow in "
            "System Settings → Privacy & Security → Accessibility."
        )
    try:
        ours = _change_count()
    except Exception:
        ours = None
    try:
        _paste_with_quartz()
    except Exception:
        _paste_with_pynput()

    if snapshot is None:
        return
    time.sleep(RESTORE_DELAY)
    try:
        # Something else wrote to the clipboard in the meantime (the user
        # copied, or a clipboard tool did): keep theirs.
        if ours is not None and _change_count() != ours:
            logger.info("Clipboard changed during paste; not restoring it")
            return
        _restore_clipboard(snapshot)
    except Exception as e:
        logger.warning("Could not restore clipboard after pasting: %s", e)
