"""Offline recording behavior. No AppKit, microphone, clipboard or network."""

import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from elevenlabs.realtime import scribe
from elevenlabs.realtime.connection import RealtimeConnection

from app import DictationApp
from name_spelling import NameSpellings
import settings
import transcription
from usage_log import UsageLog
import usage_log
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


class RecordingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = root / "keyterm_library.json"
        self.library.write_text('[" 原詞 ", "原詞"]')
        self.prompts = root / "keyterms.json"
        self.prompts.write_text('["First"]')
        self.replacements = root / "character_replacements.json"
        self.replacements.write_text('{"test":"first"}')
        self.enterContext(patch.object(settings, "KEYTERMS_PATH", self.prompts))
        self.enterContext(patch.object(settings, "LIBRARY_PATH", self.library))
        self.enterContext(patch.object(settings, "CHARACTER_REPLACEMENTS_PATH", self.replacements))
        self.enterContext(patch.object(transcription, "FINAL_TRANSCRIPT_TIMEOUT_SECONDS", 0.01))
        self.enterContext(patch.dict(os.environ, ELEVENLABS_API_KEY="offline"))
        self.connect = self.enterContext(patch.object(scribe, "websocket_connect", AsyncMock()))
        self.enterContext(patch.object(RealtimeConnection, "_start_message_handler", AsyncMock()))
        self.pasted = []

    def make_app(self, mode="live", model="v3"):
        return DictationApp(
            model=model, mode=mode, chinese="tw", audio=Mock(), feedback=Mock(),
            paste=self.pasted.append, scribe=transcription.Scribe(settings.MODEL_PROFILES[model]),
        )

    async def capture(self, client, *, flush=False):
        ws = self.connect.return_value = AsyncMock()
        await client.start_recording()
        assert client.active is not None
        client.active.capture(b"aa")
        if not flush:
            await asyncio.sleep(0)  # send first chunk before stop
        client.active.capture(b"bb")
        await client.stop_recording()
        assert client.tail is not None
        await client.tail
        frames = [json.loads(c.args[0]) for c in ws.send.await_args_list]
        self.assertEqual([f["audio_base_64"] for f in frames], ["YWE=", "YmI=", ""])
        self.assertNotIn("keyterm_library", frames[1])
        self.assertNotIn("keyterm_library", frames[2])
        return frames[0]

    async def test_hot_reload_and_stop_before_sender_runs(self):
        client = self.make_app("live", "v3")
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
        self.assertNotIn("keyterm_library", await self.capture(self.make_app("live", "v2")))
        client = self.make_app("batch", "v3")
        convert = client.scribe.client.speech_to_text.convert = Mock(return_value=Mock(text=""))
        await client.start_recording()
        assert client.active is not None
        client.active.capture(b"aa")
        await client.stop_recording()
        assert client.tail is not None
        await client.tail
        self.assertNotIn("keyterm_library", convert.call_args.kwargs)


    async def test_stop_during_handshake_then_record_again(self):
        client = self.make_app()
        started, release = asyncio.Event(), asyncio.Event()
        delayed = AsyncMock()
        second = AsyncMock()

        async def connect(url, **kwargs):
            if started.is_set():
                return second
            started.set()
            await release.wait()
            return delayed

        self.connect.side_effect = connect
        opening = asyncio.create_task(client.start_recording())
        await asyncio.wait_for(started.wait(), 1)
        old = client.active
        old.capture(b"aa")
        await client.stop_recording()
        self.library.write_text('["new"]')
        await client.start_recording()
        current = client.active
        release.set()
        await opening
        await client.tail
        self.assertIs(client.active, current)
        current.capture(b"bb")
        await client.stop_recording()
        await client.tail
        for ws, prompt, audio in [(delayed, "原词", "YWE="), (second, "new", "YmI=")]:
            frames = [json.loads(call.args[0]) for call in ws.send.await_args_list]
            self.assertEqual([f["audio_base_64"] for f in frames], [audio, ""])
            self.assertEqual(frames[0]["keyterm_library"], [prompt])

    async def test_batch_finishes_out_of_order_without_swapping_rules(self):
        client = self.make_app("batch")
        first, second = asyncio.Event(), asyncio.Event()

        async def transcribe(session):
            if session.id == 1:
                await first.wait()
            else:
                second.set()
            return "test"

        client.scribe.transcribe_batch = transcribe
        await client.start_recording()
        self.replacements.write_text('{"test":"second"}')
        await client.stop_recording()
        await client.start_recording()
        client.mode = "live"
        await client.stop_recording()
        await asyncio.wait_for(second.wait(), 1)
        self.assertEqual(self.pasted, [])
        first.set()
        await client.tail
        self.assertEqual(self.pasted, ["first", "second"])

    async def test_held_commits_and_duplicate_final(self):
        client = self.make_app()
        await client.start_recording()
        session = client.active
        session.accept_commit({"text": "我想要——"})
        client.on_partial_transcript({"text": "回家"}, session)
        client.feedback.partial.assert_called_once_with("我想要回家")
        self.assertEqual(self.pasted, [])

        async def send(raw):
            if json.loads(raw)["commit"]:
                for _ in range(2):
                    session.accept_commit({"text": "回家。"})

        self.connect.return_value.send.side_effect = send
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.pasted, ["我想要回家"])

    async def test_live_failure_releases_capture_and_next_recording_works(self):
        client = self.make_app()
        self.connect.side_effect = OSError("offline")
        await client.start_recording()
        self.assertFalse(client.is_recording)
        client.audio.stop.assert_called_once()
        client.feedback.abort.assert_called_once()
        self.connect.side_effect = None
        first = await self.capture(client)
        self.assertEqual(first["audio_base_64"], "YWE=")

    async def test_empty_commit_and_name_aware_paste(self):
        self.library.write_text('{"terms":[], "names":["葉小臺"]}')
        client = self.make_app("batch")
        client.scribe.client.speech_to_text.convert = Mock(return_value=Mock(text="叶小台说test。"))
        await client.start_recording()
        client.active.capture(b"aa")
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.pasted, ["葉小臺說first"])
        await client.start_recording()
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.pasted, ["葉小臺說first"])


class HistoryTests(RecordingTests):
    def make_app(self, mode="live", model="v3", target=lambda: "com.example.app"):
        self.history = UsageLog(Path(self.enterContext(tempfile.TemporaryDirectory())))
        return DictationApp(
            model=model, mode=mode, chinese="tw", audio=Mock(), feedback=Mock(),
            paste=self.pasted.append, scribe=transcription.Scribe(settings.MODEL_PROFILES[model]),
            history=self.history, target_app=target,
        )

    def records(self):
        return [json.loads(line) for path in sorted(self.history.directory.glob("*.jsonl"))
                for line in path.read_text().splitlines()]

    async def test_batch_paste_writes_one_record(self):
        client = self.make_app("batch")
        client.scribe.transcribe_batch = AsyncMock(return_value="这是test")
        await client.start_recording()
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.pasted, ["這是first"])
        [record] = self.records()
        self.assertEqual(record["raw"], "这是test")
        self.assertEqual(record["final"], "這是first")
        self.assertEqual((record["platform"], record["model"], record["mode"]),
                         ("mac", "scribe_v3", "batch"))
        self.assertEqual((record["part"], record["target_app"], record["source"]),
                         (1, "com.example.app", "app"))
        self.assertEqual(set(record["vocab"]), {"keyterms", "library", "replacements"})
        self.assertTrue(all(record["vocab"].values()))
        self.assertGreaterEqual(record["seconds"], 0)

    async def test_history_failures_never_block_paste(self):
        client = self.make_app("batch", target=Mock(side_effect=RuntimeError("no app")))
        client.scribe.transcribe_batch = AsyncMock(return_value="test")
        client.history.directory = Path("/dev/null/history")  # cannot be created
        await client.start_recording()
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.pasted, ["first"])

    async def test_empty_result_is_not_recorded(self):
        client = self.make_app("batch")
        client.scribe.transcribe_batch = AsyncMock(return_value="")
        await client.start_recording()
        await client.stop_recording()
        await client.tail
        self.assertEqual(self.records(), [])


class UsageLogTests(unittest.TestCase):
    def test_prune_keeps_recent_months_only(self):
        from datetime import date
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ("2026-12.jsonl", "2026-06.jsonl", "2026-05.jsonl", "2025-12.jsonl", "notes.jsonl"):
            (root / name).write_text("{}\n")
        UsageLog(root, retention_days=180).prune(date(2026, 12, 20))
        self.assertEqual(sorted(p.name for p in root.iterdir()),
                         ["2026-05.jsonl", "2026-06.jsonl", "2026-12.jsonl", "notes.jsonl"])

    def test_enabled_switches(self):
        self.assertTrue(usage_log.enabled({}))
        self.assertFalse(usage_log.enabled({"history": False}))
        with patch.dict(os.environ, DICTATION_HISTORY="0"):
            self.assertFalse(usage_log.enabled({}))


if __name__ == "__main__":
    unittest.main()
