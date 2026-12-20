# Dictation App - ElevenLabs Scribe for macOS

> **⚠️ macOS Only**: This app is designed and tested exclusively for macOS. It uses macOS-specific APIs (QuickMacHotKey, NSApplication, PyObjC) and will not work on Windows or Linux.

Dictate with Scribe v3 Live or batch, with v2 available as a fallback.

## Features

- **Global hotkey control**: Press Cmd+Option+Control+D to start/stop recording (works anywhere)
- **Push-to-talk**: Hold **Right Shift** to record, release to stop
- **Hotkey interception**: The hotkey is consumed by the app and won't reach other applications (no terminal escape sequences)
- **Floating status indicator**: Small on-screen dot shows recording (red) / finalizing (orange) state
- **Live preview**: The dot expands into a capsule showing partial transcripts as you speak (wraps up to 4 lines), already converted to Traditional Chinese
- **Auto-paste**: Transcribed text is automatically pasted at your cursor position
- **Model-native punctuation**: Scribe returns punctuated transcripts directly
- **Sound feedback**: Audio cues when recording starts/stops
- **Clipboard preservation**: Your clipboard contents are restored after pasting

## How It Works

1. Press **Cmd+Option+Control+D** (or your configured Hyper Key + D) to start recording
2. Speak naturally - you'll see partial transcripts in the console
3. Press **Cmd+Option+Control+D** again to stop recording
4. The final transcript is automatically pasted at your cursor position

## Installation

### Prerequisites

- **macOS** (required for QuickMacHotKey and NSApplication integration)
- **Python 3.13+** (managed by uv)
- **ElevenLabs API key** ([get it here](https://elevenlabs.io/app/settings/api-keys))
- **PortAudio** for PyAudio:
  ```bash
  brew install portaudio
  ```

### System Permissions Required

Your terminal app (e.g., Ghostty, iTerm2, Terminal.app) needs the following permissions:

1. **Microphone** - to record your voice
   - Path: System Settings > Privacy & Security > Microphone

2. **Input Monitoring** - to detect the global hotkey
   - Path: System Settings > Privacy & Security > Input Monitoring

3. **Accessibility** - to type/paste text into other applications
   - Path: System Settings > Privacy & Security > Accessibility

macOS will prompt you for these permissions when you first run the app.

### Setup

1. Clone or download this project

2. Install dependencies using uv:
   ```bash
   uv sync
   ```

3. Create a `.env` file with your API key:
   ```bash
   cp .env.example .env
   # Edit .env and add your ELEVENLABS_API_KEY
   ```

## Usage

Run the dictation app:

```bash
uv run dictation.py
```

Disable Right Shift push-to-talk if needed:

```bash
uv run dictation.py --disable-right-shift-ptt
```

Or activate the virtual environment first:

```bash
source .venv/bin/activate
python dictation.py
```

### Live vs batch mode

- **live** (default): audio is streamed to Scribe Live (`scribe_v3_live`) while you speak. Text comes back about 0.2 s after you stop, and the live preview works.
  Nothing is pasted until you stop. On a long recording Scribe Live commits text on its own about every 35 s; those pieces are held and pasted together as one text when you stop. A piece that Scribe cut mid-sentence can leave a stray 「。」 at the cut point; batch mode has no cut points.
- **batch**: the recording stays in memory and is sent in one request (`scribe_v3`) when you stop. No live preview; text comes back about 0.5–1.5 s after you stop (longer recordings take longer). If the request fails it is retried once; if it still fails nothing is pasted and the dot shows 「轉錄失敗」.

Switch with **Cmd+Option+Control+Shift+M** (Hyper+Shift+M). The choice is saved and used on the next start. `--mode live` / `--mode batch` forces a mode for one run:

```bash
uv run dictation.py --mode batch
```

With Scribe v3, edit `keyterms.json` (a JSON list of strings) and save. Both modes pick up changes at the start of the next recording, without a restart. If the file is missing or invalid, the last valid list stays in use. Save `[]` to clear it.

Put important terms first. After trimming whitespace and removing blanks and duplicates, each mode takes the terms that fit in file order, skipping those that don't:

- **Live**: up to 100 terms and 1,000 characters total.
- **Batch**: up to 1,000 terms, each at most 50 characters and 5 words.

These are the [Scribe keyterm prompting limits](https://elevenlabs.io/docs/eleven-api/guides/how-to/speech-to-text/batch/keyterm-prompting). Extra terms do not go into a separate keyterm library.

Both modes use the same OpenCC conversion, replacements and clean-up. Compare them on the same audio without a microphone:

```bash
uv run python eval/mode_check.py                # TTS sentences
uv run python eval/mode_check.py --wav my.m4a   # your own recording
uv run python eval/mode_check.py --long         # ~100 s live recording: one paste, at stop
```

### Personal vocabulary and phone sync

For **Scribe v3 Live** only, create `keyterm_library.json` next to `keyterms.json`. Keep full names in their preferred Traditional spelling:

```json
{"terms": ["PyObjC", "CoreAudio"], "names": ["葉小雲", "沈于安"]}
```

Both files send Chinese prompts in Simplified Chinese. In Traditional output, a complete name match uses the spelling under `names` on both Mac and phone. If two names simplify to the same string, normal conversion applies instead. There is no fuzzy correction. A plain array is for general terms without spelling overrides.

The library allows 10,000 distinct prompts, 50 characters per term and 2 MB of UTF-8 text total. Each Live recording sends the library (including the names) to ElevenLabs with the first audio chunk. It is not a local-only dictionary. A session using both features incurs the keyterm surcharge once. Save `[]` to disable it. The file stays out of Git.

On Arthur's Mac, edit these two files only on the Mac. The optional LaunchAgent `dev.arthurlin.dictation.sync-vocabulary` sends the validated lists to the `arthur-pixel` gateway profile over SSH (`jason-ts`) on save. It checks for unsent changes again every five minutes. No audio, credentials or character replacements are synced. Missing or invalid files block publication, leaving the last good snapshot on the phone gateway.

```bash
.venv/bin/python3 sync_vocabulary.py --install  # install or refresh the LaunchAgent
.venv/bin/python3 sync_vocabulary.py --force    # resend even if the local digest matches
```

The gateway must map `vocabulary_files.arthur-pixel` to `/srv/dictate-gw/vocabulary/arthur-pixel.json`. Its parent directory must be writable by `jason` with group `dictate-gw` and mode `2750` so new snapshots are readable by the service.

### Vocabulary usage report

Each paste is appended to `~/Library/Application Support/Dictation-App-11lab/history/YYYY-MM.jsonl` (raw Scribe text, pasted text, mode, model, vocabulary file digests, frontmost app). The files stay on this Mac with mode `0600` and months older than 180 days are removed at startup. Set `"history": false` in `settings.json` or `DICTATION_HISTORY=0` to stop recording. A failed write never blocks the paste.

`vocab_stats.py` reads that history, the phone gateway history on jason and your Claude Code messages, then prints suggestions. It never edits the vocabulary files.

```bash
uv run vocab_stats.py                  # Markdown report: ranking, demote/promote, misheard, new candidates
uv run vocab_stats.py --term cmux      # one term: counts, weeks, examples
uv run vocab_stats.py --import-logs    # one-off import of ~/Library/Logs/Dictation-App-11lab
uv run vocab_stats.py --no-phone --no-claude --days 30 --out report.md
```

Known mishearings are counted from two places: a `character_replacements.json` rule whose value is a vocabulary term, and the optional count-only `keyterm_aliases.json` (`{"cmux": ["C marks", "CMOX"]}`). Design notes: `VOCAB_STATS_DESIGN.md`.

### Quieting music while you dictate

While a recording is running, the app quiets whatever the Mac is playing (see `media_duck.py`):

- **Speakers**: the output volume fades to silence in about 0.8 s, then the "now playing" app (Music, a browser tab, ...) is paused. When you stop, playback resumes and the volume fades back in over about 1.5 s.
- **Headphones** (Bluetooth, or the headphone jack): the microphone cannot hear them, so the volume only drops to half and nothing is paused.
- **Bluetooth headphones whose own microphone is recording** (only with `--mic system`, or with the lid closed): using that microphone drops the headphones into low-quality call sound, so playback is paused right away and the volume is left alone. Playback resumes once the headphones are back in music quality (at most 4 s after you stop).
- Nothing happens when the output is muted, nothing is playing, or the recording is shorter than 0.15 s.
- If you change the volume yourself during a recording, your volume is kept.

Pause/resume needs `brew install media-control`; without it only the volume is changed. Only the app macOS reports as "now playing" is paused; anything else that is playing just becomes silent for the length of the recording. Turn the whole feature off with `--no-duck`.

Try it without recording anything:

```bash
uv run python media_duck.py --status                 # read-only: what would happen now
uv run python media_duck.py --test                   # quiet for 3 s, then restore
uv run python media_duck.py --test --as speakers     # try the speaker behaviour on headphones
```

### Which microphone is used

The app records with the **MacBook's own microphone**, whatever the system's default input is, and it does not change that system setting. This way AirPods and other Bluetooth headphones stay in music quality while you dictate (macOS switches them to call quality as soon as any app records from their microphone).

- Lid closed (the built-in microphone is off then): the system's default input is used instead.
- `--mic system`: always follow the system's default input.

The microphone in use is printed in the log at the first recording (`🎤 Microphone: ...`).

### Controls

- **Cmd+Option+Control+D**: Toggle recording on/off (also works as Hyper Key + D if you have it configured)
- **Cmd+Option+Control+Shift+D**: Toggle live preview
- **Cmd+Option+Control+Shift+M**: Switch live/batch mode
- **Right Shift (hold)**: Push-to-talk start while held, stop on release
- **Ctrl+C**: Exit the application

### Sound Feedback

- **Pop sound** (Pop.aiff): Recording started
- **Tink sound** (Tink.aiff): Recording stopped

### Tips

- **Speak clearly** for best accuracy
- **Use in any text field**: The app pastes wherever your cursor is focused
- **Wait for finalization**: Let the recording stop fully before editing
- **Check your mic**: Make sure your microphone is working and has permissions

## Configuration

### Hotkey Customization

The app uses Cmd+Option+Control+D by default. To change it, edit the `@quickHotKey` decorator in `hotkeys.py`:

```python
@quickHotKey(
    virtualKey=kVK_ANSI_D,  # Change this to another key code
    modifierMask=mask(cmdKey, controlKey, optionKey)  # Customize modifiers
)
```

Available virtual key codes are defined in `quickmachotkey.constants`. Common examples:
- `kVK_ANSI_D` - D key
- `kVK_ANSI_R` - R key
- `kVK_F1` through `kVK_F12` - Function keys

For a complete list, see the [QuickMacHotKey documentation](https://github.com/vmdhhh/QuickMacHotKey).

### Hyper Key Support

If you've configured a Hyper Key (Caps Lock remapped to Cmd+Option+Control+Shift), the app works perfectly with "Hyper + D". See `HYPER_KEY_CHANGES.md` for implementation details.

## Troubleshooting

### PyAudio installation fails

**macOS**:
```bash
brew install portaudio
uv sync
```

### Hotkey not working

1. Check that your terminal app has **Input Monitoring** permissions
2. Make sure no other app is using the same hotkey combination
3. Try restarting the terminal app after granting permissions

### Text not being pasted

1. Check that your terminal app has **Accessibility** permissions
2. Verify the cursor is focused in a text field

### No audio is being recorded

1. Check **Microphone** permissions for your terminal app
2. Verify your microphone is working with another app
3. Check the console for audio-related error messages

### API key errors

- Make sure `.env` file exists and contains `ELEVENLABS_API_KEY=your_key_here`
- Get your API key from: https://elevenlabs.io/app/settings/api-keys
- Check your ElevenLabs account has available quota

### Transcription is slow or laggy

- Check your internet connection
- Scribe v2 Realtime requires a stable connection
- Lower audio quality environments may need longer processing


### Terminal shows escape sequences when pressing hotkey

If you see characters like `[8706;7u` in your terminal when pressing the hotkey, it means you're on an older version. Update to the latest version which uses QuickMacHotKey to properly intercept and consume the hotkey.

## How It Works (Technical Details)

1. Records audio while you speak
2. Streams audio to ElevenLabs in real-time via WebSocket
3. Receives partial transcripts (shown in console)
4. When you stop recording, commits the final transcript
5. Pastes the text using clipboard (Cmd+V)
6. Restores your previous clipboard contents

### Session Management

Starting a recording takes a snapshot of the mode, vocabulary and spelling rules. You can start the next recording while the previous one finishes; results are pasted in recording order, even across mode switches.

### Offline checks

Run `uv run python -m unittest discover -s tests -p test_recording.py` without a microphone, hotkey registration or API calls. The real Scribe comparisons in `eval/mode_check.py` use your API quota.

## Architecture

- **Hotkey interception**: QuickMacHotKey for global hotkey detection and consumption
- **Audio capture**: PyAudio for real-time microphone recording (16kHz PCM)
- **Transcription**: Scribe Live over WebSocket or one batch upload on stop
- **Punctuation**: Scribe output with local mixed-language cleanup
- **Text insertion**: Clipboard paste via `pyperclip` + `pynput` (Cmd+V simulation)
- **Async I/O**: `asyncio` for concurrent audio streaming and transcription
- **Event loop**: NSApplication event loop with asyncio running in separate thread

## Pricing

Scribe v2 Realtime costs approximately $0.39-$0.63 per hour of audio transcribed, depending on your ElevenLabs plan. See [pricing details](https://elevenlabs.io/pricing).

## Known Limitations

- **macOS only**: Uses macOS-specific APIs (QuickMacHotKey, NSApplication, PyObjC)
- **Terminal permissions**: The terminal app running the script needs Microphone, Input Monitoring, and Accessibility permissions
- **Single language per session**: Language is auto-detected but doesn't change mid-session

## Credits

Built with:
- [ElevenLabs Scribe v2 Realtime](https://elevenlabs.io/docs/api-reference/speech-to-text)
- [QuickMacHotKey](https://github.com/vmdhhh/QuickMacHotKey) - Global hotkey interception
- PyAudio - Audio recording
- pynput - Keyboard control
- pyperclip - Clipboard management

## License

MIT
