"""Offline tests: .venv/bin/python3 eval/vocabulary_check.py"""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

# mode_check disables hotkey registration, sound effects and real pastes.
from mode_check import dictation as app, make_app
from elevenlabs.realtime import scribe
import settings
from name_spelling import NameSpellings
from vocabulary import parse_keyterms, parse_library


class VocabularyTests(unittest.TestCase):
    def test_capacity_and_order(self):
        terms = [f"词{i:04}" for i in range(1001)]
        selected = parse_keyterms(json.dumps(["", " 詞0000 ", *terms]))
        self.assertEqual(selected["live"], terms[:100])
        self.assertEqual(selected["batch"], terms[:1000])
        selected = parse_keyterms(json.dumps(["字" * 999, "ab", "中", "d"]))
        self.assertEqual(selected["live"], ["字" * 999, "中"])
        selected = parse_keyterms(json.dumps(["a" * 51, "a" * 50, "a b c d e f", "a b c d e"]))
        self.assertEqual(selected["batch"], ["a" * 50, "a b c d e"])

    def test_spellings(self):
        lib = parse_library(json.dumps({"terms": ["資料庫", "API"],
                                        "names": ["葉小", "葉小雲", "王髮", "王發"]}))
        self.assertEqual(lib.prompts, ["资料库", "API", "叶小", "叶小云", "王发"])
        names = NameSpellings(lib.spellings)
        self.assertEqual(names.convert("叶小云和叶小，王发，叶晓云", str.upper),
                         "葉小雲和葉小，王发，叶晓云")

    def test_library_limits(self):
        terms = [str(i).zfill(50) for i in range(10_000)]
        self.assertEqual(parse_library(json.dumps(terms)).prompts, terms)
        for invalid in ([*terms, "extra"], ["字" * 51], [1], {}, ["\ud800"]):
            with self.assertRaises(ValueError):
                parse_library(json.dumps(invalid))


class FirstChunkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = root / "keyterm_library.json"
        self.library.write_text('[" 原詞 ", "原詞"]')
        self.enterContext(patch.object(settings, "LIBRARY_PATH", self.library))
        self.enterContext(patch.object(app.pyaudio, "PyAudio", Mock()))
        self.enterContext(patch.object(app.DictationApp, "_ensure_audio_stream", lambda _: None))
        self.enterContext(patch.object(app, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.001))
        self.enterContext(patch.dict(os.environ, ELEVENLABS_API_KEY="offline"))
        self.connect = self.enterContext(patch.object(scribe, "websocket_connect", AsyncMock()))
        self.enterContext(patch.object(app.RealtimeConnection, "_start_message_handler", AsyncMock()))

    async def capture(self, client, *, flush=False):
        ws = self.connect.return_value = AsyncMock()
        await client.start_recording()
        client.audio_queue.put(b"aa")
        if not flush:
            await asyncio.sleep(0)  # send first chunk before stop
        client.audio_queue.put(b"bb")
        await client.stop_recording()
        await client.cleanup_task
        frames = [json.loads(c.args[0]) for c in ws.send.await_args_list]
        self.assertEqual([f["audio_base_64"] for f in frames], ["YWE=", "YmI=", ""])
        self.assertNotIn("keyterm_library", frames[1])
        self.assertNotIn("keyterm_library", frames[2])
        return frames[0]

    async def test_hot_reload_and_stop_before_sender_runs(self):
        client = make_app("live", "v3")
        first = await self.capture(client)
        self.assertEqual(first["keyterm_library"], ["原词"])
        self.library.write_text('["新詞"]')
        first = await self.capture(client, flush=True)
        self.assertEqual(first["keyterm_library"], ["新词"])
        self.library.write_text('[')
        self.assertEqual((await self.capture(client))["keyterm_library"], ["新词"])
        self.library.write_text('[]')
        self.assertNotIn("keyterm_library", await self.capture(client))

    async def test_v2_and_batch_never_get_a_library(self):
        self.assertNotIn("keyterm_library", await self.capture(make_app("live", "v2")))
        client = make_app("batch", "v3")
        convert = client.elevenlabs.speech_to_text.convert = Mock(return_value=Mock(text=""))
        await client.start_recording()
        assert client.audio_queue is not None
        client.audio_queue.put(b"aa")
        await client.stop_recording()
        assert client.batch_tail is not None
        await client.batch_tail
        self.assertNotIn("keyterm_library", convert.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
