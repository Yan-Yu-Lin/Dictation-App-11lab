"""Scribe Live transport and batch upload. No UI, microphone or paste ownership."""

import asyncio
import base64
import copy
import json
import os
from queue import Empty
from typing import Optional
import urllib.parse
import time

from elevenlabs import (
    AudioFormat,
    CommitStrategy,
    ElevenLabs,
    RealtimeAudioOptions,
    RealtimeEvents,
)

from audio import SAMPLE_RATE, pcm16_level
from session import RecordingSession

CONNECT_TIMEOUT_SECONDS = 8.0
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 2.5
# Batch mode: one HTTP request per recording, sent after you stop.
BATCH_MIN_TIMEOUT_SECONDS = 20  # longer recordings get 10 s + half their length
BATCH_ATTEMPTS = 2  # the audio is still in memory, so a failed request is retried once


class Scribe:
    def __init__(self, profile: dict):
        self.profile = profile
        api_key = os.getenv("ELEVENLABS_API_KEY")
        if not api_key:
            raise RuntimeError("ELEVENLABS_API_KEY not found in .env file")
        self.client = ElevenLabs(api_key=api_key)

    async def connect(self, session: RecordingSession, on_partial, on_close):
        realtime_client = getattr(self.client.speech_to_text, "realtime", None)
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
                      lambda data: on_partial(data, session))
        connection.on(RealtimeEvents.COMMITTED_TRANSCRIPT, session.accept_commit)
        connection.on(RealtimeEvents.ERROR,
                      lambda error: print(f"Scribe error (session {session.id}): {error}"))
        connection.on(RealtimeEvents.CLOSE, lambda *_: on_close(session))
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

    async def send_audio_chunks(self, connection, session: RecordingSession, on_close):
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
            on_close(session)
        finally:
            avg = session.rms_sum / max(session.sent, 1)
            print(f"Session {session.id} sender stopped: peak={session.peak}, avg_rms={avg:.1f}")

    async def finish_live(self, session: RecordingSession):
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
        response = self.client.speech_to_text.convert(
            model_id=self.profile["batch_model_id"],
            file=("dictation.pcm", pcm, "application/octet-stream"),
            file_format="pcm_s16le_16",  # raw 16 kHz mono PCM, same as the mic stream
            tag_audio_events=False,
            no_verbatim=True,
            request_options={"timeout_in_seconds": timeout_seconds},
            **extra,
        )
        return (getattr(response, "text", "") or "").strip()

    async def transcribe_batch(self, session: RecordingSession) -> Optional[str]:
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

