"""PortAudio capture. Reuse one input stream across hotkey presses."""

import array
import math
import sys
from typing import Optional

import pyaudio

import media_duck
from session import RecordingSession

SAMPLE_RATE = 16000  # 16kHz recommended by ElevenLabs
CHUNK_SIZE = 4096  # Audio chunk size (0.25 seconds at 16kHz)
AUDIO_FORMAT = pyaudio.paInt16  # 16-bit PCM
CHANNELS = 1  # Mono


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


class AudioCapture:
    def __init__(self, microphone: str):
        self.microphone = microphone
        self.audio_device_id: Optional[int] = None
        self._session: RecordingSession | None = None
        # Keep PyAudio alive for the app lifetime. The input stream is opened
        # lazily and then start/stop is reused across sessions. Avoid repeated
        # close/open cycles on macOS because PortAudio/CoreAudio can produce
        # callbacks with all-zero buffers after rapid device teardown.
        self.audio_interface = pyaudio.PyAudio()
        self.audio_stream = None

    def start(self, session: RecordingSession):
        try:
            self._ensure_audio_stream()
            self._session = session
            if not self.audio_stream.is_active():
                self.audio_stream.start_stream()
        except Exception:
            self._session = None
            if self.audio_stream is not None:
                try:
                    self.audio_stream.close()
                except Exception as exc:
                    print(f"Error closing audio stream: {exc}")
            self.audio_stream = self.audio_device_id = None
            raise

    def audio_callback(self, in_data, frame_count, time_info, status):
        session = self._session
        if session is not None:
            session.capture(in_data)
        return (in_data, pyaudio.paContinue)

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

    def stop(self):
        """Detach the producer before any slow CoreAudio shutdown calls."""
        self._session = None
        try:
            if self.audio_stream and self.audio_stream.is_active():
                self.audio_stream.stop_stream()
        except Exception as e:
            print(f"⚠️  Error stopping audio stream: {e}")

    def close(self):
        self.stop()
        if self.audio_stream is not None:
            self.audio_stream.close()
            self.audio_stream = None
        self.audio_interface.terminate()
