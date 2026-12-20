"""Compose the macOS main-thread UI with one background asyncio worker."""

import asyncio
from concurrent.futures import Future
import os
import signal
import subprocess
import threading

from AppKit import NSApplication, NSWorkspace
from dotenv import load_dotenv
from Foundation import NSObject
from PyObjCTools import AppHelper, MachSignals

from app import DictationApp
from audio import AudioCapture
from clipboard import paste_text
from hotkeys import install_hotkeys
from media_duck import MediaDucker
from overlay import StatusOverlay
from settings import MODES, MODEL_PROFILES, load_settings
import text_processing
from transcription import Scribe
import usage_log

# Sound effects (macOS system sounds)
SOUND_START = "/System/Library/Sounds/Pop.aiff"  # Sound when recording starts
SOUND_STOP = "/System/Library/Sounds/Tink.aiff"  # Sound when recording stops
SOUND_START_VOLUME = 0.25
SOUND_STOP_VOLUME = 0.25


def play_sound(sound_path, volume=0.25):
    """Play a system sound asynchronously (non-blocking)"""
    try:
        safe_volume = max(0.0, min(1.0, float(volume)))
        subprocess.Popen(
            ["afplay", "-v", str(safe_volume), sound_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass  # Silently fail if sound can't be played


class DesktopFeedback:
    """Keep all panel operations on the Cocoa thread."""

    def __init__(self, duck_media):
        self.ducker = MediaDucker() if duck_media else None
        self.overlay = None

    def recording(self, device_id):
        play_sound(SOUND_START, SOUND_START_VOLUME)
        if self.ducker:
            self.ducker.set_recording(True, device_id)
        if self.overlay:
            AppHelper.callAfter(self.overlay.show_recording)

    def finalizing(self):
        if self.ducker:
            self.ducker.set_recording(False, None)
        play_sound(SOUND_STOP, SOUND_STOP_VOLUME)
        if self.overlay:
            AppHelper.callAfter(self.overlay.show_finalizing)

    def abort(self):
        if self.ducker:
            self.ducker.set_recording(False, None)
        self.hide()

    def partial(self, text):
        if self.overlay:
            AppHelper.callAfter(self.overlay.show_partial, text)

    def notice(self, text):
        if self.overlay:
            AppHelper.callAfter(self.overlay.show_notice, text)

    def hide(self):
        if self.overlay:
            AppHelper.callAfter(self.overlay.hide)


class AppDelegate(NSObject):
    def applicationDidFinishLaunching_(self, notification):
        overlay = StatusOverlay.alloc().init()
        self.feedback.overlay = overlay
        self.uninstall = install_hotkeys(
            self.app, self.loop, overlay,
            lambda enabled: play_sound(SOUND_START if enabled else SOUND_STOP, 0.15),
            self.enable_ptt,
        )
        print("Hotkey monitor started. Press Cmd+Option+Control+D to toggle recording.")
        print("Add Shift+D for preview, Shift+M for live/batch. Press Ctrl+C to exit.")


def frontmost_bundle_id():
    """Bundle id of the app receiving the paste, for history only."""
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    return str(app.bundleIdentifier()) if app and app.bundleIdentifier() else None


def _worker(ready, feedback, chinese, model, mode, microphone, history):
    async def run():
        scribe = Scribe(MODEL_PROFILES[model])
        audio = AudioCapture(microphone)
        try:
            app = DictationApp(
                model=model, mode=mode, chinese=chinese, audio=audio,
                scribe=scribe, feedback=feedback, paste=paste_text,
                history=history, target_app=frontmost_bundle_id,
            )
            quit_requested = asyncio.Event()
            ready.set_result((app, asyncio.get_running_loop(), quit_requested))
            await quit_requested.wait()
            await app.stop_recording()
            if app.tail:
                await app.tail
        finally:
            audio.close()

    try:
        asyncio.run(run())
    except Exception as exc:
        if ready.done():
            raise
        ready.set_exception(exc)  # don't hang the main thread on startup failure


def start_app(chinese="tw", enable_right_shift_ptt=True, model="v3", mode=None,
              duck_media=True, microphone="builtin"):
    load_dotenv()
    text_processing.TRANSCRIPT_DEBUG_LOG = os.getenv("DICTATION_TRANSCRIPT_DEBUG", "1") != "0"
    stored = load_settings()
    if mode is None:
        mode = stored.get("mode")
    history = None
    if usage_log.enabled(stored):
        history = usage_log.UsageLog()
        history.prune()
        print(f"🗂️  Dictation history: {history.directory}")
    if mode not in MODES:
        mode = "live"
    feedback = DesktopFeedback(duck_media)
    if feedback.ducker:
        # Raycast sends SIGTERM even during recording. Restore playback immediately.
        def restore_and_quit(signum):
            feedback.ducker.emergency_restore()
            os._exit(0)

        MachSignals.signal(signal.SIGTERM, restore_and_quit)

    ready = Future()
    worker = threading.Thread(
        target=_worker, args=(ready, feedback, chinese, model, mode, microphone, history), daemon=True
    )
    worker.start()
    app, loop, quit_requested = ready.result()
    ns_app = NSApplication.sharedApplication()
    delegate = AppDelegate.alloc().init()
    delegate.app = app
    delegate.loop = loop
    delegate.feedback = feedback
    delegate.enable_ptt = enable_right_shift_ptt
    delegate.uninstall = None
    ns_app.setDelegate_(delegate)
    try:
        AppHelper.runEventLoop()
    except KeyboardInterrupt:
        print("Shutting down...")
    finally:
        if delegate.uninstall:
            delegate.uninstall()
        loop.call_soon_threadsafe(quit_requested.set)
        worker.join(timeout=1)
        if feedback.overlay:
            feedback.overlay.hide()
        if feedback.ducker:
            feedback.ducker.emergency_restore()
