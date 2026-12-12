#!/usr/bin/env python3
"""
Dictation app using ElevenLabs Scribe.
Press hotkey to start/stop recording, text is pasted when you finish speaking.

Two ways to transcribe, picked with --mode or Hyper+Shift+M:
  live  : audio is streamed over a WebSocket while you speak (Scribe Live).
  batch : audio is kept in memory and sent in one request when you stop.
"""

import argparse

from settings import MODEL_PROFILES, MODES


def main():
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

    # --help and imports must not touch AppKit, global hotkeys or the mic.
    from desktop import start_app

    start_app(
        chinese=args.chinese,
        enable_right_shift_ptt=not args.disable_right_shift_ptt,
        model=args.model,
        mode=args.mode,
        duck_media=not args.no_duck,
        microphone=args.mic,
    )


if __name__ == "__main__":
    main()
