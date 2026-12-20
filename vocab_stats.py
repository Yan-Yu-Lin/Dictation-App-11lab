#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["opencc>=1.1.9", "wordfreq>=3.1"]
# ///
"""Vocabulary usage report: which keyterms are used, unused, misheard, or missing.

Reads the Mac history (usage_log.py), the phone gateway history on jason, an
optional one-off import of the old app log, and Arthur's Claude Code messages.
Prints suggestions only; never edits the vocabulary files.

  uv run vocab_stats.py                  # report for the last 60 days
  uv run vocab_stats.py --term cmux      # one term in detail
  uv run vocab_stats.py --import-logs    # one-off: import ~/Library/Logs history
See VOCAB_STATS_DESIGN.md.
"""

import argparse
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import opencc

REPO = Path(__file__).resolve().parent
KEYTERMS = REPO / "keyterms.json"
LIBRARY = REPO / "keyterm_library.json"
REPLACEMENTS = REPO / "character_replacements.json"
ALIASES = REPO / "keyterm_aliases.json"
HISTORY_DIR = Path.home() / "Library" / "Application Support" / "Dictation-App-11lab" / "history"
IMPORT_FILE = HISTORY_DIR / "imported-app-log.jsonl"
APP_LOG_DIR = Path.home() / "Library" / "Logs" / "Dictation-App-11lab"
CACHE_DIR = Path.home() / "Library" / "Caches" / "dictation-vocab-stats"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"
PHONE_FETCH = [
    "/usr/bin/ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "jason-ts",
    "cat /srv/dictate-gw/data/history/*.jsonl 2>/dev/null; true",
]

LIVE_MAX_KEYTERMS = 100
LIVE_MAX_CHARS = 1000
COMMON_ZIPF = 4.0  # wordfreq: >= 4 is an everyday English word (the, agent, session)

S2TW = opencc.OpenCC("s2tw")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[.\-'][A-Za-z0-9]+)*")
PHRASE_RE = re.compile(r"(?<![A-Za-z0-9])[A-Z][A-Za-z0-9]*(?:\s[A-Z][A-Za-z0-9]*)+(?![A-Za-z0-9])")
# Messages that reach Claude Code as "user" but were written by tools, peers or scripts.
AUTOMATED_PREFIXES = (
    "<", "/", "Caveat:", "[Request interrupted", "[Image", "Another Claude session sent a message",
    "This session is being continued", "Delegated task node:", "Call the ", "Call Agent",
    "Use the Agent tool", "Act as the", "Reply exactly", "Actually invoke", "Run exactly",
    "This is a timing test", "This is an automated", "This is an authorized",
    "Continue where you left off", "Stop hook feedback",
)
MAX_MESSAGE_CHARS = 3000  # longer ones are pasted logs or documents
CLAUDE_CACHE_VERSION = 4
# Arthur's text-expansion snippet about reply language, appended to many messages.
REPLY_PREFIX_RE = re.compile(
    r"\(Always reply in [^)]*\)|I will be speaking in a mix of english and zh_tw"
    r"|Because I type english faster, but I understand zh_tw better", re.I)
TAG_BLOCK_RE = re.compile(r"<(system-reminder|pasted_content|teammate-message)\b[^>]*>.*?</\1>", re.S)


# ---------------------------------------------------------------- vocabulary

@dataclass
class Term:
    text: str
    tier: str  # keyterms | library | names
    aliases: set[str] = field(default_factory=set)
    added: datetime | None = None


def _json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def load_terms() -> dict[str, Term]:
    """Key = normalized surface. keyterms win over library when listed twice."""
    terms: dict[str, Term] = {}

    def add(text: str, tier: str):
        text = text.strip()
        if text and norm(text) not in terms:
            terms[norm(text)] = Term(text, tier)

    for t in _json(KEYTERMS, []):
        add(t, "keyterms")
    library = _json(LIBRARY, {"terms": [], "names": []})
    if isinstance(library, list):
        library = {"terms": library, "names": []}
    for t in library.get("terms", []):
        add(t, "library")
    for t in library.get("names", []):
        add(t, "names")

    # Replacements whose target is a vocabulary term name a known mishearing.
    for source, target in _json(REPLACEMENTS, {}).items():
        if norm(target) in terms and norm(source) != norm(target):
            terms[norm(target)].aliases.add(source)
    for target, sources in _json(ALIASES, {}).items():
        if norm(target) not in terms:
            add(target, "aliases-only")
        terms[norm(target)].aliases.update(s for s in sources if s.strip())

    for text, added in keyterm_added_dates().items():
        if norm(text) in terms:
            terms[norm(text)].added = added
    return terms


def keyterm_added_dates() -> dict[str, datetime]:
    """First commit that added each keyterms.json line (git log, oldest first)."""
    try:
        out = subprocess.run(
            ["git", "log", "--reverse", "--format=@@%aI", "-p", "--", KEYTERMS.name],
            cwd=REPO, capture_output=True, text=True, timeout=20, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    added: dict[str, datetime] = {}
    when = None
    for line in out.splitlines():
        if line.startswith("@@") and not line.startswith("@@ "):
            when = datetime.fromisoformat(line[2:])
        elif when and line.startswith("+") and not line.startswith("+++"):
            m = re.match(r'\+\s*"(.*)",?\s*$', line)
            if m:
                added.setdefault(json.loads(f'"{m.group(1)}"'), when)
    return added


def norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def build_matcher(surfaces: list[str]) -> re.Pattern | None:
    """Longest first, so 'Claude Code' wins over 'Claude' at the same position.
    ASCII edges need a word boundary ('Rex' must not match inside 'Rexx')."""
    parts = []
    for s in sorted(set(surfaces), key=lambda s: (-len(norm(s)), s)):
        body = r"\s*".join(re.escape(w) for w in s.split())
        if s[0].isascii() and s[0].isalnum():
            body = r"(?<![A-Za-z0-9])" + body
        if s[-1].isascii() and s[-1].isalnum():
            body += r"(?![A-Za-z0-9])"
        parts.append(body)
    return re.compile("|".join(parts), re.I) if parts else None


# ---------------------------------------------------------------- records

def parse_ts(value) -> datetime | None:
    if not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.astimezone()


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict) and row.get("final"):
            rows.append(row)
    return rows


def load_mac() -> list[dict]:
    rows = []
    for path in sorted(HISTORY_DIR.glob("*.jsonl")):
        rows += read_jsonl(path)
    return rows


def load_phone(enabled: bool) -> tuple[list[dict], str]:
    """Fetch the gateway history; fall back to the last copy when jason is unreachable."""
    cache = CACHE_DIR / "phone.jsonl"
    if not enabled:
        return [], "略過（--no-phone）"
    try:
        out = subprocess.run(PHONE_FETCH, capture_output=True, timeout=30, check=True).stdout
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_bytes(out)
        note = "從 jason 抓取"
    except (OSError, subprocess.SubprocessError) as exc:
        note = f"jason 連不上（{type(exc).__name__}），用上次的副本"
    rows = read_jsonl(cache)
    for row in rows:
        row.setdefault("platform", "phone")
    return rows, note


# ---------------------------------------------------------------- Claude Code corpus

def _message_text(content) -> str | None:
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
        text = "\n".join(c.get("text", "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    else:
        return None
    text = REPLY_PREFIX_RE.sub(" ", TAG_BLOCK_RE.sub(" ", text)).strip()
    if not text or text.startswith(AUTOMATED_PREFIXES) or len(text) > MAX_MESSAGE_CHARS:
        return None
    return text


def _scan_transcript(path: Path) -> list[list[str]]:
    found = []
    with path.open(encoding="utf-8", errors="replace") as file:
        for line in file:
            if '"type":"user"' not in line or '"tool_result"' in line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("isMeta") or row.get("isSidechain") or row.get("userType", "external") != "external":
                continue
            if row.get("entrypoint") == "sdk-cli":  # `claude -p` from scripts and tests
                continue
            text = _message_text((row.get("message") or {}).get("content"))
            if text:
                found.append([row.get("timestamp") or "", text])
    return found


def load_claude(enabled: bool) -> list[tuple[datetime | None, str]]:
    """User messages from Claude Code transcripts (main sessions only), cached per file."""
    if not enabled or not CLAUDE_PROJECTS.is_dir():
        return []
    cache_path = CACHE_DIR / "claude-messages.json"
    cache = _json(cache_path, {})
    if cache.get("version") != CLAUDE_CACHE_VERSION:
        cache = {}
    cache = cache.get("files", {})
    fresh = {}
    for path in CLAUDE_PROJECTS.glob("*/*.jsonl"):
        try:
            st = path.stat()
        except OSError:
            continue
        key = str(path)
        stamp = [st.st_mtime_ns, st.st_size]
        entry = cache.get(key)
        if not entry or entry["stamp"] != stamp:
            try:
                entry = {"stamp": stamp, "messages": _scan_transcript(path)}
            except OSError:
                continue
        fresh[key] = entry
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = cache_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": CLAUDE_CACHE_VERSION, "files": fresh}, ensure_ascii=False),
                   encoding="utf-8")
    tmp.replace(cache_path)
    seen = set()
    unique = []
    for entry in fresh.values():
        for ts, text in entry["messages"]:
            if (ts, text) not in seen:  # resumed / forked sessions repeat lines
                seen.add((ts, text))
                unique.append((ts, text))
    # Raycast snippets and other templates: the same long line in many messages.
    lines = Counter(line.strip() for _, text in unique for line in set(text.splitlines()))
    boiler = {line for line, n in lines.items() if n >= 15 and len(line) >= 25}
    messages = []
    for ts, text in unique:
        kept = "\n".join(line for line in text.splitlines() if line.strip() not in boiler)
        for line in boiler:
            if line in kept:  # snippet pasted mid-line
                kept = kept.replace(line, " ")
        if kept.strip():
            messages.append((parse_ts(ts), kept))
    return messages


# ---------------------------------------------------------------- old app log import

def parse_app_log(path: Path) -> list[dict]:
    """Pair each '📊 [session N] input.committed' with the paste that follows it."""
    stage = re.compile(r"📊 \[session (\d+)\] ([\w.]+) \(len=(\d+)\): (.*)$")
    rows, raw = [], {}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    pending = None  # (session, expected length, preview)
    for i, line in enumerate(lines):
        m = stage.match(line)
        if m:
            sid, name, length, preview = int(m[1]), m[2], int(m[3]), m[4]
            if name == "input.committed":
                raw[sid] = preview.replace("\\n", "\n") if len(preview) == length else None
            elif name == "paste.output":
                pending = (sid, length, preview)
            continue
        if line.startswith("Pasted: ") and pending:
            sid, length, preview = pending
            pending = None
            if len(preview) == length:
                final = preview.replace("\\n", "\n")
            else:  # long paste: printed in full, possibly over several lines
                final = line[len("Pasted: "):]
                j = i + 1
                while len(final) < length and j < len(lines):
                    final += "\n" + lines[j]
                    j += 1
            rows.append({
                "v": 1, "ts": None, "platform": "mac", "model": None, "mode": None,
                "session": sid, "part": 1, "seconds": None, "raw": raw.pop(sid, None),
                "final": final, "vocab": None, "target_app": None, "source": "app-log",
            })
    return rows


def import_logs(claude: list[tuple[datetime | None, str]]) -> int:
    """Merge the app log into IMPORT_FILE once; skip anything the live history has."""
    known = {r["final"] for r in load_mac() if r.get("source") != "app-log"}
    existing = read_jsonl(IMPORT_FILE)
    seen = {(r.get("raw"), r["final"]) for r in existing}
    added = []
    for path in sorted(APP_LOG_DIR.glob("dictation.log*"), reverse=True):  # .1 is older
        for row in parse_app_log(path):
            key = (row["raw"], row["final"])
            if row["final"] in known or key in seen:
                continue
            seen.add(key)
            added.append(row)
    # Most pastes went into Claude Code: borrow that message's time when it matches.
    dated = sorted((ts, text) for ts, text in claude if ts)
    for row in added:
        if len(row["final"]) >= 8:
            for ts, text in dated:
                if row["final"] in text:
                    row["ts"] = ts.astimezone().isoformat(timespec="seconds")
                    row["ts_source"] = "claude-match"
                    break
    HISTORY_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    with IMPORT_FILE.open("a", encoding="utf-8") as file:
        os.chmod(IMPORT_FILE, 0o600)
        for row in added:
            file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    return len(added)


# ---------------------------------------------------------------- counting

@dataclass
class TermStats:
    segments: int = 0
    window: int = 0
    total: int = 0
    last: datetime | None = None
    alias_segments: int = 0
    alias_window: int = 0
    alias_forms: Counter = field(default_factory=Counter)
    examples: list = field(default_factory=list)
    alias_examples: list = field(default_factory=list)
    before_after: list = field(default_factory=lambda: [0, 0, 0, 0])  # hits/segs before, after


def snippet(text: str, start: int, end: int, width: int = 24) -> str:
    left = text[max(0, start - width):start]
    right = text[end:end + width]
    return f"…{left}**{text[start:end]}**{right}…".replace("\n", " ")


def count(records, terms, since):
    by_surface = {norm(t.text): key for key, t in terms.items()}
    alias_of = {norm(a): key for key, t in terms.items() for a in t.aliases}
    term_re = build_matcher([t.text for t in terms.values()])
    alias_re = build_matcher(list({a for t in terms.values() for a in t.aliases}))
    stats = defaultdict(TermStats)
    for row in records:
        final = row["final"]
        ts = parse_ts(row.get("ts"))
        in_window = ts is not None and ts >= since
        hits = Counter()
        spans = {}
        if term_re:
            for m in term_re.finditer(final):
                key = by_surface.get(norm(m.group()))
                if key:
                    hits[key] += 1
                    spans.setdefault(key, (m.start(), m.end()))
        for key, n in hits.items():
            s = stats[key]
            s.segments += 1
            s.total += n
            s.window += in_window
            if ts and (s.last is None or ts > s.last):
                s.last = ts
            s.examples.append((ts, snippet(final, *spans[key])))
        if alias_re:
            pre = S2TW.convert(row["raw"]) if row.get("raw") else final
            alias_hits = {}
            for m in alias_re.finditer(pre):
                key = alias_of.get(norm(m.group()))
                if key and key not in alias_hits:
                    alias_hits[key] = m
            for key, m in alias_hits.items():
                s = stats[key]
                s.alias_segments += 1
                s.alias_window += in_window
                s.alias_forms[m.group()] += 1
                s.alias_examples.append((ts, snippet(pre, m.start(), m.end())))
        # Before/after the term entered keyterms.json (dated records only).
        if ts:
            for key, t in terms.items():
                if t.added:
                    i = 0 if ts < t.added else 2
                    stats[key].before_after[i] += hits.get(key, 0) > 0
                    stats[key].before_after[i + 1] += 1
    return stats


def candidate_words(records, terms, claude):
    """English words and capitalised phrases outside the vocabulary, rare in general English."""
    try:
        from wordfreq import zipf_frequency
    except ImportError:
        def zipf_frequency(word, lang):
            return 0.0
    term_re = build_matcher([t.text for t in terms.values()] +
                            [a for t in terms.values() for a in t.aliases])
    known = set(by for by in (norm(t.text) for t in terms.values()))

    def tokens(text):
        if term_re:
            text = term_re.sub(" ", text)
        found = {}
        for m in PHRASE_RE.finditer(text):
            found.setdefault(norm(m.group()), (m.group(), m.start(), m.end(), text))
        for m in WORD_RE.finditer(text):
            word = m.group().strip(".-'")
            if len(word) >= 2 and not word.isdigit():
                found.setdefault(norm(word), (word, m.start(), m.end(), text))
        return found

    dictated = defaultdict(lambda: {"segments": 0, "forms": Counter(), "examples": []})
    for row in records:
        for key, (form, start, end, text) in tokens(row["final"]).items():
            d = dictated[key]
            d["segments"] += 1
            d["forms"][form] += 1
            if len(d["examples"]) < 2:
                d["examples"].append(snippet(text, start, end))
    typed = defaultdict(lambda: {"segments": 0, "forms": Counter()})
    for _, text in claude:
        for key, (form, *_rest) in tokens(text).items():
            typed[key]["segments"] += 1
            typed[key]["forms"][form] += 1

    def rare(key, form):
        if key in known:
            return None
        # A phrase counts when at least one of its words is rare ("LLM Wiki", not "Because I").
        z = min(zipf_frequency(w.lower(), "en") for w in form.split())
        return None if z >= COMMON_ZIPF else z

    def typo(word):
        """One edit away from an everyday English word: probably a typing slip (hte, thigns)."""
        w = word.lower()
        if len(w) < 3 or not w.isalpha():
            return False
        letters = "abcdefghijklmnopqrstuvwxyz"
        splits = [(w[:i], w[i:]) for i in range(len(w) + 1)]
        edits = {a + b[1:] for a, b in splits if b}
        edits |= {a + b[1] + b[0] + b[2:] for a, b in splits if len(b) > 1}
        edits |= {a + c + b[1:] for a, b in splits if b for c in letters}
        edits |= {a + c + b for a, b in splits for c in letters}
        edits.discard(w)
        common = 4.5 if len(w) < 5 else 3.8
        return any(zipf_frequency(e, "en") >= common for e in edits)

    out = []
    for key, d in dictated.items():
        form = d["forms"].most_common(1)[0][0]
        z = rare(key, form)
        if z is not None:
            out.append((d["segments"], z, form, typed[key]["segments"] if key in typed else 0, d["examples"]))
    out.sort(key=lambda r: (-r[0], r[1]))
    typed_only = []
    for key, d in typed.items():
        if key in dictated:
            continue
        form = d["forms"].most_common(1)[0][0]
        z = rare(key, form)
        if z is not None and d["segments"] >= 5:
            typed_only.append((d["segments"], z, form))
    typed_only.sort(key=lambda r: (-r[0], r[1]))
    typed_only = [r for r in typed_only[:400] if " " in r[2] or not typo(r[2])]
    return out, typed_only


def claude_counts(claude, terms):
    term_re = build_matcher([t.text for t in terms.values()])
    by_surface = {norm(t.text): key for key, t in terms.items()}
    counts = Counter()
    if term_re:
        for _, text in claude:
            for key in {by_surface.get(norm(m.group())) for m in term_re.finditer(text)}:
                if key:
                    counts[key] += 1
    return counts


# ---------------------------------------------------------------- report

def fmt_day(ts):
    return ts.astimezone().strftime("%m-%d") if ts else "—"


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


def label(term: Term, show_names: bool) -> str:
    return term.text if term.tier != "names" or show_names else "（人名）"


def report(args, records, notes, terms, stats, claude, claude_hits):
    now = datetime.now().astimezone()
    since = now - timedelta(days=args.days)
    dated = [parse_ts(r.get("ts")) for r in records if parse_ts(r.get("ts"))]
    span_days = (max(dated) - min(dated)).days + 1 if dated else 0
    small = len(records) < 300 or span_days < 30
    by_source = Counter(f"{r.get('platform', '?')}/{r.get('source', '?')}" for r in records)
    by_mode = Counter(r.get("mode") or "未知" for r in records)
    by_app = Counter(r.get("target_app") or "未知" for r in records)
    out = [f"# 聽寫詞表使用報表（{now:%Y-%m-%d %H:%M}）", ""]
    out += [
        "## 資料概況", "",
        f"- 聽寫：{len(records)} 段（{', '.join(f'{k} {v}' for k, v in by_source.most_common())}）",
        f"- 有時間的：{len(dated)} 段，{fmt_day(min(dated)) if dated else '—'} ～ "
        f"{fmt_day(max(dated)) if dated else '—'}（{span_days} 天）；視窗 = 最近 {args.days} 天",
        f"- 模式：{', '.join(f'{k} {v}' for k, v in by_mode.most_common())}",
        f"- 貼到：{', '.join(f'{k} {v}' for k, v in by_app.most_common(5))}",
        f"- Claude Code 訊息：{len(claude)} 則（只用來看你平常寫什麼）",
        *[f"- {n}" for n in notes],
    ]
    if small:
        out += ["", "> ⚠️ 資料還少（不到 300 段或不到 30 天），升降級建議只供參考。"]

    kt = [k for k, t in terms.items() if t.tier == "keyterms"]
    chars = sum(len(terms[k].text) for k in kt)
    out += ["", f"## keyterms.json 使用排行（{len(kt)}/{LIVE_MAX_KEYTERMS} 詞，"
                f"約 {chars}/{LIVE_MAX_CHARS} 字元）", ""]
    rows = []
    for k in sorted(kt, key=lambda k: (-stats[k].segments, -stats[k].alias_segments, terms[k].text.lower())):
        s = stats[k]
        alias = f"{s.alias_segments}（{', '.join(f for f, _ in s.alias_forms.most_common(2))}）" if s.alias_segments else "0"
        rows.append([terms[k].text, s.segments, s.window, s.total, fmt_day(s.last), alias,
                     claude_hits.get(k, 0), fmt_day(terms[k].added)])
    out.append(table(["詞", "段數", f"近{args.days}天", "總次數", "最後", "聽錯成", "Claude 訊息", "加入"], rows))

    demote = [k for k in kt if stats[k].segments == 0 and stats[k].alias_segments == 0]
    out += ["", "## 建議降級（keyterms.json → library）", "",
            "完全沒出現、也沒有聽錯紀錄。不過 library 只送 Live；常用 Batch 的話先別降。", ""]
    out.append(", ".join(f"`{terms[k].text}`（Claude 訊息 {claude_hits.get(k, 0)}）" for k in demote) or "（無）")

    lib = [k for k, t in terms.items() if t.tier in ("library", "aliases-only")]
    promote = [k for k in lib if stats[k].window >= 3 or stats[k].alias_segments > 0
               or (not dated and stats[k].segments >= 3)]
    out += ["", "## 建議升級（library → keyterms.json）", "",
            "常講（≥ 3 段）或有聽錯紀錄的 library 詞。", ""]
    out.append(", ".join(f"`{terms[k].text}`（{stats[k].segments} 段，聽錯 {stats[k].alias_segments}）"
                         for k in promote) or "（無）")
    out += ["", "### library 全部", ""]
    out.append(table(["詞", "段數", "聽錯", "Claude 訊息"],
                     [[terms[k].text, stats[k].segments, stats[k].alias_segments, claude_hits.get(k, 0)]
                      for k in sorted(lib, key=lambda k: -stats[k].segments)]))
    names = [k for k, t in terms.items() if t.tier == "names"]
    if names:
        if args.show_names:
            out += ["", table(["人名", "段數"], [[terms[k].text, stats[k].segments] for k in names])]
        else:
            out += ["", f"人名 {len(names)} 個，共出現 {sum(stats[k].segments for k in names)} 段"
                        "（`--show-names` 列出）。"]

    misheard = [k for k in terms if stats[k].alias_segments]
    if misheard:
        out += ["", "## 聽錯紀錄", "", "原文（OpenCC 後、取代前）出現已知錯法的段數。", ""]
        out.append(table(["詞", "正確段數", "聽錯段數", "錯法"], [
            [label(terms[k], args.show_names), stats[k].segments, stats[k].alias_segments,
             ", ".join(f"{f}×{n}" for f, n in stats[k].alias_forms.most_common(4))]
            for k in sorted(misheard, key=lambda k: -stats[k].alias_segments)]))

    candidates, typed_only = candidate_words(records, terms, claude)
    cands = [c for c in candidates if c[0] >= args.min_segments][:args.limit]
    out += ["", "## 新詞候選（不在詞表、聽寫裡常出現的英文）", "",
            "排除一般英文常用字。可能是真的講了這個詞，也可能是別的詞被聽錯，看例句判斷。", ""]
    out.append(table(["詞", "段數", "Claude 訊息", "例句"], [
        [form, n, typed, " / ".join(ex)] for n, z, form, typed, ex in cands]) if cands else "（無）")
    typed_rows = [t for t in typed_only if t[0] >= 5][:args.limit]
    out += ["", "## Claude Code 裡常寫、聽寫從沒出現過的詞", "",
            "你打字會寫、但聽寫結果裡一次都沒有。可能平常不用講，也可能每次都被聽錯（像 cmux）。", ""]
    out.append(", ".join(f"`{form}`（{n}）" for n, z, form in typed_rows) or "（無）")

    recent = [k for k in kt if terms[k].added and terms[k].added >= now - timedelta(days=30)]
    if recent:
        out += ["", "## 最近 30 天加的詞：加入前後", "",
                "出現率 = 有出現的段數 / 該期間有時間的段數（不到 20 段不算）。"
                "加入後暴增又例句怪，可能是偏置過頭。", ""]
        rows = []
        for k in sorted(recent, key=lambda k: terms[k].added):
            hb, sb, ha, sa = stats[k].before_after
            rate = lambda h, n: f"{h}/{n}（{h / n:.1%}）" if n >= 20 else f"樣本太少（{n} 段）"
            ex = " / ".join(e for _, e in sorted(stats[k].examples, key=lambda e: e[0] or now)[-2:])
            rows.append([terms[k].text, fmt_day(terms[k].added), rate(hb, sb), rate(ha, sa), ex])
        out.append(table(["詞", "加入", "加入前", "加入後", "最近例句"], rows))
    return "\n".join(out) + "\n"


def term_detail(args, records, terms, stats, claude, claude_hits):
    key = norm(args.term)
    if key not in terms:
        return f"`{args.term}` 不在任何詞表或 keyterm_aliases.json 裡。\n"
    t, s = terms[key], stats[key]
    weeks = Counter(e[0].astimezone().strftime("%G-W%V") for e in s.examples if e[0])
    out = [f"# {t.text}", "",
           f"- 所在：{t.tier}；加入 keyterms.json：{fmt_day(t.added)}",
           f"- 已知錯法：{', '.join(sorted(t.aliases)) or '（無）'}",
           f"- 出現：{s.segments} 段、{s.total} 次（近 {args.days} 天 {s.window} 段），最後 {fmt_day(s.last)}",
           f"- 聽錯：{s.alias_segments} 段 {dict(s.alias_forms)}",
           f"- Claude Code 訊息：{claude_hits.get(key, 0)} 則",
           f"- 每週：{', '.join(f'{w} {n}' for w, n in sorted(weeks.items())) or '—'}",
           "", "## 例句", ""]
    out += [f"- {fmt_day(ts)} {e}" for ts, e in s.examples[-10:]] or ["（無）"]
    if s.alias_examples:
        out += ["", "## 聽錯的例句", ""]
        out += [f"- {fmt_day(ts)} {e}" for ts, e in s.alias_examples[-10:]]
    return "\n".join(out) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--days", type=int, default=60, help="window for recent counts (default 60)")
    parser.add_argument("--term", help="show one term in detail")
    parser.add_argument("--import-logs", action="store_true",
                        help="import ~/Library/Logs/Dictation-App-11lab into the history, then report")
    parser.add_argument("--no-phone", dest="phone", action="store_false", help="skip the jason gateway")
    parser.add_argument("--no-claude", dest="claude", action="store_false", help="skip Claude Code messages")
    parser.add_argument("--show-names", action="store_true", help="list personal names")
    parser.add_argument("--min-segments", type=int, default=2, help="candidate threshold (default 2)")
    parser.add_argument("--limit", type=int, default=40, help="rows per candidate list (default 40)")
    parser.add_argument("--json", action="store_true", help="machine-readable term counts")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    args = parser.parse_args()

    if not args.claude:
        print("（略過 Claude Code 訊息）", file=sys.stderr)
    else:
        print("讀取 Claude Code 訊息…（第一次會比較久，之後有快取）", file=sys.stderr)
    claude = load_claude(args.claude)
    notes = []
    if args.import_logs:
        notes.append(f"這次從 app log 匯入 {import_logs(claude)} 段")
    phone, phone_note = load_phone(args.phone)
    notes.append(f"手機：{len(phone)} 段，{phone_note}")
    records = load_mac() + phone
    terms = load_terms()
    since = datetime.now().astimezone() - timedelta(days=args.days)
    stats = count(records, terms, since)
    claude_hits = claude_counts(claude, terms)

    if args.json:
        data = {t.text: {"tier": t.tier, "segments": stats[k].segments, "window": stats[k].window,
                         "total": stats[k].total, "alias_segments": stats[k].alias_segments,
                         "claude_messages": claude_hits.get(k, 0),
                         "last": stats[k].last.isoformat() if stats[k].last else None}
                for k, t in terms.items() if t.tier != "names" or args.show_names}
        text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    elif args.term:
        text = term_detail(args, records, terms, stats, claude, claude_hits)
    else:
        text = report(args, records, notes, terms, stats, claude, claude_hits)
    sys.stdout.write(text)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
