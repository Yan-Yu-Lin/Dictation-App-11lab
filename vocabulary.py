"""Scribe vocabulary rules shared by the Mac app and the SSH sync job."""

import json

LIVE_MAX_KEYTERMS = 100
LIVE_MAX_KEYTERM_CHARS_TOTAL = 1000
BATCH_MAX_KEYTERMS = 1000
BATCH_MAX_KEYTERM_CHARS = 50
BATCH_MAX_KEYTERM_WORDS = 5
LIBRARY_MAX_TERMS = 10_000
LIBRARY_MAX_CHARS = 50
LIBRARY_MAX_BYTES = 2_000_000


def _unique_terms(content: str) -> list[str]:
    loaded = json.loads(content)
    if not isinstance(loaded, list) or not all(isinstance(t, str) for t in loaded):
        raise ValueError("expected a JSON list of strings")
    # JSON can decode lone surrogate escapes, which cannot travel over UTF-8.
    for term in loaded:
        term.encode("utf-8")
    terms = dict.fromkeys(term.strip() for term in loaded)
    terms.pop("", None)
    return list(terms)


def parse_keyterms(content: str) -> dict[str, list[str]]:
    """Select in file order; skip non-fitting terms independently in each mode."""
    live: list[str] = []
    batch: list[str] = []
    live_chars = 0
    for term in _unique_terms(content):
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


def parse_library(content: str) -> list[str]:
    """Reject an invalid edit as a whole rather than silently truncate the library."""
    terms = _unique_terms(content)
    if len(terms) > LIBRARY_MAX_TERMS:
        raise ValueError(f"library exceeds {LIBRARY_MAX_TERMS} terms")
    size = 0
    for index, term in enumerate(terms, 1):
        if len(term) > LIBRARY_MAX_CHARS:
            raise ValueError(f"library term #{index} exceeds {LIBRARY_MAX_CHARS} characters")
        size += len(term.encode("utf-8"))
    if size > LIBRARY_MAX_BYTES:
        raise ValueError("library exceeds 2 MB of UTF-8 text")
    return terms
