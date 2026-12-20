"""Local dictation history: one JSON line per pasted transcript, for vocab_stats.py.

Kept on this Mac only (not in Git, not synced). A write failure is printed and
otherwise ignored: history must never affect pasting.
"""

from datetime import date, datetime
import json
import os
from pathlib import Path

HISTORY_DIR = Path.home() / "Library" / "Application Support" / "Dictation-App-11lab" / "history"
RETENTION_DAYS = 180
RECORD_VERSION = 1


def enabled(settings: dict) -> bool:
    """On unless settings.json has "history": false or DICTATION_HISTORY=0."""
    return os.getenv("DICTATION_HISTORY", "1") != "0" and settings.get("history", True) is not False


def _month_age(name: str, today: date) -> int | None:
    """Months between a YYYY-MM.jsonl file and today; None for other files."""
    try:
        year, month = map(int, name.removesuffix(".jsonl").split("-"))
    except ValueError:
        return None
    return (today.year - year) * 12 + today.month - month


class UsageLog:
    def __init__(self, directory: Path = HISTORY_DIR, retention_days: int = RETENTION_DAYS):
        self.directory = Path(directory)
        self.retention_days = retention_days

    def prune(self, today: date | None = None) -> None:
        """Drop month files whose whole month is older than the retention period."""
        today = today or date.today()
        keep_months = self.retention_days // 30 + 1
        try:
            for path in self.directory.glob("[0-9][0-9][0-9][0-9]-[0-9][0-9].jsonl"):
                age = _month_age(path.name, today)
                if age is not None and age > keep_months:
                    path.unlink()
                    print(f"🗂️  Removed old dictation history {path.name}")
        except OSError as exc:
            print(f"⚠️  Could not prune dictation history: {exc}")

    def append(self, record: dict) -> None:
        try:
            now = datetime.now().astimezone()
            record = {"v": RECORD_VERSION, "ts": now.isoformat(timespec="seconds"), **record}
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            path = self.directory / f"{now:%Y-%m}.jsonl"
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
            finally:
                os.close(fd)
        except Exception as exc:  # never let history break a paste
            print(f"⚠️  Could not write dictation history: {exc}")
