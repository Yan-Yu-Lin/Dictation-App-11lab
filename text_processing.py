"""Text conversion shared by the preview and final paste; no macOS dependencies."""

import os
import re
from typing import NamedTuple

import opencc

from name_spelling import NameSpellings

TRANSCRIPT_DEBUG_LOG = os.getenv("DICTATION_TRANSCRIPT_DEBUG", "1") != "0"
TRAILING_STRIP_CHARS = "。"
TRAILING_CUTOFF_DASH_CHARS = "-–—"
DICTATION_ELLIPSIS_ARTIFACT_RE = re.compile(r"[.．]{2,}|…+")

type ReplacementItems = list[tuple[str, str]]


class TextRules(NamedTuple):
    replacements: ReplacementItems
    names: NameSpellings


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


class TextProcessor:
    def __init__(self, config: str):
        self.converter = opencc.OpenCC(config)

    def render(self, text: str, rules: TextRules, session_id: int | None = None) -> str:
        """Preview keeps the tail; final results log each pass and trim artifacts."""
        def normal(part: str) -> str:
            converted = self.converter.convert(part)
            if session_id is None:
                for source, target in rules.replacements:
                    converted = converted.replace(source, target)
                return converted
            if part == text:
                log_transcript_stage(session_id, "after.opencc", converted)
            return apply_character_replacements(converted, rules.replacements)

        converted_text = rules.names.convert(text, normal)
        if session_id is None:
            return normalize_mixed_punctuation(remove_em_dashes(converted_text))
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
        return converted_text
