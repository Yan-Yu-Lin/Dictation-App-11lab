"""Explicit main-thread hotkey registration and right Shift push-to-talk."""

import asyncio
import time

from AppKit import NSEvent, NSEventMaskFlagsChanged, NSEventModifierFlagShift

from settings import load_settings, save_settings


class RightShiftPTTMonitor:
    """Global right-shift push-to-talk monitor."""

    def __init__(self, app, loop, right_shift_key):
        self.app = app
        self.loop = loop
        self.right_shift_key = right_shift_key
        self.monitor_token = None
        self.right_shift_down = False
        self.started_session = False
        self.press_id = 0

    def start(self):
        if self.monitor_token is not None:
            return
        self.monitor_token = NSEvent.addGlobalMonitorForEventsMatchingMask_handler_(
            NSEventMaskFlagsChanged,
            self._handle_flags_changed,
        )
        print("Right Shift push-to-talk enabled (hold to record)")

    def stop(self):
        if self.monitor_token is not None:
            NSEvent.removeMonitor_(self.monitor_token)
        self.monitor_token = None
        self.right_shift_down = False
        self.started_session = False

    async def _stop_when_possible(self, press_id: int):
        """Stop recording after a right-shift release, even if start is still in flight."""
        app = self.app
        for _ in range(25):
            if self.right_shift_down or press_id != self.press_id:
                return
            if app.is_recording:
                await app.stop_recording()
                return
            await asyncio.sleep(0.02)

    def _handle_flags_changed(self, event):
        """Handle global modifier changes and detect right-shift hold/release."""
        app, event_loop = self.app, self.loop

        try:
            if event.keyCode() != self.right_shift_key:
                return

            # NSEvent exposes Shift as a combined modifier flag.
            # keyCode() above scopes this transition specifically to Right Shift.
            is_down = bool(event.modifierFlags() & NSEventModifierFlagShift)
            if is_down == self.right_shift_down:
                return

            self.right_shift_down = is_down

            if is_down:
                self.press_id += 1
                if not app.is_recording:
                    self.started_session = True
                    asyncio.run_coroutine_threadsafe(app.start_recording(), event_loop)
                else:
                    self.started_session = False
            else:
                if self.started_session:
                    press_id = self.press_id
                    self.started_session = False
                    asyncio.run_coroutine_threadsafe(
                        self._stop_when_possible(press_id),
                        event_loop,
                    )
        except Exception as e:
            print(f"⚠️  Right Shift PTT monitor error: {e}")


def install_hotkeys(app, event_loop, overlay, play_toggle, enable_ptt):
    # Importing quickmachotkey itself installs a Carbon event handler.
    from quickmachotkey import mask, quickHotKey
    from quickmachotkey.constants import (
        cmdKey,
        controlKey,
        kVK_ANSI_D,
        kVK_ANSI_M,
        kVK_RightShift,
        optionKey,
        shiftKey,
    )

    press_count = 0

    @quickHotKey(virtualKey=kVK_ANSI_D, modifierMask=mask(cmdKey, controlKey, optionKey))
    def handle_hotkey():
        nonlocal press_count
        press_count += 1
        recording = app.is_recording
        print(f"Hotkey #{press_count} at {time.monotonic():.3f}s (is_recording={recording})")
        action = app.stop_recording if recording else app.start_recording
        asyncio.run_coroutine_threadsafe(action(), event_loop)

    shifted = mask(cmdKey, controlKey, optionKey, shiftKey)

    @quickHotKey(virtualKey=kVK_ANSI_D, modifierMask=shifted)
    def handle_preview_hotkey():
        enabled = not overlay.live_preview_enabled
        overlay.live_preview_enabled = enabled
        save_settings({**load_settings(), "live_preview": enabled})
        play_toggle(enabled)
        overlay.show_notice("即時預覽：開" if enabled else "即時預覽：關")

    @quickHotKey(virtualKey=kVK_ANSI_M, modifierMask=shifted)
    def handle_mode_hotkey():
        batch = app.mode == "live"
        app.mode = "batch" if batch else "live"
        save_settings({**load_settings(), "mode": app.mode})
        print(f"Mode {app.mode} (applies to the next recording)")
        play_toggle(batch)
        overlay.show_notice("模式：錄完再送（batch）" if batch else "模式：即時（live）")

    ptt = RightShiftPTTMonitor(app, event_loop, kVK_RightShift) if enable_ptt else None
    if ptt:
        ptt.start()

    def uninstall():
        if ptt:
            ptt.stop()
        for handler in (handle_hotkey, handle_preview_hotkey, handle_mode_hotkey):
            handler.unregister()

    return uninstall
