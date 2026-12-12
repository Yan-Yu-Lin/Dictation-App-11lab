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
import re
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
from queue import Empty, Full, Queue
from typing import NamedTuple, Optional

import objc
import opencc
import pyaudio
import pyperclip

# PyObjC imports for NSApplication
from AppKit import (
    NSApplication,
    NSBackingStoreBuffered,
    NSColor,
    NSEvent,
    NSEventMaskFlagsChanged,
    NSEventModifierFlagShift,
    NSFont,
    NSFontAttributeName,
    NSLineBreakByWordWrapping,
    NSPanel,
    NSScreen,
    NSStatusWindowLevel,
    NSTextAlignmentLeft,
    NSTextField,
    NSView,
    NSWindowCollectionBehaviorCanJoinAllSpaces,
    NSWindowCollectionBehaviorFullScreenAuxiliary,
    NSWindowCollectionBehaviorIgnoresCycle,
    NSWindowCollectionBehaviorStationary,
    NSWindowCollectionBehaviorTransient,
    NSWindowStyleMaskBorderless,
)
from dotenv import load_dotenv
from elevenlabs import (
    AudioFormat,
    CommitStrategy,
    ElevenLabs,
    RealtimeAudioOptions,
    RealtimeEvents,
)
from elevenlabs.realtime.connection import RealtimeConnection
from Foundation import NSAttributedString, NSMakeRect, NSObject
from pynput.keyboard import Controller, Key
from PyObjCTools import AppHelper, MachSignals

import media_duck
from name_spelling import NameSpellings
from vocabulary import parse_keyterms, parse_library

# QuickMacHotKey for global hotkey interception (blocks keypress from reaching other apps)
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

# Load environment variables
load_dotenv()

# Configuration
# Using Cmd+Option+Control+D (hyper key + D)
TRIGGER_KEY = "d"  # The key to press with hyper key
SAMPLE_RATE = 16000  # 16kHz recommended by ElevenLabs
CHUNK_SIZE = 4096  # Audio chunk size (0.25 seconds at 16kHz)
AUDIO_FORMAT = pyaudio.paInt16  # 16-bit PCM
CHANNELS = 1  # Mono
MAX_AUDIO_QUEUE_CHUNKS = 120  # ~30s of buffered audio at CHUNK_SIZE=4096
CONNECT_TIMEOUT_SECONDS = 8.0
FINAL_TRANSCRIPT_TIMEOUT_SECONDS = 2.5
# Batch mode: one HTTP request per recording, sent after you stop.
MODES = ("live", "batch")
BATCH_MIN_TIMEOUT_SECONDS = 20  # longer recordings get 10 s + half their length
BATCH_ATTEMPTS = 2  # the audio is still in memory, so a failed request is retried once
TRANSCRIPT_DEBUG_LOG = os.getenv("DICTATION_TRANSCRIPT_DEBUG", "1") != "0"
CHARACTER_REPLACEMENTS_PATH = os.path.join(
    os.path.dirname(__file__), "character_replacements.json"
)
type ReplacementItems = list[tuple[str, str]]


class TextRules(NamedTuple):
    replacements: ReplacementItems
    names: NameSpellings


DEFAULT_CHARACTER_REPLACEMENTS = {
    "纔": "才",
}
KEYTERMS_PATH = os.path.join(os.path.dirname(__file__), "keyterms.json")
LIBRARY_PATH = os.path.join(os.path.dirname(__file__), "keyterm_library.json")

# Model profiles, picked with --model.
#   v2: the original setup, kept unchanged as a fallback.
#   v3: Scribe v3 Live + keyterms.json + OpenCC s2tw (Taiwan characters:
#       裡/才/啟/著 instead of s2t's 裏/纔/啓/着).
MODEL_PROFILES = {
    "v2": {
        "model_id": "scribe_v2_realtime",
        "batch_model_id": "scribe_v2",
        "label": "Scribe v2 Realtime",
        "opencc_config": "s2t",
        "use_keyterms": False,
    },
    "v3": {
        "model_id": "scribe_v3_live",
        "batch_model_id": "scribe_v3",
        "label": "Scribe v3 Live",
        "opencc_config": "s2tw",
        "use_keyterms": True,
    },
}
TRAILING_STRIP_CHARS = "。"
TRAILING_CUTOFF_DASH_CHARS = "-–—"
DICTATION_ELLIPSIS_ARTIFACT_RE = re.compile(r"[.．]{2,}|…+")
PASTE_REPLACEMENT_CHAR = "\ufffd"
PASTE_ZERO_WIDTH_CHARS = frozenset(("\u200b", "\u200c", "\u200d", "\ufeff"))
PASTE_ALLOWED_CONTROL_CHARS = frozenset(("\n", "\t", "\r"))


# Sound effects (macOS system sounds)
SOUND_START = "/System/Library/Sounds/Pop.aiff"  # Sound when recording starts
SOUND_STOP = "/System/Library/Sounds/Tink.aiff"  # Sound when recording stops
SOUND_START_VOLUME = 0.25
SOUND_STOP_VOLUME = 0.25

# Live preview on/off and live/batch mode. Shared by v2 and v3 and kept across restarts.
SETTINGS_PATH = os.path.expanduser(
    "~/Library/Application Support/Dictation-App-11lab/settings.json"
)
NOTICE_SECONDS = 1.4  # how long the "預覽 開/關" capsule stays up


def load_settings() -> dict:
    try:
        with open(SETTINGS_PATH, "r", encoding="utf-8") as file:
            data = json.load(file)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_settings(settings: dict):
    try:
        os.makedirs(os.path.dirname(SETTINGS_PATH), exist_ok=True)
        with open(SETTINGS_PATH, "w", encoding="utf-8") as file:
            json.dump(settings, file, ensure_ascii=False, indent=2)
    except OSError as e:
        print(f"⚠️  Could not save settings: {e}")


# Global state
event_loop = None  # Store reference to the event loop
async_loop_ready = threading.Event()  # Signals when async loop is initialized
status_overlay = None
live_preview_enabled = bool(load_settings().get("live_preview", True))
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


def _log_preview_text(text: str, limit: int = 220) -> str:
    """Build a single-line preview for transcript debug logs."""
    safe = text.replace("\n", "\\n")
    if len(safe) <= limit:
        return safe
    return safe[: limit - 3] + "..."


def log_transcript_stage(session_id: int, stage: str, text: str):
    """Print transcript text after each processing stage for debugging."""
    if not TRANSCRIPT_DEBUG_LOG:
        return
    preview = _log_preview_text(text)
    print(f"📊 [session {session_id}] {stage} (len={len(text)}): {preview}")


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


def remove_dictation_ellipsis_artifacts(text: str) -> str:
    """Remove STT ellipsis pause/cutoff artifacts anywhere in the transcript.

    Scribe can emit "......" / "……" when speech drops or pauses. For dictation,
    those are almost always noise, even mid-sentence. A single English period is
    preserved because that may be intentional punctuation.
    """
    return DICTATION_ELLIPSIS_ARTIFACT_RE.sub("", text)


def strip_trailing_final_punctuation(text: str) -> str:
    """Strip dictation artifacts that should never be pasted.

    Ellipsis artifacts are removed anywhere: "它有一個......this" -> "它有一個this".
    Dash cutoff markers are only removed at the end: "它有一個--" -> "它有一個".
    Internal dashes/hyphens are preserved.
    """
    stripped = remove_dictation_ellipsis_artifacts(text).rstrip()

    while stripped:
        before = stripped
        stripped = stripped.rstrip(TRAILING_STRIP_CHARS).rstrip()
        stripped = stripped.rstrip(TRAILING_CUTOFF_DASH_CHARS).rstrip()

        if stripped == before:
            break

    return stripped


CJK_CHAR_RE = re.compile(r"[㐀-鿿豈-﫿぀-ヿ]")
LATIN_CHAR_RE = re.compile(r"[A-Za-z]")
LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’-]*")
FULL_TO_HALF_PUNCT = {"，": ",", "。": ".", "？": "?", "！": "!", "；": ";", "：": ":"}
HALF_TO_FULL_PUNCT = {",": "，", ".": "。", "?": "？", "!": "！", ";": "；", ":": "："}
SENTENCE_END_FULL = "。？！"
SENTENCE_END_HALF = ".?!"


def _sentence_spans(text: str) -> list[tuple[int, int]]:
    """Split into sentences: after 。？！ / newline, or after .?! followed by space or end."""
    spans = []
    start = 0
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        boundary = c in SENTENCE_END_FULL or c == "\n" or (
            c in SENTENCE_END_HALF and (i + 1 == n or text[i + 1].isspace())
        )
        if boundary:
            j = i + 1
            while j < n and text[j] in SENTENCE_END_FULL + SENTENCE_END_HALF:
                j += 1
            spans.append((start, j))
            start = i = j
        else:
            i += 1
    if start < n:
        spans.append((start, n))
    return spans


def _half_mark_belongs_to_chinese(text: str, k: int) -> bool:
    """Should the half-width mark at k become full-width (it sits in a Chinese sentence)?"""
    c = text[k]
    j = k + 1
    while j < len(text) and text[j] == " ":
        j += 1
    nxt = text[j] if j < len(text) else ""
    next_is_cjk = bool(nxt) and bool(CJK_CHAR_RE.match(nxt))
    if c in ".?!":
        # A whole English clause ending here ("上面—— Your agent needs your input. 上面有…")
        # keeps its own mark; a word or two inside Chinese ("變成 DGX?") gets the Chinese one.
        before = text[:k]
        last_cjk = max((m.end() for m in CJK_CHAR_RE.finditer(before)), default=0)
        if len(LATIN_WORD_RE.findall(before[last_cjk:])) >= 3:
            return False
        if c == ".":
            return next_is_cjk  # keeps 3.5, Node.js
        return next_is_cjk or not nxt
    # , ; : only when Chinese follows: keeps 10:30 and "DGX, Spark" as they are
    return next_is_cjk


def normalize_mixed_punctuation(text: str) -> str:
    """English sentences get English punctuation, Chinese sentences get Chinese punctuation.

    Scribe picks the punctuation style per stretch of speech, so a short English sentence said
    between Chinese ones comes back as "Yeah，as expected，which is a good thing". The language is
    decided per sentence, not per word: a Chinese sentence that contains English words
    ("我剛剛選擇 GitHub Mobile，然後…") keeps its full-width marks.
      * sentence with Latin letters and no CJK: ，。？！；： -> , . ? ! ; : (plus a space before the next word)
      * sentence with CJK: , ; : . -> full-width when Chinese follows; ? ! -> full-width at the end too
    """
    if not text:
        return text
    english_at = [False] * len(text)
    chinese_at = [False] * len(text)
    for s, e in _sentence_spans(text):
        segment = text[s:e]
        has_cjk = bool(CJK_CHAR_RE.search(segment))
        is_english = not has_cjk and bool(LATIN_CHAR_RE.search(segment))
        for k in range(s, e):
            english_at[k] = is_english
            chinese_at[k] = has_cjk

    out: list[str] = []
    skip_spaces = False
    for k, c in enumerate(text):
        if skip_spaces:
            if c == " ":
                continue
            skip_spaces = False
        nxt = text[k + 1] if k + 1 < len(text) else ""
        if english_at[k] and c in FULL_TO_HALF_PUNCT:
            out.append(FULL_TO_HALF_PUNCT[c])
            if nxt and not nxt.isspace() and nxt not in FULL_TO_HALF_PUNCT and nxt not in HALF_TO_FULL_PUNCT:
                out.append(" ")
        elif chinese_at[k] and c in HALF_TO_FULL_PUNCT and _half_mark_belongs_to_chinese(text, k):
            while out and out[-1] == " ":
                out.pop()
            out.append(HALF_TO_FULL_PUNCT[c])
            skip_spaces = True
        else:
            out.append(c)
    return "".join(out)


DASH_RUN_RE = re.compile(r"\s*[—–―]+\s*")


def remove_em_dashes(text: str) -> str:
    """Drop the em/en dashes Scribe writes for pauses and restarts.

    Scribe (v3 Live especially) marks a pause or a changed thought with "——"
    ("我待會我就——你要幫我"); there is no API option to turn that off. The dash
    is removed; between two English words it becomes ", " so they don't run
    together; before Chinese text after English, a space is kept. Plain hyphens
    ("render-patch", "-") are not touched.
    """

    def replace(match: re.Match) -> str:
        before = text[: match.start()]
        after = text[match.end() :]
        prev = before[-1:] if before else ""
        nxt = after[:1]
        prev_latin = prev.isascii() and prev.isalnum()
        next_latin = nxt.isascii() and nxt.isalnum()
        if not prev or not nxt:
            return ""  # at the start or end: just drop it
        if prev_latin and next_latin:
            return ", "  # "devices——it's" -> "devices, it's"
        if prev_latin or next_latin:
            return " "  # "上面—— Your agent" -> "上面 Your agent"; "連——Line" -> "連 Line"
        if prev in "，。？！、；：,.?!;:" or nxt in "，。？！、；：,.?!;:":
            return ""
        return "，"  # Chinese on both sides: a comma keeps the pause readable

    return DASH_RUN_RE.sub(replace, text)


def join_live_segments(segments: list[str]) -> str:
    """Join the pieces Scribe Live committed during one recording into one text.

    A long live recording comes back in several pieces, because Scribe commits
    on its own about every 35 s. A piece that was cut mid-sentence ends with a
    dash marker; the marker is dropped. A space is added only where an English
    word meets the next word, the way Scribe spaces text inside one piece.
    """
    joined = ""
    for segment in segments:
        segment = segment.strip()
        if not segment:
            continue
        joined = joined.rstrip(TRAILING_CUTOFF_DASH_CHARS).rstrip()
        if not joined:
            joined = segment
            continue
        prev, nxt = joined[-1], segment[0]
        prev_latin = prev.isascii() and (prev.isalnum() or prev in ".,?!;:")
        next_latin = nxt.isascii() and nxt.isalnum()
        prev_cjk = bool(CJK_CHAR_RE.match(prev))
        next_cjk = bool(CJK_CHAR_RE.match(nxt))
        if (prev_latin and (next_latin or next_cjk)) or (prev_cjk and next_latin):
            joined += " "
        joined += segment
    return joined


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


class StatusOverlay(NSObject):
    """Always-on-top dictation indicator with live transcript preview.

    Idle sessions show just a steady red dot (recording) or orange dot
    (finalizing); as partial transcripts stream in, the capsule widens to
    preview what is being transcribed, then wraps onto more lines. When the
    text outgrows MAX_LINES, the oldest words are dropped so the newest stay
    visible.
    """

    WIDTH = 30
    HEIGHT = 30
    TOP_MARGIN = 18
    DOT_SIZE = 10
    TEXT_SPACING = 8  # gap between dot and preview text
    TEXT_PADDING_RIGHT = 12
    MAX_TEXT_WIDTH = 460  # px; longer text wraps onto the next line
    MAX_LINES = 4  # beyond this, older words scroll away (dropped at the head)
    FONT_SIZE = 13

    def init(self):
        self = objc.super(StatusOverlay, self).init()
        if self is None:
            return None

        self.panel = None
        self.dot_view = None
        self.preview_label = None
        self.preview_font = NSFont.systemFontOfSize_(self.FONT_SIZE)
        self.line_height = math.ceil(
            self.preview_font.ascender()
            - self.preview_font.descender()
            + self.preview_font.leading()
        )
        self.text_width = 0
        self.text_height = 0
        self.screen_frame = None
        self.mode = "hidden"  # hidden / recording / finalizing
        self.preview_text = ""  # latest partial, kept even while preview is off
        self.notice_token = 0
        self.notice_active = False
        self._create_panel()
        return self

    def _current_width(self) -> float:
        if self.text_width <= 0:
            return self.WIDTH
        return self.WIDTH + self.text_width + self.TEXT_PADDING_RIGHT

    def _current_height(self) -> float:
        # One line keeps the original 30px pill; extra lines grow downward.
        extra = max(0, self.text_height - self.line_height)
        return self.HEIGHT + extra

    def _pick_screen_frame(self):
        """Visible frame of the screen under the mouse (or main screen)."""
        point = NSEvent.mouseLocation()
        screen = None
        for candidate in NSScreen.screens():
            frame = candidate.frame()
            min_x = frame.origin.x
            min_y = frame.origin.y
            max_x = frame.origin.x + frame.size.width
            max_y = frame.origin.y + frame.size.height
            if min_x <= point.x <= max_x and min_y <= point.y <= max_y:
                screen = candidate
                break

        if screen is None:
            screen = NSScreen.mainScreen()

        return screen.visibleFrame() if screen is not None else None

    def _screen_rect(self):
        """Panel rect centered top-of-screen for the current capsule size."""
        width = self._current_width()
        height = self._current_height()
        frame = self.screen_frame
        if frame is None:
            return NSMakeRect(40, 40, width, height)
        x = frame.origin.x + (frame.size.width - width) / 2
        y = frame.origin.y + frame.size.height - height - self.TOP_MARGIN
        return NSMakeRect(x, y, width, height)

    def _create_panel(self):
        self.screen_frame = self._pick_screen_frame()
        frame = self._screen_rect()
        self.panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            frame,
            NSWindowStyleMaskBorderless,
            NSBackingStoreBuffered,
            False,
        )
        self.panel.setFloatingPanel_(True)
        self.panel.setLevel_(NSStatusWindowLevel)
        self.panel.setCollectionBehavior_(
            NSWindowCollectionBehaviorCanJoinAllSpaces
            | NSWindowCollectionBehaviorFullScreenAuxiliary
            | NSWindowCollectionBehaviorTransient
            | NSWindowCollectionBehaviorStationary
            | NSWindowCollectionBehaviorIgnoresCycle
        )
        self.panel.setOpaque_(False)
        self.panel.setHasShadow_(True)
        self.panel.setBackgroundColor_(NSColor.clearColor())
        self.panel.setIgnoresMouseEvents_(True)
        self.panel.setHidesOnDeactivate_(False)

        content = self.panel.contentView()
        content.setWantsLayer_(True)
        layer = content.layer()
        layer.setCornerRadius_(self.WIDTH / 2)
        layer.setMasksToBounds_(True)
        layer.setBackgroundColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.02, 0.02, 0.03, 0.96
            ).CGColor()
        )

        dot_x = (self.WIDTH - self.DOT_SIZE) / 2
        dot_y = (self.HEIGHT - self.DOT_SIZE) / 2
        self.dot_view = NSView.alloc().initWithFrame_(
            NSMakeRect(dot_x, dot_y, self.DOT_SIZE, self.DOT_SIZE)
        )
        self.dot_view.setWantsLayer_(True)
        dot_layer = self.dot_view.layer()
        dot_layer.setCornerRadius_(self.DOT_SIZE / 2)
        dot_layer.setBackgroundColor_(NSColor.systemRedColor().CGColor())
        content.addSubview_(self.dot_view)

        self.preview_label = NSTextField.wrappingLabelWithString_("")
        self.preview_label.setFont_(self.preview_font)
        self.preview_label.setTextColor_(
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.92, 0.92, 0.94, 0.92
            )
        )
        self.preview_label.setAlignment_(NSTextAlignmentLeft)
        self.preview_label.setLineBreakMode_(NSLineBreakByWordWrapping)
        self.preview_label.setMaximumNumberOfLines_(0)
        self.preview_label.setHidden_(True)
        content.addSubview_(self.preview_label)

        self.hide()

    def _set_dot_color(self, color):
        if not self.dot_view:
            return
        dot_layer = self.dot_view.layer()
        if dot_layer:
            dot_layer.setBackgroundColor_(color.CGColor())

    def _single_line_width(self, text: str) -> int:
        attributed = NSAttributedString.alloc().initWithString_attributes_(
            text, {NSFontAttributeName: self.preview_font}
        )
        return math.ceil(attributed.size().width) + 6

    def _wrapped_height(self, text: str, width: float) -> int:
        """Height the label needs to show text wrapped at width."""
        self.preview_label.setStringValue_(text)
        size = self.preview_label.cell().cellSizeForBounds_(
            NSMakeRect(0, 0, width, 100000)
        )
        return math.ceil(size.height)

    def _layout_text(self, text: str) -> str:
        """Size the label for text; drop the oldest words past MAX_LINES."""
        width = self._single_line_width(text)
        if width <= self.MAX_TEXT_WIDTH:
            self.text_width = width
            self.text_height = self.line_height
            return text

        self.text_width = self.MAX_TEXT_WIDTH
        max_height = self.line_height * self.MAX_LINES
        if self._wrapped_height(text, self.text_width) <= max_height:
            self.text_height = self._wrapped_height(text, self.text_width)
            return text

        # Binary-search the smallest cut that fits, keeping the newest words.
        low, high = 1, len(text) - 1
        while low < high:
            mid = (low + high) // 2
            if self._wrapped_height("…" + text[mid:], self.text_width) <= max_height:
                high = mid
            else:
                low = mid + 1
        text = "…" + text[low:]
        self.text_height = self._wrapped_height(text, self.text_width)
        return text

    def _apply_width(self):
        """Resize the capsule around the preview text (instant, no animation)."""
        if not self.panel:
            return
        height = self._current_height()
        # Content view is bottom-up: keep the dot on the first line, and the
        # text block padded the same as a single-line pill.
        dot_y = height - (self.HEIGHT + self.DOT_SIZE) / 2
        dot_frame = self.dot_view.frame()
        dot_frame.origin.y = dot_y
        self.dot_view.setFrame_(dot_frame)

        padding = (self.HEIGHT - self.line_height) / 2
        self.preview_label.setFrame_(
            NSMakeRect(
                self.WIDTH - (self.WIDTH - self.DOT_SIZE) / 2 + self.TEXT_SPACING,
                padding,
                self.text_width,
                max(self.text_height, 0),
            )
        )
        self.preview_label.setHidden_(self.text_width <= 0)
        self.panel.setFrame_display_(self._screen_rect(), True)

    def _set_text(self, text: str):
        """Show text in the capsule, or collapse to just the dot when empty."""
        if text:
            self.preview_label.setStringValue_(self._layout_text(text))
        else:
            self.preview_label.setStringValue_("")
            self.text_width = 0
            self.text_height = 0
        self._apply_width()

    def _render_session(self):
        """Redraw the recording/finalizing view from the current state."""
        color = (
            NSColor.systemOrangeColor()
            if self.mode == "finalizing"
            else NSColor.systemRedColor()
        )
        self._set_dot_color(color)
        self._set_text(self.preview_text if live_preview_enabled else "")
        self.panel.orderFrontRegardless()

    def _cancel_notice(self):
        self.notice_token += 1
        self.notice_active = False

    def show_recording(self):
        if not self.panel:
            return
        self._cancel_notice()
        # Pick the screen once per session so the capsule doesn't jump
        # between displays while the mouse moves.
        self.screen_frame = self._pick_screen_frame()
        self.mode = "recording"
        self.preview_text = ""
        self._render_session()

    def show_finalizing(self):
        if not self.panel:
            return
        self.mode = "finalizing"
        if not self.notice_active:
            self._render_session()

    def show_partial(self, text: str):
        if not self.panel:
            return
        text = text.replace("\n", " ").strip()
        if not text:
            return
        self.preview_text = text
        if live_preview_enabled and not self.notice_active:
            self._set_text(text)

    def show_notice(self, text: str):
        """Briefly show a message (e.g. preview toggled), then go back."""
        if not self.panel:
            return
        self.notice_token += 1
        token = self.notice_token
        self.notice_active = True
        if self.mode == "hidden":
            self.screen_frame = self._pick_screen_frame()
        self._set_dot_color(NSColor.systemBlueColor())
        self._set_text(text)
        self.panel.orderFrontRegardless()
        AppHelper.callLater(NOTICE_SECONDS, self._end_notice, token)

    def _end_notice(self, token: int):
        if token != self.notice_token:
            return  # a newer notice or a new recording took over
        self.notice_active = False
        if self.mode == "hidden":
            self.hide()
        else:
            self._render_session()

    def hide(self):
        self.mode = "hidden"
        self.preview_text = ""
        if self.notice_active:
            return  # let the notice finish; _end_notice hides afterwards
        if self.panel:
            self.panel.orderOut_(None)
        if self.preview_label:
            self.preview_label.setStringValue_("")
        self.text_width = 0
        self.text_height = 0


def paste_text(text):
    """Paste text using clipboard (much faster than typing)"""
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
    except Exception as e:
        # Fallback to typing if paste fails
        keyboard_controller = Controller()
        keyboard_controller.type(text)


class DictationApp:
    def __init__(self, chinese="tw", model="v3", mode="live", microphone="builtin"):
        self.profile = MODEL_PROFILES[model]
        # "builtin" = always record with the MacBook's own microphone (falls back to
        # the system default when the lid is closed); "system" = the system default.
        self.microphone = microphone
        self.audio_device_id: Optional[int] = None  # CoreAudio id of the open mic
        self.mode = mode  # "live" or "batch"; read when a recording starts
        # Keep each batch's starting keyterms through upload and any retry.
        self.batch_sessions: dict[int, list[str]] = {}
        self.batch_tail: Optional[asyncio.Task] = None  # newest batch job (paste order)
        # Live mode: text Scribe committed while still recording, pasted at stop.
        self.live_segments: dict[int, list[str]] = {}
        self.paste_tasks: set[asyncio.Task] = set()
        self.is_recording = False
        self.audio_stream = None
        self.audio_interface = None
        self.connection = None
        self.last_partial_text = ""
        self.audio_queue = None  # Will be created per session
        self.audio_queue_session_id = None
        self.session_id = 0  # Track session number to handle parallel cleanup
        self.current_sender_task = None  # Track the current send_audio_chunks task
        self.session_lock = asyncio.Lock()  # Serialize start/stop
        self.active_session_id: Optional[int] = (
            None  # Identify which session events belong to
        )
        self.cleanup_task: Optional[asyncio.Task] = None
        self.connect_tasks: dict[int, asyncio.Task] = {}
        self.stopping_sessions: set[int] = set()
        self.registered_connection_sessions: set[int] = set()
        self.session_started_sessions: set[int] = set()
        self.commit_events: dict[int, asyncio.Event] = {}
        self.last_committed_text_by_session: dict[int, tuple[str, float]] = {}
        self.audio_callback_counts: dict[int, int] = {}
        self.audio_drop_counts: dict[int, int] = {}
        self.sender_chunk_counts: dict[int, int] = {}
        self.session_peak_audio: dict[int, int] = {}
        self.session_rms_sum: dict[int, float] = {}
        self.sender_first_send_at: dict[int, float] = {}
        self.paste_lock = asyncio.Lock()

        # Initialize Chinese character converter
        # s2t: Simplified to Traditional, t2s: Traditional to Simplified
        self.chinese_variant = chinese
        if chinese == "tw":
            self.chinese_converter = opencc.OpenCC(self.profile["opencc_config"])
        else:
            self.chinese_converter = opencc.OpenCC("t2s")
        self._replacement_source: Optional[str] = None
        self.character_replacement_items = list(DEFAULT_CHARACTER_REPLACEMENTS.items())
        self._load_character_replacements()
        self._keyterms_source: Optional[str] = None
        self._keyterms_by_mode: dict[str, list[str]] = {"live": [], "batch": []}
        self.keyterms = self._load_keyterms(self.mode)
        self._library_source: Optional[str] = None
        self._library: list[str] = []
        self._names = NameSpellings({})
        self._pending_libraries: dict[int, list[str]] = {}
        if self.profile["model_id"] == "scribe_v3_live":
            self._load_library()

        # Initialize ElevenLabs client
        elevenlabs_key = os.getenv("ELEVENLABS_API_KEY")
        if not elevenlabs_key:
            print("ERROR: ELEVENLABS_API_KEY not found in .env file")
            sys.exit(1)

        self._install_realtime_event_history_patch()
        self.elevenlabs = ElevenLabs(api_key=elevenlabs_key)

        print(f"ElevenLabs API Key: ...{elevenlabs_key[-4:]}")

        # Keep PyAudio alive for the app lifetime. The input stream is opened
        # lazily and then start/stop is reused across sessions. Avoid repeated
        # close/open cycles on macOS because PortAudio/CoreAudio can produce
        # callbacks with all-zero buffers after rapid device teardown.
        self.audio_interface = pyaudio.PyAudio()
        self.audio_stream = None

        print("Dictation App Ready!")
        print(
            f"Model: {self.profile['label']} ({self.profile['model_id']}), "
            f"OpenCC: {self.profile['opencc_config']}, keyterms: {len(self.keyterms)}"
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

    def _load_character_replacements(self) -> None:
        """Publish a fresh list only after validating the entire file."""
        try:
            with open(CHARACTER_REPLACEMENTS_PATH, "r", encoding="utf-8") as file:
                content = file.read()
            if content == self._replacement_source:
                return
            loaded = json.loads(content)
            if not isinstance(loaded, dict):
                raise ValueError("top-level JSON value must be an object")

            replacements = dict(DEFAULT_CHARACTER_REPLACEMENTS)
            for source, target in loaded.items():
                if not isinstance(source, str) or not isinstance(target, str):
                    raise ValueError("all replacement keys and values must be strings")
                if not source:
                    raise ValueError("replacement keys cannot be empty strings")
                replacements[source] = target
        except (OSError, ValueError) as e:
            print(
                f"Failed to load character_replacements.json ({e}); "
                f"keeping {len(self.character_replacement_items)} replacements"
            )
            return

        self.character_replacement_items = sorted(
            replacements.items(), key=lambda item: len(item[0]), reverse=True
        )
        self._replacement_source = content
        print(f"🔤 Character replacements loaded: {len(self.character_replacement_items)}")

    def _load_keyterms(self, mode: str) -> list[str]:
        """Keep both selections so a mode switch during a bad save stays valid."""
        previous = self._keyterms_by_mode[mode]
        if not self.profile["use_keyterms"]:
            return previous
        try:
            with open(KEYTERMS_PATH, "r", encoding="utf-8") as file:
                content = file.read()
            if content == self._keyterms_source:
                return previous
            selections = parse_keyterms(content)
        except (OSError, ValueError) as e:
            print(
                f"Failed to load keyterms.json ({e}); "
                f"keeping {len(previous)} {mode} terms"
            )
            return previous

        self._keyterms_by_mode = selections
        self._keyterms_source = content
        print(
            f"Keyterms loaded: live: {len(selections['live'])} "
            f"({sum(map(len, selections['live']))} chars), batch: {len(selections['batch'])}"
        )
        return selections[mode]

    def _load_library(self) -> None:
        """Optional local vocabulary. Only an explicit [] clears the last good list."""
        try:
            with open(LIBRARY_PATH, encoding="utf-8") as file:
                content = file.read()
            if content == self._library_source:
                return
            library = parse_library(content)
        except (OSError, ValueError) as e:
            if self._library_source is not None or not isinstance(e, FileNotFoundError):
                print(
                    f"Failed to load keyterm_library.json ({e}); "
                    f"keeping {len(self._library)} terms"
                )
            return
        self._library_source = content
        self._library = library.prompts
        if self.chinese_variant == "tw":
            self._names = NameSpellings(library.spellings)
        print(f"Keyterm library loaded: {len(self._library)} terms")

    @staticmethod
    def apply_character_replacements(text: str, replacements: ReplacementItems) -> str:
        """Apply literal character replacements using longest match first.

        Prints a before/after log when any replacement actually fires, listing
        which mappings were used.
        """
        original = text
        applied: list[str] = []
        for source, target in replacements:
            if source in text:
                count = text.count(source)
                applied.append(f"{source}→{target} (×{count})")
                text = text.replace(source, target)
        if applied:
            print(f"🔤 Replacements applied: {', '.join(applied)}")
            print(f"   before: {original}")
            print(f"   after:  {text}")
        return text

    @staticmethod
    def _install_realtime_event_history_patch():
        """Record SDK-emitted events so early session_started can be replayed."""
        if getattr(RealtimeConnection, "_dictation_event_history_patch", False):
            return

        original_emit = RealtimeConnection._emit

        def emit_with_history(connection, event, *args):
            history = getattr(connection, "_dictation_event_history", None)
            if history is None:
                history = []
                connection._dictation_event_history = history
            history.append((event, args))
            return original_emit(connection, event, *args)

        RealtimeConnection._emit = emit_with_history
        RealtimeConnection._dictation_event_history_patch = True

    def _replay_early_session_started(self, connection, session_id: int):
        """Replay session_started if the SDK emitted it before handlers existed."""
        if session_id in self.session_started_sessions:
            return

        for event, args in getattr(connection, "_dictation_event_history", []):
            event_value = getattr(event, "value", event)
            if event_value != RealtimeEvents.SESSION_STARTED.value:
                continue

            data = args[0] if args else {}
            print(f"🔁 Replaying early session_started event (session {session_id})")
            self.on_session_started(data, session_id)
            return

    def _register_connection_handlers(self, connection, session_id: int):
        """Register WebSocket event handlers once for a session."""
        if session_id in self.registered_connection_sessions:
            return

        connection.on(
            RealtimeEvents.SESSION_STARTED,
            lambda data, sid=session_id: self.on_session_started(data, sid),
        )
        connection.on(
            RealtimeEvents.PARTIAL_TRANSCRIPT,
            lambda data, sid=session_id: self.on_partial_transcript(data, sid),
        )
        connection.on(
            RealtimeEvents.COMMITTED_TRANSCRIPT,
            lambda data, sid=session_id: self.on_committed_transcript(data, sid),
        )
        connection.on(
            RealtimeEvents.ERROR,
            lambda error, sid=session_id: self.on_error(error, sid),
        )
        connection.on(
            RealtimeEvents.CLOSE,
            lambda *_, sid=session_id: self.on_close(sid),
        )
        self.registered_connection_sessions.add(session_id)
        self._replay_early_session_started(connection, session_id)

    async def start_recording(self):
        """Start recording audio and connect to ElevenLabs"""
        async with self.session_lock:
            if self.is_recording:
                return

            self.is_recording = True
            self.last_partial_text = ""

            # Increment session ID for this new session
            self.session_id += 1
            current_session = self.session_id
            self.active_session_id = current_session
            self.commit_events[current_session] = asyncio.Event()
            self.audio_callback_counts[current_session] = 0
            self.audio_drop_counts[current_session] = 0
            self.sender_chunk_counts[current_session] = 0
            self.session_peak_audio[current_session] = 0
            self.session_rms_sum[current_session] = 0.0

            # Freeze settings until stop; background jobs retain this list by reference.
            mode = self.mode
            self._load_character_replacements()
            self.keyterms = self._load_keyterms(mode)
            batch = mode == "batch"
            if self.profile["model_id"] == "scribe_v3_live":
                self._load_library()
            if batch:
                self.batch_sessions[current_session] = self.keyterms
            elif self._library:
                self._pending_libraries[current_session] = self._library

            # Create a NEW queue for this session (isolates from previous sessions).
            # Batch keeps the whole recording, so its queue has no size limit.
            self.audio_queue = Queue(maxsize=0 if batch else MAX_AUDIO_QUEUE_CHUNKS)
            self.audio_queue_session_id = current_session

        # Start the existing stream object instead of closing/re-opening the
        # CoreAudio device every session.
        try:
            self._ensure_audio_stream()
            if not self.audio_stream.is_active():
                self.audio_stream.start_stream()

            play_sound(SOUND_START, SOUND_START_VOLUME)
            set_media_ducking(True, self.audio_device_id)
            set_overlay_recording()
            print("\n🎙️  Recording started. Listening now...")
            if batch:
                print("📼 Batch mode: audio is sent when you stop")
            else:
                print("🔄 Connecting to ElevenLabs realtime...")
        except Exception as e:
            print(f"❌ Error starting audio stream: {e}")
            set_media_ducking(False)
            hide_overlay()
            if self.audio_stream is not None:
                try:
                    self.audio_stream.close()
                except Exception:
                    pass
                self.audio_stream = None
                self.audio_device_id = None
            async with self.session_lock:
                if self.active_session_id == current_session:
                    self.is_recording = False
                    self.active_session_id = None
                    self.audio_queue = None
                    self.audio_queue_session_id = None
                self.commit_events.pop(current_session, None)
                self.batch_sessions.pop(current_session, None)
                self._pending_libraries.pop(current_session, None)
            return

        if batch:
            return  # nothing to connect; stop_recording sends the audio

        # Connect to ElevenLabs Realtime API (outside lock to keep hotkey responsive)
        try:
            realtime_client = getattr(self.elevenlabs.speech_to_text, "realtime", None)
            if realtime_client is None:
                raise RuntimeError(
                    "Realtime client unavailable in current ElevenLabs SDK"
                )

            # SDK 2.45 has no options for these. Patch only this connection's
            # helper so overlapping starts cannot reuse another session's terms.
            original_build_websocket_url = realtime_client._build_websocket_url
            extra_query = urllib.parse.urlencode(
                {"no_verbatim": "true", "keyterms": self.keyterms}, doseq=True
            )

            def build_websocket_url_with_extras(*args, **kwargs):
                url = original_build_websocket_url(*args, **kwargs)
                separator = "&" if "?" in url else "?"
                return f"{url}{separator}{extra_query}"

            realtime_client = copy.copy(realtime_client)
            realtime_client._build_websocket_url = build_websocket_url_with_extras

            connect_task = asyncio.create_task(
                realtime_client.connect(
                    RealtimeAudioOptions(
                        model_id=self.profile["model_id"],
                        audio_format=AudioFormat.PCM_16000,
                        sample_rate=SAMPLE_RATE,
                        commit_strategy=CommitStrategy.MANUAL,
                        include_timestamps=False,
                    )
                )
            )
            self.connect_tasks[current_session] = connect_task

            new_connection = await asyncio.wait_for(
                connect_task,
                timeout=CONNECT_TIMEOUT_SECONDS,
            )
            self._register_connection_handlers(new_connection, current_session)

            # Stop may have happened while the websocket was connecting.
            # In that case cleanup owns this connection and will flush buffered audio.
            if current_session in self.stopping_sessions:
                return

            # If a stop happened during connect, drop this connection
            if (not self.is_recording) or (self.active_session_id != current_session):
                await new_connection.close()
                return

            # Only assign to self.connection after successfully creating it
            # Verify session is still current (protect against stale starts)
            if self.active_session_id != current_session:
                await new_connection.close()
                return

            self.connection = new_connection

            # Start sender only after websocket is ready.
            # Audio captured before this point stays buffered in self.audio_queue.
            self.current_sender_task = asyncio.create_task(
                self.send_audio_chunks(
                    new_connection, self.audio_queue, current_session
                )
            )

        except asyncio.TimeoutError:
            print(
                f"❌ Timed out connecting to ElevenLabs after {CONNECT_TIMEOUT_SECONDS:.1f}s"
            )
            if current_session in self.stopping_sessions:
                return
            hide_overlay()
            set_media_ducking(False)
            self._stop_audio_stream()
            if self.active_session_id == current_session:
                self.audio_queue = None
                self.audio_queue_session_id = None
                self.current_sender_task = None
                self.connection = None
                self.is_recording = False
                self.active_session_id = None
            self.commit_events.pop(current_session, None)
            self.connect_tasks.pop(current_session, None)
            self.registered_connection_sessions.discard(current_session)
            self._pending_libraries.pop(current_session, None)
            return
        except Exception as e:
            print(f"❌ Error connecting to ElevenLabs: {e}")
            if current_session in self.stopping_sessions:
                return
            hide_overlay()
            set_media_ducking(False)
            self._stop_audio_stream()
            if self.active_session_id == current_session:
                self.audio_queue = None
                self.audio_queue_session_id = None
                self.current_sender_task = None
                self.connection = None
                self.is_recording = False
                self.active_session_id = None
            self.commit_events.pop(current_session, None)
            self.connect_tasks.pop(current_session, None)
            self.registered_connection_sessions.discard(current_session)
            self._pending_libraries.pop(current_session, None)

    async def _send_audio(self, connection, session_id: int, pcm: bytes):
        """The first chunk can come from normal capture or the stop-time flush."""
        audio = base64.b64encode(pcm).decode("ascii")
        library = self._pending_libraries.pop(session_id, None)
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

    async def send_audio_chunks(self, connection, audio_queue: Queue, session_id: int):
        """Send audio chunks from the queue to ElevenLabs for one session."""
        print(f"📡 Sender task started (session {session_id})")
        last_wait_log = time.monotonic()
        try:
            while self.is_recording and self.active_session_id == session_id:
                try:
                    # Get audio chunk from queue (non-blocking with timeout)
                    try:
                        audio_data = audio_queue.get(timeout=0.01)
                    except Empty:
                        now = time.monotonic()
                        if now - last_wait_log >= 0.75:
                            callback_count = self.audio_callback_counts.get(
                                session_id, 0
                            )
                            print(
                                f"📡 Waiting for audio chunks "
                                f"(session {session_id}, callbacks={callback_count})"
                            )
                            last_wait_log = now
                        await asyncio.sleep(0.01)
                        continue

                    await self._send_audio(connection, session_id, audio_data)
                    chunk_count = self.sender_chunk_counts.get(session_id, 0) + 1
                    self.sender_chunk_counts[session_id] = chunk_count
                    chunk_peak, chunk_rms = pcm16_level(audio_data)
                    if chunk_peak > self.session_peak_audio.get(session_id, 0):
                        self.session_peak_audio[session_id] = chunk_peak
                    self.session_rms_sum[session_id] = (
                        self.session_rms_sum.get(session_id, 0.0) + chunk_rms
                    )
                    if chunk_count == 1:
                        self.sender_first_send_at[session_id] = time.monotonic()
                        callback_count = self.audio_callback_counts.get(session_id, 0)
                        peak, rms = pcm16_level(audio_data)
                        print(
                            f"📡 First audio chunk sent "
                            f"(session {session_id}, callbacks={callback_count}, "
                            f"peak={peak}, rms={rms:.1f})"
                        )
                    elif chunk_count % 20 == 0:
                        callback_count = self.audio_callback_counts.get(session_id, 0)
                        drop_count = self.audio_drop_counts.get(session_id, 0)
                        print(
                            f"📡 Sent {chunk_count} audio chunks "
                            f"(session {session_id}, callbacks={callback_count}, "
                            f"drops={drop_count})"
                        )

                except Exception as e:
                    print(f"⚠️  Error sending audio (session {session_id}): {e}")
                    await asyncio.sleep(0.01)

        except asyncio.CancelledError:
            # Task was cancelled, clean exit
            pass
        finally:
            callback_count = self.audio_callback_counts.get(session_id, 0)
            chunk_count = self.sender_chunk_counts.get(session_id, 0)
            drop_count = self.audio_drop_counts.get(session_id, 0)
            session_peak = self.session_peak_audio.get(session_id, 0)
            avg_rms = self.session_rms_sum.get(session_id, 0.0) / max(chunk_count, 1)
            print(
                f"📡 Sender task stopped (session {session_id}, "
                f"sent={chunk_count}, callbacks={callback_count}, drops={drop_count}, "
                f"peak={session_peak}, avg_rms={avg_rms:.1f})"
            )

    async def stop_recording(self):
        """Stop recording and commit the transcript"""
        async with self.session_lock:
            if not self.is_recording:
                return

            current_session = self.active_session_id or self.session_id

            # Immediately stop recording to allow new session to start
            self.is_recording = False
            self.stopping_sessions.add(current_session)

            # Bring playback back first, so the stop sound is not played into silence
            set_media_ducking(False)
            play_sound(SOUND_STOP, SOUND_STOP_VOLUME)
            set_overlay_finalizing()

            print("\n🛑 Recording stopped. Finalizing transcription...")

            # Cancel sender task; any remaining buffered chunks are flushed in cleanup
            if self.current_sender_task and not self.current_sender_task.done():
                self.current_sender_task.cancel()
                try:
                    await self.current_sender_task  # Wait for cancellation to complete
                except asyncio.CancelledError:
                    pass  # Expected

            # Stop capture so macOS can release the active mic indicator, but
            # keep the same PortAudio stream object for the next session.
            self._stop_audio_stream()

            # Capture references to current session's resources
            old_connection = self.connection
            old_audio_queue = self.audio_queue
            old_connect_task = self.connect_tasks.get(current_session)
            queued_chunks = old_audio_queue.qsize() if old_audio_queue else 0
            print(
                f"📊 Session {current_session} audio summary before cleanup: "
                f"callbacks={self.audio_callback_counts.get(current_session, 0)}, "
                f"sent={self.sender_chunk_counts.get(current_session, 0)}, "
                f"queued={queued_chunks}, "
                f"drops={self.audio_drop_counts.get(current_session, 0)}"
            )

            # Clear references immediately so new session can start
            self.connection = None
            self.audio_queue = None
            self.audio_queue_session_id = None
            self.current_sender_task = None

            if current_session in self.batch_sessions:
                self.batch_tail = asyncio.create_task(
                    self._finish_batch_session(
                        old_audio_queue,
                        current_session,
                        TextRules(self.character_replacement_items, self._names),
                        self.batch_tail,
                    )
                )
                return

            # Clean up old session asynchronously in background and remember task
            self.cleanup_task = asyncio.create_task(
                self._cleanup_session(
                    old_connection,
                    old_audio_queue,
                    current_session,
                    TextRules(self.character_replacement_items, self._names),
                    old_connect_task,
                )
            )

    async def _flush_remaining_audio(
        self,
        connection,
        audio_queue: Optional[Queue],
        session_to_cleanup: int,
    ):
        """Flush any buffered chunks that were captured before stop."""
        if not connection or not audio_queue:
            return

        flushed = 0
        while True:
            try:
                audio_data = audio_queue.get_nowait()
            except Empty:
                break

            await self._send_audio(connection, session_to_cleanup, audio_data)
            flushed += 1
            self.sender_chunk_counts[session_to_cleanup] = (
                self.sender_chunk_counts.get(session_to_cleanup, 0) + 1
            )

        if flushed > 0:
            print(
                f"📤 Flushed {flushed} buffered chunks (session {session_to_cleanup})"
            )

    async def _cleanup_session(
        self,
        connection,
        audio_queue: Optional[Queue],
        session_to_cleanup: int,
        rules: TextRules,
        connect_task: Optional[asyncio.Task] = None,
    ):
        """Clean up a session's resources in the background"""
        try:
            if connection is None and connect_task is not None:
                try:
                    connection = await asyncio.wait_for(
                        asyncio.shield(connect_task),
                        timeout=CONNECT_TIMEOUT_SECONDS,
                    )
                    self._register_connection_handlers(connection, session_to_cleanup)
                    print(
                        "🔌 WebSocket connected after stop; finalizing buffered audio"
                    )
                except asyncio.TimeoutError:
                    print(
                        "⚠️  Connection did not finish after stop; dropping buffered audio"
                    )
                except asyncio.CancelledError:
                    print("⚠️  Connection task was cancelled during cleanup")
                except Exception as e:
                    print(f"⚠️  Connection failed during cleanup: {e}")

            # Commit and close connection
            if connection:
                try:
                    await self._flush_remaining_audio(
                        connection, audio_queue, session_to_cleanup
                    )

                    # Reset the event so we wait for the commit caused by this stop.
                    # Without this, prior auto-commit events (e.g. 90s periodic commit)
                    # can make wait() return immediately and drop the final chunk.
                    commit_event = self.commit_events.get(session_to_cleanup)
                    if commit_event:
                        commit_event.clear()

                    await connection.commit()

                    if commit_event:
                        try:
                            await asyncio.wait_for(
                                commit_event.wait(),
                                timeout=FINAL_TRANSCRIPT_TIMEOUT_SECONDS,
                            )
                        except asyncio.TimeoutError:
                            print(
                                "⚠️  Final transcript event timed out; closing session"
                            )

                except Exception as e:
                    print(f"⚠️  Error finalizing transcript: {e}")

            # Paste the whole recording in one go: the pieces Scribe committed
            # on its own while you were still talking, plus the final piece.
            self._paste_held_segments(session_to_cleanup, rules)

            if connection:
                try:
                    await connection.close()
                except Exception as e:
                    print(f"⚠️  Error closing connection: {e}")
                # A final piece that came in late (after the wait above timed
                # out) is still pasted instead of being thrown away.
                self._paste_held_segments(session_to_cleanup, rules)

            print("✅ Transcription complete!\n")
        except Exception as e:
            print(f"⚠️  Error during cleanup: {e}")
        finally:
            self._forget_session(session_to_cleanup)
            # Reset reference to this cleanup task
            if self.cleanup_task is asyncio.current_task():
                self.cleanup_task = None

    def _paste_held_segments(self, session_id: int, rules: TextRules):
        """Paste everything a live session has committed so far, as one text."""
        segments = self.live_segments.pop(session_id, [])
        if not segments:
            return
        if len(segments) > 1:
            print(f"🧩 Joining {len(segments)} pieces (session {session_id})")
        paste_task = asyncio.create_task(
            self._process_final_transcript(
                join_live_segments(segments), session_id, rules
            )
        )
        self.paste_tasks.add(paste_task)
        paste_task.add_done_callback(self.paste_tasks.discard)

    def _forget_session(self, session_id: int):
        """Drop a finished session's bookkeeping and hide the overlay if it is idle."""
        self.commit_events.pop(session_id, None)
        self.last_committed_text_by_session.pop(session_id, None)
        self.connect_tasks.pop(session_id, None)
        self.stopping_sessions.discard(session_id)
        self.registered_connection_sessions.discard(session_id)
        self.session_started_sessions.discard(session_id)
        self.batch_sessions.pop(session_id, None)
        self._pending_libraries.pop(session_id, None)
        self.live_segments.pop(session_id, None)
        self.audio_callback_counts.pop(session_id, None)
        self.audio_drop_counts.pop(session_id, None)
        self.sender_chunk_counts.pop(session_id, None)
        self.session_peak_audio.pop(session_id, None)
        self.session_rms_sum.pop(session_id, None)
        self.sender_first_send_at.pop(session_id, None)
        # Clear active session only if this cleanup belongs to the active one
        if self.active_session_id == session_id:
            self.active_session_id = None
            hide_overlay()
        elif not self.is_recording:
            hide_overlay()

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

    async def _transcribe_batch(self, pcm: bytes, session_id: int) -> Optional[str]:
        """Send one recording to the batch API. Returns None when it failed."""
        duration = len(pcm) / (SAMPLE_RATE * 2)
        timeout_seconds = int(max(BATCH_MIN_TIMEOUT_SECONDS, 10 + duration / 2))
        loop = asyncio.get_running_loop()
        keyterms = self.batch_sessions[session_id]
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

    async def _finish_batch_session(
        self,
        audio_queue: Optional[Queue],
        session_id: int,
        rules: TextRules,
        previous: Optional[asyncio.Task] = None,
    ):
        """Batch mode: send the whole recording in one request, then paste."""
        try:
            text: Optional[str] = ""
            try:
                chunks = []
                while audio_queue is not None:
                    try:
                        chunks.append(audio_queue.get_nowait())
                    except Empty:
                        break
                pcm = b"".join(chunks)
                if pcm:
                    samples = array.array("h")
                    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
                    if sys.byteorder != "little":
                        samples.byteswap()
                    peak = max(max(samples), -min(samples)) if samples else 0
                    print(
                        f"📤 Sending {len(pcm) / (SAMPLE_RATE * 2):.1f}s of audio to "
                        f"{self.profile['batch_model_id']} "
                        f"(session {session_id}, peak={peak})"
                    )
                    text = await self._transcribe_batch(pcm, session_id)
                else:
                    print(f"🧹 No audio captured (session {session_id})")
            finally:
                self._forget_session(session_id)

            # Longer recordings take longer to come back; keep the paste order.
            if previous is not None and not previous.done():
                await asyncio.wait({previous})

            if text is None:
                show_overlay_notice("轉錄失敗")
                print("❌ Nothing pasted: batch transcription failed\n")
                return
            if text:
                log_transcript_stage(session_id, "event.batch", text)
                await self._process_final_transcript(text, session_id, rules)
            else:
                print("🧹 Suppressed empty/no-speech transcript")
            print("✅ Transcription complete!\n")
        except Exception as e:
            print(f"⚠️  Error during batch transcription (session {session_id}): {e}")

    async def _process_final_transcript(
        self, text: str, session_id: int, rules: TextRules
    ):
        """Process final transcript: convert characters, clean artifacts, paste."""
        async with self.paste_lock:
            log_transcript_stage(session_id, "input.committed", text)

            # Protect full names from both OpenCC and blanket replacements.
            def normal(part: str) -> str:
                converted = self.chinese_converter.convert(part)
                if part == text:
                    log_transcript_stage(session_id, "after.opencc", converted)
                return self.apply_character_replacements(converted, rules.replacements)

            converted_text = rules.names.convert(text, normal)
            log_transcript_stage(
                session_id, "after.character_replacements", converted_text
            )

            # Step 2a: no em dashes (Scribe's "——" for pauses and restarts).
            dashless_text = remove_em_dashes(converted_text)
            if dashless_text != converted_text:
                print("➖ Removed em dashes")
            converted_text = dashless_text

            # Step 2b: English sentences get English punctuation, Chinese ones Chinese.
            normalized_text = normalize_mixed_punctuation(converted_text)
            if normalized_text != converted_text:
                print("🔣 Normalized mixed-language punctuation")
            converted_text = normalized_text
            log_transcript_stage(session_id, "after.punctuation", converted_text)

            # Step 3: Remove dictation cutoff artifacts.
            stripped_text = strip_trailing_final_punctuation(converted_text)
            if stripped_text != converted_text:
                print("🧹 Stripped trailing dictation cutoff marker")
            converted_text = stripped_text
            log_transcript_stage(session_id, "after.strip_trailing", converted_text)

            # A suppression replacement can intentionally remove the whole transcript.
            if not converted_text.strip():
                log_transcript_stage(session_id, "paste.skip_empty", converted_text)
                print("🧹 Suppressed empty/no-speech transcript")
                self.last_partial_text = ""
                return

            # Step 4: Paste (run in executor: paste_text sleeps while the
            # clipboard restore is pending, which would stall the event loop)
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, paste_text, converted_text)
            log_transcript_stage(session_id, "paste.output", converted_text)
            print(f"\n✅ Pasted: {converted_text}\n")
            self.last_partial_text = ""

    def audio_callback(self, in_data, frame_count, time_info, status):
        """Callback for audio stream - put chunks in queue"""
        # Capture session-bound references locally to prevent cross-session pollution.
        session_id = self.active_session_id
        queue_session_id = self.audio_queue_session_id
        queue = self.audio_queue
        if (
            self.is_recording
            and session_id is not None
            and queue is not None
            and queue_session_id == session_id
        ):
            callback_count = self.audio_callback_counts.get(session_id, 0) + 1
            self.audio_callback_counts[session_id] = callback_count
            if callback_count == 1 or callback_count % 20 == 0:
                print(
                    f"🎧 Audio callback active "
                    f"(session {session_id}, callbacks={callback_count})"
                )
            try:
                queue.put_nowait(in_data)
            except Full:
                # Keep newest audio if buffer is full
                self.audio_drop_counts[session_id] = (
                    self.audio_drop_counts.get(session_id, 0) + 1
                )
                try:
                    queue.get_nowait()
                except Empty:
                    pass
                try:
                    queue.put_nowait(in_data)
                except Full:
                    pass

        return (in_data, pyaudio.paContinue)

    def on_session_started(self, data, session_id):
        """Called when WebSocket session starts"""
        self.session_started_sessions.add(session_id)
        if session_id != self.active_session_id:
            return
        print(f"🔌 Connected to ElevenLabs {self.profile['label']}")

    def on_partial_transcript(self, data, session_id):
        """Called when partial transcript is received"""
        if session_id != self.active_session_id:
            return
        new_text = data.get("text", "").strip()

        if not new_text:
            return

        # Update internal state and show progress in console + live preview.
        # Preview goes through OpenCC + replacements so it reads 繁體, not
        # whatever variant Scribe happens to emit mid-stream.
        self.last_partial_text = new_text
        print(f"📝 Processing: {new_text}")
        try:
            held = self.live_segments.get(session_id)
            if held:
                new_text = join_live_segments([*held, new_text])
            def normal(part: str) -> str:
                converted = self.chinese_converter.convert(part)
                for source, target in self.character_replacement_items:
                    converted = converted.replace(source, target)
                return converted

            preview_text = self._names.convert(new_text, normal)
            preview_text = normalize_mixed_punctuation(remove_em_dashes(preview_text))
        except Exception:
            preview_text = new_text
        set_overlay_partial(preview_text)

    def on_committed_transcript(self, data, session_id):
        """Called when Scribe commits a piece of the transcript.

        Nothing is pasted here. Scribe Live commits on its own about every 35 s
        of a long recording; pasting those pieces right away put text into
        whatever app had focus mid-speech. Pieces are held and pasted together
        when the recording stops (see _cleanup_session).
        """
        try:
            if session_id not in self.commit_events:
                return

            final_text = data.get("text", "").strip()
            if not final_text:
                return

            log_transcript_stage(session_id, "event.committed", final_text)

            # Deduplicate rapid repeated committed events for the same segment.
            # Keep only near-identical repeats, allow same text later in long sessions.
            now = time.monotonic()
            last_committed = self.last_committed_text_by_session.get(session_id)
            if last_committed:
                last_text, last_time = last_committed
                if last_text == final_text and (now - last_time) < 1.5:
                    log_transcript_stage(session_id, "dedupe.skip", final_text)
                    return
            self.last_committed_text_by_session[session_id] = (final_text, now)

            segments = self.live_segments.setdefault(session_id, [])
            segments.append(final_text)
            if session_id not in self.stopping_sessions:
                print(
                    f"⏸️  Holding piece {len(segments)} until you stop "
                    f"(session {session_id})"
                )
        finally:
            # Wake the stop path only after the text is stored, so the final
            # piece is always part of the paste.
            commit_event = self.commit_events.get(session_id)
            if commit_event and event_loop:
                event_loop.call_soon_threadsafe(commit_event.set)

    def on_error(self, error, session_id):
        """Called when an error occurs"""
        if session_id != self.active_session_id:
            return
        print(f"❌ Error: {error}")

    def on_close(self, session_id):
        """Called when connection closes"""
        if session_id != self.active_session_id:
            return
        print("🔌 Connection closed")
        # If the server dropped us mid-recording (auth error, network loss),
        # abort the session instead of letting the sender spin on a dead socket.
        if self.is_recording and event_loop:
            print("⚠️  Connection lost while recording; stopping session")
            asyncio.run_coroutine_threadsafe(self.stop_recording(), event_loop)

    def cleanup(self):
        """Clean up resources"""
        if self.audio_stream:
            self.audio_stream.stop_stream()
            self.audio_stream.close()
        if self.audio_interface:
            self.audio_interface.terminate()


# Global app instance
app = None
right_shift_ptt_monitor = None
right_shift_ptt_enabled = True


class RightShiftPTTMonitor:
    """Global right-shift push-to-talk monitor."""

    def __init__(self):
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
        global app
        for _ in range(25):
            if self.right_shift_down or press_id != self.press_id:
                return
            if app and app.is_recording:
                await app.stop_recording()
                return
            await asyncio.sleep(0.02)

    def _handle_flags_changed(self, event):
        """Handle global modifier changes and detect right-shift hold/release."""
        global app, event_loop

        try:
            if event.keyCode() != kVK_RightShift:
                return

            # NSEvent exposes Shift as a combined modifier flag.
            # keyCode() above scopes this transition specifically to Right Shift.
            is_down = bool(event.modifierFlags() & NSEventModifierFlagShift)
            if is_down == self.right_shift_down:
                return

            self.right_shift_down = is_down

            if not app or not event_loop:
                return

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


# Global hotkey handler using QuickMacHotKey
# This automatically intercepts and blocks the hotkey from reaching other apps (like terminal)
_hotkey_press_count = 0


@quickHotKey(virtualKey=kVK_ANSI_D, modifierMask=mask(cmdKey, controlKey, optionKey))
def handle_hotkey():
    global app, event_loop, _hotkey_press_count
    _hotkey_press_count += 1
    is_rec = app.is_recording if app else False
    print(
        f"⌨️  Hotkey fired #{_hotkey_press_count} at {time.monotonic():.3f}s (is_recording={is_rec})"
    )
    if app and event_loop:
        if not app.is_recording:
            asyncio.run_coroutine_threadsafe(app.start_recording(), event_loop)
        else:
            asyncio.run_coroutine_threadsafe(app.stop_recording(), event_loop)


def toggle_live_preview():
    """Flip live preview on/off, save it, and show a short notice."""
    global live_preview_enabled
    live_preview_enabled = not live_preview_enabled
    settings = load_settings()
    settings["live_preview"] = live_preview_enabled
    save_settings(settings)
    state = "on" if live_preview_enabled else "off"
    print(f"👁️  Live preview {state}")
    play_sound(SOUND_START if live_preview_enabled else SOUND_STOP, 0.15)
    if status_overlay:
        status_overlay.show_notice(
            "即時預覽：開" if live_preview_enabled else "即時預覽：關"
        )


# Hyper (Cmd+Option+Control) + Shift + D: toggle live preview.
@quickHotKey(
    virtualKey=kVK_ANSI_D, modifierMask=mask(cmdKey, controlKey, optionKey, shiftKey)
)
def handle_preview_hotkey():
    try:
        toggle_live_preview()
    except Exception as e:
        print(f"⚠️  Live preview toggle error: {e}")


def toggle_transcribe_mode():
    """Switch between live and batch, save it, and show a short notice."""
    if not app:
        return
    app.mode = "batch" if app.mode == "live" else "live"
    settings = load_settings()
    settings["mode"] = app.mode
    save_settings(settings)
    print(f"🔀 Mode {app.mode} (applies to the next recording)")
    play_sound(SOUND_START if app.mode == "batch" else SOUND_STOP, 0.15)
    if status_overlay:
        status_overlay.show_notice(
            "模式：錄完再送（batch）" if app.mode == "batch" else "模式：即時（live）"
        )


# Hyper (Cmd+Option+Control) + Shift + M: switch live/batch mode.
@quickHotKey(
    virtualKey=kVK_ANSI_M, modifierMask=mask(cmdKey, controlKey, optionKey, shiftKey)
)
def handle_mode_hotkey():
    try:
        toggle_transcribe_mode()
    except Exception as e:
        print(f"⚠️  Mode toggle error: {e}")


class AppDelegate(NSObject):
    """Simple app delegate for NSApplication."""

    def applicationDidFinishLaunching_(self, notification):
        """Set up when app finishes launching."""
        global right_shift_ptt_monitor, right_shift_ptt_enabled, status_overlay

        status_overlay = StatusOverlay.alloc().init()

        if right_shift_ptt_enabled:
            right_shift_ptt_monitor = RightShiftPTTMonitor()
            right_shift_ptt_monitor.start()

        print("Hotkey monitor started. Press Cmd+Option+Control+D to toggle recording.")
        print(
            "Press Cmd+Option+Control+Shift+D to toggle live preview "
            f"(now {'on' if live_preview_enabled else 'off'})."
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
    global right_shift_ptt_enabled, right_shift_ptt_monitor, media_ducker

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
    right_shift_ptt_monitor = None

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
        if right_shift_ptt_monitor:
            right_shift_ptt_monitor.stop()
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
