"""Scribe vocabulary rules shared by the Mac app and the SSH sync job."""

from dataclasses import dataclass
import json
import re

import opencc

_TO_SIMPLIFIED = opencc.OpenCC("t2s")
_INVALID_TEXT = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff]")

LIVE_MAX_KEYTERMS = 100
LIVE_MAX_KEYTERM_CHARS_TOTAL = 1000
BATCH_MAX_KEYTERMS = 1000
BATCH_MAX_KEYTERM_CHARS = 50
BATCH_MAX_KEYTERM_WORDS = 5
LIBRARY_MAX_TERMS = 10_000
LIBRARY_MAX_CHARS = 50
LIBRARY_MAX_BYTES = 2_000_000


def _terms(loaded: object) -> list[str]:
    if not isinstance(loaded, list) or not all(isinstance(t, str) for t in loaded):
        raise ValueError("expected a JSON list of strings")
    result = []
    for term in loaded:
        term = term.strip()
        if _INVALID_TEXT.search(term):
            raise ValueError("invalid character in vocabulary")
        if term:
            result.append(term)
    return result


def _prompt(term: str) -> str:
    return term if term.isascii() else _TO_SIMPLIFIED.convert(term)


def parse_keyterms(content: str) -> dict[str, list[str]]:
    """Select in file order; skip non-fitting terms independently in each mode."""
    live: list[str] = []
    batch: list[str] = []
    live_chars = 0
    for term in dict.fromkeys(map(_prompt, _terms(json.loads(content)))):
        if (
            len(live) < LIVE_MAX_KEYTERMS
            and live_chars + len(term) <= LIVE_MAX_KEYTERM_CHARS_TOTAL
        ):
            live.append(term)
            live_chars += len(term)
        if (
            len(batch) < BATCH_MAX_KEYTERMS
            and len(term) <= BATCH_MAX_KEYTERM_CHARS
            and len(term.split()) <= BATCH_MAX_KEYTERM_WORDS
        ):
            batch.append(term)
    return {"live": live, "batch": batch}


@dataclass(frozen=True)
class Library:
    prompts: list[str]
    spellings: dict[str, str]


def parse_library(content: str) -> Library:
    """A plain list contains general terms only; named entries also control spelling."""
    data = json.loads(content)
    if isinstance(data, dict):
        if set(data) != {"terms", "names"}:
            raise ValueError("library must contain terms and names lists")
        names = _terms(data["names"])
        general = _terms(data["terms"])
    else:
        names = []
        general = _terms(data)

    spellings: dict[str, str] = {}
    for original in names:
        if not 2 <= len(original) <= LIBRARY_MAX_CHARS:
            raise ValueError("use full names of 2–50 characters")
        prompt = _prompt(original)
        if spellings.setdefault(prompt, original) != original:
            # An ambiguous full name must also block matches on shorter prefixes.
            spellings[prompt] = ""
    unique = dict.fromkeys(map(_prompt, general))
    unique.update(dict.fromkeys(spellings))
    terms = list(unique)
    if len(terms) > LIBRARY_MAX_TERMS:
        raise ValueError(f"library exceeds {LIBRARY_MAX_TERMS} terms")
    size = 0
    for index, term in enumerate(terms, 1):
        if len(term) > LIBRARY_MAX_CHARS:
            raise ValueError(f"library term #{index} exceeds {LIBRARY_MAX_CHARS} characters")
        size += len(term.encode("utf-8"))
    if size > LIBRARY_MAX_BYTES:
        raise ValueError("library exceeds 2 MB of UTF-8 text")
    return Library(terms, spellings)
