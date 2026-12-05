"""Conservative byte allowance, not a provider invoice or an FX estimate.

Reserve before sending, never refund ambiguous/canceled requests. Only UTC
month and byte count persist in a separate local database, no voice/text/key.
"""
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
import sqlite3

from asuna.voice.fish import VoiceError


class VoiceAllowance:
    def __init__(self, path: Path, monthly_bytes: int):
        self.path = path
        self.limit = monthly_bytes

    def reserve(self, amount: int, *, now: datetime | None = None) -> None:
        if type(amount) is not int or amount <= 0 or amount > self.limit:
            raise VoiceError("budget")
        month = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=.2)) as conn, conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE IF NOT EXISTS voice_allowance (month TEXT PRIMARY KEY, bytes INTEGER NOT NULL CHECK(bytes >= 0))")
                row = conn.execute("SELECT bytes FROM voice_allowance WHERE month=?", (month,)).fetchone()
                used = row[0] if row else 0
                if type(used) is not int or used + amount > self.limit:
                    raise VoiceError("budget")
                conn.execute("INSERT INTO voice_allowance(month, bytes) VALUES(?,?) "
                             "ON CONFLICT(month) DO UPDATE SET bytes=excluded.bytes", (month, used + amount))
        except (OSError, sqlite3.Error):
            raise VoiceError("budget_unavailable") from None
