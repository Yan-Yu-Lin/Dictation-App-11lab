#!/usr/bin/env python3
"""
Dictation app using ElevenLabs Scribe.
Press hotkey to start/stop recording, text is pasted when you finish speaking.

Two ways to transcribe, picked with --mode or Hyper+Shift+M:
  live  : audio is streamed over a WebSocket while you speak (Scribe Live).
  batch : audio is kept in memory and sent in one request when you stop.
"""

import argparse
import asyncio
import os
import signal
import subprocess
import threading
import time
from typing import Optional

from AppKit import NSApplication
from dotenv import load_dotenv
from Foundation import NSObject
from PyObjCTools import AppHelper, MachSignals

import media_duck
import text_processing
from audio import AudioCapture
from clipboard import paste_text
from hotkeys import install_hotkeys
from overlay import StatusOverlay
from session import RecordingSession
from settings import MODES, MODEL_PROFILES, RecordingSettings, load_settings
from text_processing import TextProcessor, join_live_segments, log_transcript_stage
from transcription import Scribe

TRIGGER_KEY = "d"  # The key to press with hyper key

# Sound effects (macOS system sounds)
SOUND_START = "/System/Library/Sounds/Pop.aiff"  # Sound when recording starts
SOUND_STOP = "/System/Library/Sounds/Tink.aiff"  # Sound when recording stops
SOUND_START_VOLUME = 0.25
SOUND_STOP_VOLUME = 0.25


# Global state
event_loop = None  # Store reference to the event loop
async_loop_ready = threading.Event()  # Signals when async loop is initialized
status_overlay = None
# Quiets music/videos while recording (see media_duck.py). Created in start_app, so
# code that only imports this module (eval scripts) never touches the system volume.
media_ducker = None


def set_media_ducking(recording: bool, microphone: Optional[int] = None):
    if media_ducker:
        media_ducker.set_recording(recording, microphone)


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


def set_overlay_recording():
    global status_overlay
    if status_overlay:
        AppHelper.callAfter(status_overlay.show_recording)


def set_overlay_finalizing():
    global status_overlay
    if status_overlay:
        AppHelper.callAfter(status_overlay.show_finalizing)


def set_overlay_partial(text: str):
    global status_overlay
    if status_overlay:
        AppHelper.callAfter(status_overlay.show_partial, text)


def hide_overlay():
    global status_overlay
    if status_overlay:
        AppHelper.callAfter(status_overlay.hide)


def show_overlay_notice(text: str):
    global status_overlay
    if status_overlay:
        AppHelper.callAfter(status_overlay.show_notice, text)


class DictationApp:
    def __init__(self, chinese="tw", model="v3", mode="live", microphone="builtin"):
        self.profile = MODEL_PROFILES[model]
        self.mode = mode
        self.active: RecordingSession | None = None
        self._sequence = 0
        self.tail: asyncio.Task | None = None
        self.settings = RecordingSettings(self.profile, chinese)
        self.text = TextProcessor(self.profile["opencc_config"] if chinese == "tw" else "t2s")
        initial = self.settings.snapshot(mode)

        self.scribe = Scribe(self.profile)
        self.audio = AudioCapture(microphone)

        print("Dictation App Ready!")
        print(
            f"Model: {self.profile['label']} ({self.profile['model_id']}), "
            f"OpenCC: {self.profile['opencc_config']}, keyterms: {len(initial.keyterms)}"
        )
        print(
            f"Mode: {self.mode} "
            f"(live = {self.profile['model_id']}, batch = {self.profile['batch_model_id']})"
        )
        print(
            f"Chinese output: {'Traditional (TW)' if chinese == 'tw' else 'Simplified (CN)'}"
        )
        print(f"Press Cmd+Option+Control+{TRIGGER_KEY.upper()} to start/stop recording")
        print("(Or press your Hyper Key + D if you have it configured)\n")

    @property
    def is_recording(self):
        return self.active is not None

    async def start_recording(self):
        if self.active is not None:
            return
        # Only the event loop changes active. Publish a complete session before
        # starting PortAudio and before yielding to hotkeys or socket callbacks.
        self._sequence += 1
        session = RecordingSession(self._sequence, self.settings.snapshot(self.mode))
        self.active = session
        try:
            self.audio.start(session)
        except Exception as exc:
            self.active = None
            print(f"Error starting audio stream: {exc}")
            return

        play_sound(SOUND_START, SOUND_START_VOLUME)
        set_media_ducking(True, self.audio.audio_device_id)
        set_overlay_recording()
        print(f"Recording started (session {session.id}, {session.options.mode})")
        if session.batch:
            return

        session.connecting = asyncio.create_task(
            self.scribe.connect(session, self.on_partial_transcript, self._on_close)
        )
        try:
            connection = await asyncio.shield(session.connecting)
        except Exception as exc:
            if self.active is session:
                self.active = None
                set_media_ducking(False)
                self.audio.stop()
                hide_overlay()
                print(f"Connection failed (session {session.id}): {exc}")
            return
        # Stop may have detached this session during the handshake. Only its
        # finalizer should send the buffered audio in that case.
        if self.active is session:
            session.sender = asyncio.create_task(
                self.scribe.send_audio_chunks(connection, session, self._on_close)
            )

    async def stop_recording(self, expected: RecordingSession | None = None):
        session = self.active
        if session is None or (expected is not None and session is not expected):
            return
        session.stopping = True
        self.active = None
        set_media_ducking(False)
        play_sound(SOUND_STOP, SOUND_STOP_VOLUME)
        set_overlay_finalizing()
        self.audio.stop()
        print(
            f"Session {session.id} stopped: callbacks={session.callbacks}, "
            f"sent={session.sent}, queued={session.queue.qsize()}, drops={session.drops}"
        )
        # Detach immediately. Requests may overlap; pastes may not overtake.
        self.tail = asyncio.create_task(self._finish(session, self.tail))

    def _on_close(self, session):
        if self.active is session:
            print("Connection lost while recording; stopping session")
            asyncio.create_task(self.stop_recording(expected=session))

    def on_partial_transcript(self, data, session):
        if session is not self.active:
            return
        text = data.get("text", "").strip()
        if not text:
            return
        if session.segments:
            text = join_live_segments([*session.segments, text])
        try:
            preview = self.text.render(text, session.options.rules)
        except Exception as exc:
            print(f"Preview conversion failed: {exc}")
            preview = text
        set_overlay_partial(preview)

    async def _finish(self, session: RecordingSession, previous: asyncio.Task | None):
        closing = None
        text = None
        try:
            if session.batch:
                text = await self.scribe.transcribe_batch(session)
            else:
                connection = await self.scribe.finish_live(session)
                text = session.take_text()
                # Closing a socket must not delay posting the result.
                closing = asyncio.create_task(connection.close())
        except Exception as exc:
            print(f"Session {session.id} failed: {exc!r}")
        finally:
            if not self.active and self.tail is asyncio.current_task():
                hide_overlay()

        if previous and not previous.done():
            await asyncio.wait({previous})
        try:
            if text is None:
                show_overlay_notice("轉錄失敗")
            elif text:
                if session.batch:
                    log_transcript_stage(session.id, "event.batch", text)
                await self._process_final_transcript(text, session)
        finally:
            if closing:
                try:
                    await closing
                except Exception as exc:
                    print(f"Error closing connection: {exc}")
                # A final response may have arrived between timeout and close.
                if session.segments:
                    await self._process_final_transcript(session.take_text(), session)

    async def _process_final_transcript(self, text: str, session: RecordingSession):
        session_id = session.id
        log_transcript_stage(session_id, "input.committed", text)
        converted = self.text.render(text, session.options.rules, session_id)
        if not converted.strip():
            log_transcript_stage(session_id, "paste.skip_empty", converted)
            return
        await asyncio.to_thread(paste_text, converted)
        log_transcript_stage(session_id, "paste.output", converted)
        print(f"Pasted: {converted}")

    def cleanup(self):
        self.audio.close()


# Global app instance
app = None
uninstall_hotkeys = None
right_shift_ptt_enabled = True


class AppDelegate(NSObject):
    """Simple app delegate for NSApplication."""

    def applicationDidFinishLaunching_(self, notification):
        """Set up when app finishes launching."""
        global uninstall_hotkeys, status_overlay
        status_overlay = StatusOverlay.alloc().init()
        uninstall_hotkeys = install_hotkeys(
            app, event_loop, status_overlay,
            lambda enabled: play_sound(SOUND_START if enabled else SOUND_STOP, 0.15),
            right_shift_ptt_enabled,
        )

        print("Hotkey monitor started. Press Cmd+Option+Control+D to toggle recording.")
        print(
            "Press Cmd+Option+Control+Shift+D to toggle live preview "
            f"(now {'on' if status_overlay.live_preview_enabled else 'off'})."
        )
        print(
            "Press Cmd+Option+Control+Shift+M to switch live/batch mode "
            f"(now {app.mode if app else '?'})."
        )
        if right_shift_ptt_enabled:
            print("Hold Right Shift for push-to-talk.")
        print("(QuickMacHotKey will intercept the keypress - terminal won't see it)")
        print("Press Ctrl+C to exit.\n")


def setup_async_loop(chinese, model, mode, microphone):
    """Set up the async event loop in a separate thread."""
    global app, event_loop

    # Create new event loop for this thread
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    event_loop = loop

    # Create app instance
    app = DictationApp(chinese=chinese, model=model, mode=mode, microphone=microphone)

    # Signal that initialization is complete
    async_loop_ready.set()

    # Run the event loop forever
    loop.run_forever()


def start_app(
    chinese="tw",
    enable_right_shift_ptt=True,
    model="v3",
    mode=None,
    duck_media=True,
    microphone="builtin",
):
    """Start the application with NSApplication event loop."""
    global right_shift_ptt_enabled, media_ducker

    load_dotenv()
    text_processing.TRANSCRIPT_DEBUG_LOG = os.getenv("DICTATION_TRANSCRIPT_DEBUG", "1") != "0"
    if duck_media:
        media_ducker = media_duck.MediaDucker()
        print(
            "Media ducking on: playback is quieted while recording "
            f"(pause/resume {'available' if media_duck._media_control_path() else 'unavailable: brew install media-control'})"
        )

        # The Raycast toggle stops the app with SIGTERM. Put the volume back first,
        # otherwise quitting mid-recording would leave the Mac silent.
        def restore_and_quit(signum):
            media_ducker.emergency_restore()
            os._exit(0)

        MachSignals.signal(signal.SIGTERM, restore_and_quit)

    right_shift_ptt_enabled = enable_right_shift_ptt

    # No --mode: use the one last picked with Hyper+Shift+M (live the first time).
    if mode is None:
        mode = load_settings().get("mode")
    if mode not in MODES:
        mode = "live"

    # Start asyncio event loop in a separate thread
    async_thread = threading.Thread(
        target=setup_async_loop, args=(chinese, model, mode, microphone), daemon=True
    )
    async_thread.start()

    # Wait for the async thread to initialize
    async_loop_ready.wait()

    # Create the NSApplication
    ns_app = NSApplication.sharedApplication()

    # Create and set the delegate
    delegate = AppDelegate.alloc().init()
    ns_app.setDelegate_(delegate)

    # Run the NSApplication event loop (blocks until app quits)
    try:
        AppHelper.runEventLoop()
    except KeyboardInterrupt:
        print("\n\nShutting down...")
        if app and app.is_recording:
            # Schedule cleanup on the async loop
            if event_loop:
                asyncio.run_coroutine_threadsafe(app.stop_recording(), event_loop)
                time.sleep(1)  # Give time for cleanup
    finally:
        global status_overlay
        if uninstall_hotkeys:
            uninstall_hotkeys()
        hide_overlay()
        status_overlay = None
        if media_ducker:
            media_ducker.emergency_restore()
        if app:
            app.cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Dictation app using ElevenLabs Scribe (live or batch)"
    )
    parser.add_argument(
        "--chinese",
        choices=["tw", "cn"],
        default="tw",
        help="Chinese character variant: tw (Traditional, default) or cn (Simplified)",
    )
    parser.add_argument(
        "--disable-right-shift-ptt",
        action="store_true",
        help="Disable hold-to-talk on Right Shift (Cmd+Option+Control+D toggle stays enabled)",
    )
    parser.add_argument(
        "--model",
        choices=sorted(MODEL_PROFILES),
        default="v3",
        help="v3 (default) = Scribe v3 Live + keyterms.json + OpenCC s2tw; v2 = Scribe v2 Realtime (old setup)",
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=None,
        help="live = stream while you speak; batch = send the whole recording when you stop. "
        "Default: whatever was last picked with Hyper+Shift+M (live the first time)",
    )
    parser.add_argument(
        "--no-duck",
        action="store_true",
        help="Do not quiet music/videos while recording",
    )
    parser.add_argument(
        "--mic",
        choices=["builtin", "system"],
        default="builtin",
        help="builtin (default) = always record with the MacBook's own microphone, so "
        "Bluetooth headphones keep music quality (system default input when the lid is "
        "closed); system = follow the system's default input",
    )
    args = parser.parse_args()
    start_app(
        chinese=args.chinese,
        enable_right_shift_ptt=not args.disable_right_shift_ptt,
        model=args.model,
        mode=args.mode,
        duck_media=not args.no_duck,
        microphone=args.mic,
    )
