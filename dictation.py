#!/usr/bin/env python3
"""
Dictation app using ElevenLabs Scribe.
Press hotkey to start/stop recording, text is pasted when you finish speaking.

Two ways to transcribe, picked with --mode or Hyper+Shift+M:
  live  : audio is streamed over a WebSocket while you speak (Scribe Live).
  batch : audio is kept in memory and sent in one request when you stop.
"""

import argparse
import array
import signal
import asyncio
import base64
import copy
import json
import math
import os
import subprocess
import sys
import threading
import time
import urllib.parse
from typing import Optional

import pyaudio

from AppKit import NSApplication
from dotenv import load_dotenv
from elevenlabs import (
    AudioFormat,
    CommitStrategy,
    ElevenLabs,
    RealtimeAudioOptions,
    RealtimeEvents,
)
from elevenlabs.realtime.connection import RealtimeConnection
from Foundation import NSObject
from PyObjCTools import AppHelper, MachSignals

import media_duck
import text_processing
from clipboard import paste_text
from settings import MODES, MODEL_PROFILES, RecordingSettings, load_settings
from session import RecordingSession
from text_processing import TextProcessor, join_live_segments, log_transcript_stage

from hotkeys import install_hotkeys
from overlay import StatusOverlay

# Configuration
# Using Cmd+Option+Control+D (hyper key + D)
TRIGGER_KEY = "d"  # The key to press with hyper key
SAMPLE_RATE = 16000  # 16kHz recommended by ElevenLabs
CHUNK_SIZE = 4096  # Audio chunk size (0.25 seconds at 16kHz)
AUDIO_FORMAT = pyaudio.paInt16  # 16-bit PCM
CHANNELS = 1  # Mono
CONNECT_TIMEOUT_SECONDS = 8.0
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 2.5
# Batch mode: one HTTP request per recording, sent after you stop.
BATCH_MIN_TIMEOUT_SECONDS = 20  # longer recordings get 10 s + half their length
BATCH_ATTEMPTS = 2  # the audio is still in memory, so a failed request is retried once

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


def pcm16_level(audio_data: bytes) -> tuple[int, float]:
    """Return peak and RMS amplitude for little-endian signed 16-bit PCM."""
    if not audio_data:
        return 0, 0.0

    samples = array.array("h")
    samples.frombytes(audio_data[: len(audio_data) - (len(audio_data) % 2)])
    if sys.byteorder != "little":
        samples.byteswap()

    if not samples:
        return 0, 0.0

    peak = max(abs(sample) for sample in samples)
    rms = math.sqrt(sum(sample * sample for sample in samples) / len(samples))
    return peak, rms


class DictationApp:
    def __init__(self, chinese="tw", model="v3", mode="live", microphone="builtin"):
        self.profile = MODEL_PROFILES[model]
        self.mode = mode
        self.microphone = microphone
        self.audio_device_id = None
        self.audio_stream = None
        self.active: RecordingSession | None = None
        self._sequence = 0
        self.tail: asyncio.Task | None = None
        self.settings = RecordingSettings(self.profile, chinese)
        self.text = TextProcessor(self.profile["opencc_config"] if chinese == "tw" else "t2s")
        initial = self.settings.snapshot(mode)

        # Initialize ElevenLabs client
        elevenlabs_key = os.getenv("ELEVENLABS_API_KEY")
        if not elevenlabs_key:
            print("ERROR: ELEVENLABS_API_KEY not found in .env file")
            sys.exit(1)

        self.elevenlabs = ElevenLabs(api_key=elevenlabs_key)

        print(f"ElevenLabs API Key: ...{elevenlabs_key[-4:]}")

        # Keep PyAudio alive for the app lifetime. The input stream is opened
        # lazily and then start/stop is reused across sessions. Avoid repeated
        # close/open cycles on macOS because PortAudio/CoreAudio can produce
        # callbacks with all-zero buffers after rapid device teardown.
        self.audio_interface = pyaudio.PyAudio()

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

    def _wanted_microphone(self) -> Optional[int]:
        return media_duck.pick_microphone(prefer_builtin=self.microphone == "builtin")

    def _input_device_index(self, name: str) -> Optional[int]:
        """PortAudio index of the input device with this name, or None."""
        if not name:
            return None
        for index in range(self.audio_interface.get_device_count()):
            info = self.audio_interface.get_device_info_by_index(index)
            if info.get("maxInputChannels", 0) > 0 and info.get("name") == name:
                return index
        return None

    def _refresh_audio_devices(self):
        """PortAudio lists devices once; start it again to see the current ones."""
        self.audio_interface.terminate()
        self.audio_interface = pyaudio.PyAudio()

    def _ensure_audio_stream(self):
        """Open the microphone stream once; restart this stream between sessions.

        The stream is reopened only when the microphone to use has changed (the lid
        was closed or opened, or the system default input changed).
        """
        if self.audio_stream is not None:
            if self.audio_device_id is None:
                return  # not opened by this method
            wanted = self._wanted_microphone()
            if wanted is None or wanted == self.audio_device_id:
                return
            print(
                f"🎤 Microphone changed to {media_duck.device_name(wanted)!r}; "
                "reopening the audio stream"
            )
            try:
                self.audio_stream.close()
            except Exception as e:
                print(f"⚠️  Error closing audio stream: {e}")
            self.audio_stream = None
            self._refresh_audio_devices()

        wanted = self._wanted_microphone()
        name = media_duck.device_name(wanted)
        index = self._input_device_index(name)
        if name and index is None:
            self._refresh_audio_devices()
            index = self._input_device_index(name)
        self.audio_stream = self.audio_interface.open(
            format=AUDIO_FORMAT,
            channels=CHANNELS,
            rate=SAMPLE_RATE,
            input=True,
            input_device_index=index,
            frames_per_buffer=CHUNK_SIZE,
            stream_callback=self.audio_callback,
        )
        self.audio_device_id = (
            wanted if index is not None else media_duck.default_input_device()
        )
        print(
            f"🎤 Microphone: {media_duck.device_name(self.audio_device_id) or 'system default'}"
            f"{' (Bluetooth: playback is paused while recording)' if media_duck.is_bluetooth(self.audio_device_id) else ''}"
        )

    def _stop_audio_stream(self):
        """Stop capture without closing the PortAudio stream object."""
        try:
            if self.audio_stream and self.audio_stream.is_active():
                self.audio_stream.stop_stream()
        except Exception as e:
            print(f"⚠️  Error stopping audio stream: {e}")

    async def start_recording(self):
        if self.active is not None:
            return
        # Only the event loop changes active. Publish a complete session before
        # starting PortAudio and before yielding to hotkeys or socket callbacks.
        self._sequence += 1
        session = RecordingSession(self._sequence, self.settings.snapshot(self.mode))
        self.active = session
        try:
            self._ensure_audio_stream()
            if not self.audio_stream.is_active():
                self.audio_stream.start_stream()
        except Exception as exc:
            self.active = None
            print(f"Error starting audio stream: {exc}")
            if self.audio_stream is not None:
                try:
                    self.audio_stream.close()
                except Exception as close_error:
                    print(f"Error closing audio stream: {close_error}")
            self.audio_stream = self.audio_device_id = None
            return

        play_sound(SOUND_START, SOUND_START_VOLUME)
        set_media_ducking(True, self.audio_device_id)
        set_overlay_recording()
        print(f"Recording started (session {session.id}, {session.options.mode})")
        if session.batch:
            return

        session.connecting = asyncio.create_task(self._connect(session))
        try:
            connection = await asyncio.shield(session.connecting)
        except Exception as exc:
            if self.active is session:
                self.active = None
                set_media_ducking(False)
                self._stop_audio_stream()
                hide_overlay()
                print(f"Connection failed (session {session.id}): {exc}")
            return
        # Stop may have detached this session during the handshake. Only its
        # finalizer should send the buffered audio in that case.
        if self.active is session:
            session.sender = asyncio.create_task(self.send_audio_chunks(connection, session))

    async def stop_recording(self, expected: RecordingSession | None = None):
        session = self.active
        if session is None or (expected is not None and session is not expected):
            return
        session.stopping = True
        self.active = None
        set_media_ducking(False)
        play_sound(SOUND_STOP, SOUND_STOP_VOLUME)
        set_overlay_finalizing()
        self._stop_audio_stream()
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

    async def _connect(self, session: RecordingSession):
        realtime_client = getattr(self.elevenlabs.speech_to_text, "realtime", None)
        if realtime_client is None:
            raise RuntimeError(
                "Realtime client unavailable in current ElevenLabs SDK"
            )

        # SDK 2.45 has no options for these. Patch only this connection's
        # helper so overlapping starts cannot reuse another session's terms.
        original_build_websocket_url = realtime_client._build_websocket_url
        extra_query = urllib.parse.urlencode(
            {"no_verbatim": "true", "keyterms": session.options.keyterms}, doseq=True
        )

        def build_websocket_url_with_extras(*args, **kwargs):
            url = original_build_websocket_url(*args, **kwargs)
            separator = "&" if "?" in url else "?"
            return f"{url}{separator}{extra_query}"

        realtime_client = copy.copy(realtime_client)
        realtime_client._build_websocket_url = build_websocket_url_with_extras

        # The SDK schedules its reader before returning. Register on this same
        # task, without yielding again, so even session_started cannot race us.
        async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
            connection = await realtime_client.connect(RealtimeAudioOptions(
                model_id=self.profile["model_id"],
                audio_format=AudioFormat.PCM_16000,
                sample_rate=SAMPLE_RATE,
                commit_strategy=CommitStrategy.MANUAL,
                include_timestamps=False,
            ))
        connection.on(RealtimeEvents.SESSION_STARTED,
                      lambda _: print(f"Connected to ElevenLabs {self.profile['label']}"))
        connection.on(RealtimeEvents.PARTIAL_TRANSCRIPT,
                      lambda data: self.on_partial_transcript(data, session))
        connection.on(RealtimeEvents.COMMITTED_TRANSCRIPT, session.accept_commit)
        connection.on(RealtimeEvents.ERROR,
                      lambda error: print(f"Scribe error (session {session.id}): {error}"))
        connection.on(RealtimeEvents.CLOSE, lambda *_: self._on_close(session))
        return connection

    async def _send_audio(self, connection, session: RecordingSession, pcm: bytes):
        """The first chunk can come from normal capture or the stop-time flush."""
        audio = base64.b64encode(pcm).decode("ascii")
        library = session.options.library if session.first_chunk else None
        session.first_chunk = False
        if not library:
            await connection.send({"audio_base_64": audio, "sample_rate": SAMPLE_RATE})
            return
        # SDK 2.45 drops unknown fields. Send this frame directly; repeating
        # keyterm_library on a subsequent frame would close the connection.
        frame = {
            "message_type": "input_audio_chunk",
            "audio_base_64": audio,
            "sample_rate": SAMPLE_RATE,
            "commit": False,
            "keyterm_library": library,
        }
        await connection.websocket.send(
            json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        )

    async def send_audio_chunks(self, connection, session: RecordingSession):
        try:
            while not session.stopping:
                try:
                    pcm = session.queue.get_nowait()
                except Empty:
                    await asyncio.sleep(0.01)
                    continue
                await self._send_audio(connection, session, pcm)
                session.sent += 1
                peak, rms = pcm16_level(pcm)
                session.peak = max(session.peak, peak)
                session.rms_sum += rms
                if session.sent == 1 or session.sent % 20 == 0:
                    print(f"Session {session.id}: sent={session.sent}, peak={peak}, rms={rms:.1f}")
        except Exception as exc:
            print(f"Error sending audio (session {session.id}): {exc}")
            self._on_close(session)
        finally:
            avg = session.rms_sum / max(session.sent, 1)
            print(f"Session {session.id} sender stopped: peak={session.peak}, avg_rms={avg:.1f}")

    async def _finish_live(self, session: RecordingSession):
        # Wait for any in-flight frame instead of cancelling a send halfway.
        assert session.connecting is not None
        connection = await session.connecting
        session.connecting = None
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
                if session.sender:
                    await session.sender
                for pcm in session.drain():
                    await self._send_audio(connection, session, pcm)
                    session.sent += 1
                session.committed.clear()
                await connection.commit()
            await asyncio.wait_for(session.committed.wait(), FINAL_TRANSCRIPT_TIMEOUT_SECONDS)
        except Exception as exc:
            print(f"Error finalizing session {session.id}: {exc!r}")
        return connection

    def _batch_request(self, pcm: bytes, timeout_seconds: int, keyterms: list[str]) -> str:
        """One blocking batch request (runs in a worker thread)."""
        extra = {"keyterms": keyterms} if keyterms else {}
        response = self.elevenlabs.speech_to_text.convert(
            model_id=self.profile["batch_model_id"],
            file=("dictation.pcm", pcm, "application/octet-stream"),
            file_format="pcm_s16le_16",  # raw 16 kHz mono PCM, same as the mic stream
            tag_audio_events=False,
            no_verbatim=True,
            request_options={"timeout_in_seconds": timeout_seconds},
            **extra,
        )
        return (getattr(response, "text", "") or "").strip()

    async def _transcribe_batch(self, session: RecordingSession) -> Optional[str]:
        """Send one recording to the batch API. Returns None when it failed."""
        session_id = session.id
        pcm = b"".join(session.drain())
        if not pcm:
            return ""
        duration = len(pcm) / (SAMPLE_RATE * 2)
        timeout_seconds = int(max(BATCH_MIN_TIMEOUT_SECONDS, 10 + duration / 2))
        loop = asyncio.get_running_loop()
        keyterms = session.options.keyterms
        for attempt in range(1, BATCH_ATTEMPTS + 1):
            started = time.monotonic()
            try:
                text = await loop.run_in_executor(
                    None, self._batch_request, pcm, timeout_seconds, keyterms
                )
            except Exception as e:
                status = getattr(e, "status_code", None)
                detail = (
                    f"HTTP {status}: {getattr(e, 'body', '')}"
                    if status is not None
                    else f"{type(e).__name__}: {e}"
                )
                print(
                    f"❌ Batch transcription failed (session {session_id}, "
                    f"attempt {attempt}/{BATCH_ATTEMPTS}, "
                    f"{time.monotonic() - started:.2f}s): {detail[:300]}"
                )
                # A 4xx (bad key, bad request) will not get better on a second try.
                retryable = status is None or status >= 500 or status in (408, 429)
                if not retryable or attempt == BATCH_ATTEMPTS:
                    return None
                await asyncio.sleep(0.5)
            else:
                print(
                    f"📨 Batch transcript received (session {session_id}, "
                    f"audio={duration:.1f}s, took {time.monotonic() - started:.2f}s)"
                )
                return text
        return None

    async def _finish(self, session: RecordingSession, previous: asyncio.Task | None):
        closing = None
        text = None
        try:
            if session.batch:
                text = await self._transcribe_batch(session)
            else:
                connection = await self._finish_live(session)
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

    def audio_callback(self, in_data, frame_count, time_info, status):
        session = self.active
        if session is not None:
            session.capture(in_data)
        return (in_data, pyaudio.paContinue)

    def cleanup(self):
        """Clean up resources"""
        if self.audio_stream:
            self.audio_stream.stop_stream()
            self.audio_stream.close()
        if self.audio_interface:
            self.audio_interface.terminate()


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
