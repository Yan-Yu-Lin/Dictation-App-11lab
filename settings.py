"""Persistent preferences and hot-reloaded inputs for a single recording."""

import hashlib
import json
import os
from typing import NamedTuple, Optional

from name_spelling import NameSpellings
from text_processing import TextRules
from vocabulary import parse_keyterms, parse_library

MODES = ("live", "batch")
CHARACTER_REPLACEMENTS_PATH = os.path.join(
    os.path.dirname(__file__), "character_replacements.json"
)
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

# Live preview on/off and live/batch mode. Shared by v2 and v3 and kept across restarts.
SETTINGS_PATH = os.path.expanduser(
    "~/Library/Application Support/Dictation-App-11lab/settings.json"
)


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


def _digest(content: Optional[str]) -> Optional[str]:
    """Short fingerprint of a vocabulary file, so history can compare versions."""
    if content is None:
        return None
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


class RecordingOptions(NamedTuple):
    mode: str
    keyterms: list[str]
    library: list[str]
    rules: TextRules
    vocab: Optional[dict[str, Optional[str]]] = None


class RecordingSettings:
    """Cache the last valid files; replace lists, never mutate earlier snapshots."""

    def __init__(self, profile: dict, chinese: str):
        self.profile = profile
        self.chinese_variant = chinese
        self._replacement_source: Optional[str] = None
        self.character_replacement_items = list(DEFAULT_CHARACTER_REPLACEMENTS.items())
        self._keyterms_source: Optional[str] = None
        self._keyterms_by_mode: dict[str, list[str]] = {"live": [], "batch": []}
        self._library_source: Optional[str] = None
        self._library: list[str] = []
        self._names = NameSpellings({})

    def snapshot(self, mode: str) -> RecordingOptions:
        self._load_character_replacements()
        terms = self._load_keyterms(mode)
        if self.profile["model_id"] == "scribe_v3_live":
            self._load_library()
        vocab = {
            "keyterms": _digest(self._keyterms_source),
            "library": _digest(self._library_source),
            "replacements": _digest(self._replacement_source),
        }
        return RecordingOptions(
            mode, terms, self._library,
            TextRules(self.character_replacement_items, self._names), vocab,
        )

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
