"""Service state in SQLite: Telegram read offset, which session sent which message, per-session
inboxes and messages waiting for a session to be picked."""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS sent (message_id INTEGER PRIMARY KEY, session TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS inbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, text TEXT NOT NULL,
    tg_message_id INTEGER, at REAL NOT NULL, delivered INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS pending (
    id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, tg_message_id INTEGER,
    at REAL NOT NULL, done INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS inbox_session ON inbox (session, delivered);
"""


class Store:
    def __init__(self, path: Path | str):
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.RLock()
        # Signalled whenever an inbox gets a new message, so waiting sessions wake.
        self.changed = threading.Condition()

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- kv ----------------------------------------------------------------
    def get(self, key: str, default: str | None = None) -> str | None:
        rows = self._q("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0][0] if rows else default

    def put(self, key: str, value: str) -> None:
        self._q("INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value))

    # -- outbound ----------------------------------------------------------
    def record_sent(self, message_id: int, session: str, at: float) -> None:
        self._q("INSERT OR REPLACE INTO sent(message_id,session,at) VALUES(?,?,?)", (message_id, session, at))

    def session_for_message(self, message_id: int) -> str | None:
        rows = self._q("SELECT session FROM sent WHERE message_id=?", (message_id,))
        return rows[0][0] if rows else None

    def known_sessions(self) -> list[str]:
        return [r[0] for r in self._q("SELECT DISTINCT session FROM sent UNION SELECT DISTINCT session FROM inbox")]

    # -- inbox -------------------------------------------------------------
    def add_inbox(self, session: str, text: str, tg_message_id: int | None, at: float) -> int:
        with self.changed:
            with self._lock:
                cur = self._db.execute(
                    "INSERT INTO inbox(session,text,tg_message_id,at) VALUES(?,?,?,?)",
                    (session, text, tg_message_id, at))
                rowid = cur.lastrowid
            self.changed.notify_all()
        return rowid

    def unread(self, session: str) -> list[dict]:
        rows = self._q("SELECT id,text,tg_message_id,at FROM inbox WHERE session=? AND delivered=0 ORDER BY id",
                       (session,))
        return [{"id": r[0], "text": r[1], "tg_message_id": r[2], "at": r[3]} for r in rows]

    def unread_count(self, session: str) -> int:
        return self._q("SELECT COUNT(*) FROM inbox WHERE session=? AND delivered=0", (session,))[0][0]

    def mark_delivered(self, session: str, ids: list[int]) -> list[int]:
        """Mark messages read; return the Telegram message ids of those that were unread."""
        out = []
        with self._lock:
            for i in ids:
                rows = self._db.execute("SELECT tg_message_id FROM inbox WHERE id=? AND session=? AND delivered=0",
                                        (int(i), session)).fetchall()
                if rows:
                    self._db.execute("UPDATE inbox SET delivered=1 WHERE id=?", (int(i),))
                    if rows[0][0]:
                        out.append(rows[0][0])
        return out

    def withdraw(self, session: str, inbox_id: int) -> None:
        """Take back a message the session hasn't read yet."""
        self._q("UPDATE inbox SET delivered=1 WHERE id=? AND session=? AND delivered=0", (inbox_id, session))

    def withdraw_matching(self, prefix: str) -> int:
        """Take back every unread message starting with prefix; return how many."""
        with self._lock:
            return self._db.execute("UPDATE inbox SET delivered=1 WHERE delivered=0 AND substr(text,1,?)=?",
                                    (len(prefix), prefix)).rowcount

    # -- pending (a plain message waiting for the owner to pick a session) --
    def add_pending(self, text: str, tg_message_id: int | None, at: float) -> int:
        with self._lock:
            return self._db.execute("INSERT INTO pending(text,tg_message_id,at) VALUES(?,?,?)",
                                    (text, tg_message_id, at)).lastrowid

    def take_pending(self, pending_id: int) -> dict | None:
        with self._lock:
            rows = self._db.execute("SELECT text,tg_message_id FROM pending WHERE id=? AND done=0",
                                    (pending_id,)).fetchall()
            if not rows:
                return None
            self._db.execute("UPDATE pending SET done=1 WHERE id=?", (pending_id,))
            return {"text": rows[0][0], "tg_message_id": rows[0][1]}
