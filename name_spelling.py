"""Exact, longest-first name matching before general Chinese conversion."""

from collections.abc import Callable


class NameSpellings:
    def __init__(self, spellings: dict[str, str]):
        # Preserve a name that arrived already in Traditional, too. An empty
        # spelling marks a collision: leave that entire span to normal conversion.
        self._lookup = dict(spellings)
        for original in spellings.values():
            if original:
                self._lookup.setdefault(original, original)
        self._lengths = sorted({len(k) for k in self._lookup}, reverse=True)

    def convert(self, text: str, normal: Callable[[str], str]) -> str:
        if not self._lookup:
            return normal(text)
        parts = []
        start = pos = 0
        while pos < len(text):
            for length in self._lengths:
                if pos + length > len(text):
                    continue
                name = self._lookup.get(text[pos:pos + length])
                if name is None:
                    continue
                if name:
                    if start < pos:
                        parts.append(normal(text[start:pos]))
                    parts.append(name)
                    start = pos + length
                pos += length
                break
            else:
                pos += 1
        if not parts:
            return normal(text)
        if start < len(text):
            parts.append(normal(text[start:]))
        return "".join(parts)
