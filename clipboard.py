"""macOS clipboard paste and restoration. Invoke from a worker thread."""

import time
import unicodedata

PASTE_REPLACEMENT_CHAR = "\ufffd"
PASTE_ZERO_WIDTH_CHARS = frozenset(("\u200b", "\u200c", "\u200d", "\ufeff"))
PASTE_ALLOWED_CONTROL_CHARS = frozenset(("\n", "\t", "\r"))


def sanitize_for_paste(text: str) -> str:
    """Remove damaged Unicode and invisible/control characters before paste."""
    sanitized_chars = []
    replacement_count = 0
    zero_width_count = 0
    control_count = 0

    for char in text:
        if char == PASTE_REPLACEMENT_CHAR:
            replacement_count += 1
            continue
        if char in PASTE_ZERO_WIDTH_CHARS:
            zero_width_count += 1
            continue
        if (
            unicodedata.category(char) == "Cc"
            and char not in PASTE_ALLOWED_CONTROL_CHARS
        ):
            control_count += 1
            continue
        sanitized_chars.append(char)

    total_count = replacement_count + zero_width_count + control_count
    if total_count:
        categories = []
        if replacement_count:
            categories.append(f"u+fffd ×{replacement_count}")
        if zero_width_count:
            categories.append(f"zero-width ×{zero_width_count}")
        if control_count:
            categories.append(f"control ×{control_count}")
        print(
            f"🧹 Sanitized {total_count} chars before paste: " + ", ".join(categories)
        )

    return "".join(sanitized_chars)


def paste_text(text):
    """Paste text using clipboard (much faster than typing)"""
    import pyperclip
    from pynput.keyboard import Controller, Key

    text = sanitize_for_paste(text)

    try:
        # Save current clipboard
        old_clipboard = pyperclip.paste()

        # Copy text to clipboard
        pyperclip.copy(text)

        # Simulate Cmd+V to paste
        keyboard_controller = Controller()
        keyboard_controller.press(Key.cmd)
        keyboard_controller.press("v")
        keyboard_controller.release("v")
        keyboard_controller.release(Key.cmd)

        # Delay before restoring clipboard (gives time for paste and clipboard managers)
        time.sleep(0.6)

        # Restore old clipboard
        pyperclip.copy(old_clipboard)
    except Exception:
        # Fallback to typing if paste fails
        keyboard_controller = Controller()
        keyboard_controller.type(text)
