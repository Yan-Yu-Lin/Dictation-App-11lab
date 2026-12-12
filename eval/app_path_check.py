"""Exercise the real Scribe connection and text pipeline on TTS clips (billable).

    uv run python eval/app_path_check.py v3
"""

import asyncio
import sys

from mode_check import make_app, one, tts

CLIPS = [
    "我待會要用 Claude Code 改一下這個腳本。",
    "omarchy 上面的 Hyprland 設定待會再改。",
    "帳號裡面的資料我才剛剛整理完，裡面還有一些東西。",
]


async def main():
    model = sys.argv[1] if len(sys.argv) > 1 else "v3"
    app = make_app("live", model)
    for ref in CLIPS:
        text, elapsed = await one(app, tts(ref))
        print(f"原句: {ref}\n貼上: {text} ({elapsed:.2f}s)")


if __name__ == "__main__":
    asyncio.run(main())
