"""Recording coordinator. All transitions run on the same asyncio event loop."""

import asyncio
import time
from typing import TYPE_CHECKING, Callable

from session import RecordingSession
from settings import MODEL_PROFILES, RecordingSettings
from text_processing import TextProcessor, join_live_segments, log_transcript_stage

if TYPE_CHECKING:
    from audio import AudioCapture
    from transcription import Scribe
    from usage_log import UsageLog


class DictationApp:
    def __init__(self, *, model: str, mode: str, chinese: str, audio: "AudioCapture",
                 scribe: "Scribe", feedback, paste, history: "UsageLog | None" = None,
                 target_app: Callable[[], str | None] | None = None):
        profile = MODEL_PROFILES[model]
        self.profile = profile
        self.history = history
        self.target_app = target_app
        self.mode = mode
        self.audio = audio
        self.scribe = scribe
        self.feedback = feedback
        self.paste = paste
        self.active: RecordingSession | None = None
        self._sequence = 0
        self.tail: asyncio.Task | None = None
        self.settings = RecordingSettings(profile, chinese)
        self.text = TextProcessor(profile["opencc_config"] if chinese == "tw" else "t2s")
        initial = self.settings.snapshot(mode)
        print(f"Model: {profile['label']}, mode: {mode}, keyterms: {len(initial.keyterms)}")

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

        self.feedback.recording(self.audio.audio_device_id)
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
                self.audio.stop()
                self.feedback.abort()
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
        session.stopped_at = time.monotonic()
        self.active = None
        self.feedback.finalizing()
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
        print(f"Processing: {text}")
        try:
            preview = self.text.render(text, session.options.rules)
        except Exception as exc:
            print(f"Preview conversion failed: {exc}")
            preview = text
        self.feedback.partial(preview)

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
                self.feedback.hide()

        if previous and not previous.done():
            await asyncio.wait({previous})
        try:
            if text is None:
                self.feedback.notice("轉錄失敗")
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
        await asyncio.to_thread(self.paste, converted)
        log_transcript_stage(session_id, "paste.output", converted)
        print(f"Pasted: {converted}")
        self._record(session, text, converted)

    def _record(self, session: RecordingSession, raw: str, final: str):
        """One history line per paste; UsageLog swallows its own errors."""
        if self.history is None:
            return
        try:
            target = self.target_app() if self.target_app else None
        except Exception:
            target = None
        session.parts += 1
        stopped = session.stopped_at or time.monotonic()
        self.history.append({
            "platform": "mac",
            "model": self.profile["batch_model_id" if session.batch else "model_id"],
            "mode": session.options.mode,
            "session": session.id,
            "part": session.parts,
            "seconds": round(stopped - session.started_at, 1),
            "raw": raw,
            "final": final,
            "vocab": session.options.vocab,
            "target_app": target,
            "source": "app",
        })
