"""vocab_stats.py matching and parsing. Offline; no history, jason or Claude Code files."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import vocab_stats as vs


def terms(*items, aliases=None):
    result = {vs.norm(t): vs.Term(t, tier) for t, tier in items}
    for target, sources in (aliases or {}).items():
        result[vs.norm(target)].aliases.update(sources)
    return result


def row(final, raw=None, ts=None):
    return {"final": final, "raw": raw, "ts": ts}


class MatcherTests(unittest.TestCase):
    def test_longest_first_and_word_edges(self):
        t = terms(("Claude", "keyterms"), ("Claude Code", "keyterms"), ("Rex", "keyterms"),
                  ("波次靶位", "keyterms"))
        stats = vs.count([row("我的 Claude Code 和 Claude，Rexx 不算，rex 算，波次靶位")], t,
                         datetime.now(timezone.utc))
        self.assertEqual(stats[vs.norm("Claude Code")].total, 1)
        self.assertEqual(stats[vs.norm("Claude")].total, 1)
        self.assertEqual(stats[vs.norm("Rex")].total, 1)
        self.assertEqual(stats[vs.norm("波次靶位")].segments, 1)

    def test_aliases_count_on_raw_after_opencc(self):
        t = terms(("cmux", "keyterms"), aliases={"cmux": {"C marks", "CMOX"}})
        records = [row("我的 cmux", raw="我的 C marks"), row("還有 CMOX"), row("cmux 好了")]
        s = vs.count(records, t, datetime.now(timezone.utc))[vs.norm("cmux")]
        self.assertEqual((s.segments, s.alias_segments), (2, 2))
        self.assertEqual(s.alias_forms, {"C marks": 1, "CMOX": 1})

    def test_window_and_before_after(self):
        now = datetime.now(timezone.utc)
        t = terms(("cmux", "keyterms"))
        t[vs.norm("cmux")].added = now - timedelta(days=1)
        records = [row("cmux", ts=(now - timedelta(days=90)).isoformat()),
                   row("x", ts=(now - timedelta(days=2)).isoformat()),
                   row("cmux", ts=now.isoformat()), row("cmux")]
        s = vs.count(records, t, now - timedelta(days=60))[vs.norm("cmux")]
        self.assertEqual((s.segments, s.window), (3, 1))
        self.assertEqual(s.before_after, [1, 2, 1, 1])


class AppLogTests(unittest.TestCase):
    def test_pairs_committed_text_with_paste(self):
        long = "字" * 230
        log = "\n".join([
            "📊 [session 7] input.committed (len=7): 我的 cmux",
            "📊 [session 7] paste.output (len=7): 我的 cmux",
            "Pasted: 我的 cmux",
            f"📊 [session 8] input.committed (len=231): {long[:217]}...",
            f"📊 [session 8] paste.output (len=231): {long[:217]}...",
            f"Pasted: {long[:100]}",
            long[100:229],
        ])
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "dictation.log"
        path.write_text(log, encoding="utf-8")
        first, second = vs.parse_app_log(path)
        self.assertEqual((first["raw"], first["final"], first["session"]), ("我的 cmux", "我的 cmux", 7))
        self.assertIsNone(second["raw"])
        self.assertEqual(second["final"], long[:100] + "\n" + long[100:229])


class ClaudeMessageTests(unittest.TestCase):
    def test_keeps_human_text_only(self):
        self.assertIsNone(vs._message_text([{"type": "tool_result", "content": "x"}]))
        self.assertIsNone(vs._message_text("Another Claude session sent a message: hi"))
        self.assertIsNone(vs._message_text("<command-name>/compact</command-name>"))
        self.assertEqual(
            vs._message_text("check cmux <system-reminder>noise</system-reminder>"
                             "\n(Always reply in zh_tw, unless I specify)"),
            "check cmux")


if __name__ == "__main__":
    unittest.main()
