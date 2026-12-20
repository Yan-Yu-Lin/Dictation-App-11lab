"""One recording owns its buffers and callbacks through the last paste."""

import asyncio
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
import time

from settings import RecordingOptions
from text_processing import join_live_segments, log_transcript_stage

MAX_AUDIO_QUEUE_CHUNKS = 120  # ~30s of buffered audio at CHUNK_SIZE=4096


@dataclass(eq=False, slots=True)
class RecordingSession:
    id: int
    options: RecordingOptions
    queue: Queue[bytes] = field(init=False)
    connecting: asyncio.Task | None = None
    sender: asyncio.Task | None = None
    stopping: bool = False
    first_chunk: bool = True
    committed: asyncio.Event = field(default_factory=asyncio.Event)
    segments: list[str] = field(default_factory=list)
    last_commit: tuple[str, float] | None = None
    callbacks: int = 0
    drops: int = 0
    sent: int = 0
    peak: int = 0
    rms_sum: float = 0.0
    started_at: float = field(default_factory=time.monotonic)
    stopped_at: float | None = None
    parts: int = 0

    def __post_init__(self):
        self.queue = Queue(maxsize=0 if self.batch else MAX_AUDIO_QUEUE_CHUNKS)

    @property
    def batch(self) -> bool:
        return self.options.mode == "batch"

    def capture(self, pcm: bytes) -> None:
        """PortAudio thread: never block; retain the newest live audio."""
        if self.stopping:
            return
        self.callbacks += 1
        if self.callbacks == 1 or self.callbacks % 20 == 0:
            print(f"Audio callback active (session {self.id}, callbacks={self.callbacks})")
        try:
            self.queue.put_nowait(pcm)
        except Full:
            self.drops += 1
            try:
                self.queue.get_nowait()
            except Empty:
                pass  # sender drained it concurrently
            self.queue.put_nowait(pcm)  # only the audio callback produces chunks

    def drain(self):
        while True:
            try:
                yield self.queue.get_nowait()
            except Empty:
                return

    def accept_commit(self, data: dict) -> None:
        """SDK callbacks run on the asyncio thread. Empty commits also acknowledge stop."""
        try:
            text = data.get("text", "").strip()
            if not text:
                return
            log_transcript_stage(self.id, "event.committed", text)
            now = time.monotonic()
            if self.last_commit:
                last_text, last_time = self.last_commit
                if text == last_text and now - last_time < 1.5:
                    log_transcript_stage(self.id, "dedupe.skip", text)
                    return
            self.last_commit = (text, now)
            self.segments.append(text)
            if not self.stopping:
                print(f"Holding piece {len(self.segments)} until stop (session {self.id})")
        finally:
            self.committed.set()

    def take_text(self) -> str:
        text = join_live_segments(self.segments)
        self.segments.clear()
        return text
