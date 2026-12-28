"""Explicitly approved, user-reported memory. No inference or model write path."""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re
import sqlite3


MAX_MEMORIES = 100
MAX_VALUE_BYTES = 400
KEY_PATTERN = re.compile(r"[a-z0-9][a-z0-9_.-]{0,47}", re.ASCII)
SOURCE = "authenticated_user_command"


@dataclass(frozen=True)
class ApprovedMemory:
    key: str
    value: str
    approved_at: str
    source: str = SOURCE
    origin: str = "direct"


def normalize_key(key: str) -> str:
    if not isinstance(key, str):
        raise ValueError("Memory key must be text.")
    key = key.strip().lower()
    if not KEY_PATTERN.fullmatch(key):
        raise ValueError("Use 1–48 letters, digits, dots, underscores or hyphens for the key.")
    return key


def validate_value(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("Memory value must be text.")
    value = value.strip()
    if not value or len(value.encode("utf-8")) > MAX_VALUE_BYTES or not value.isprintable():
        raise ValueError("Memory value must be printable, single-line text of 1–400 UTF-8 bytes.")
    return value


class SQLiteMemory:
    """A separate table in the companion database, written only by the gateway."""

    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS approved_memories (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    approved_at TEXT NOT NULL,
                    source TEXT NOT NULL CHECK (source = 'authenticated_user_command'),
                    origin TEXT NOT NULL DEFAULT 'direct'
                )
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(approved_memories)")}
            if "origin" not in columns:
                db.execute("ALTER TABLE approved_memories ADD COLUMN origin TEXT NOT NULL DEFAULT 'direct'")

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def list(self) -> list[ApprovedMemory]:
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT key, value, approved_at, source, origin FROM approved_memories
                ORDER BY approved_at DESC, key ASC
            """).fetchall()
        return [ApprovedMemory(*row) for row in rows]

    def remember(self, key: str, value: str, *, replace=True, origin="direct") -> tuple[ApprovedMemory, bool]:
        """Save the literal approved value; explicit reuse of a key replaces it."""
        key, value = normalize_key(key), validate_value(value)
        if origin not in ("direct", "proposal"):
            raise ValueError("Invalid memory origin.")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute(
                "SELECT 1 FROM approved_memories WHERE key = ?", (key,)
            ).fetchone() is not None
            if exists and not replace:
                raise ValueError("That memory key already exists. Use /remember to explicitly replace it.")
            if not exists and db.execute("SELECT COUNT(*) FROM approved_memories").fetchone()[0] >= MAX_MEMORIES:
                raise ValueError("Memory store is full. Forget an entry before adding another.")
            db.execute("""
                INSERT INTO approved_memories (key, value, approved_at, source, origin)
                VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value, approved_at = excluded.approved_at,
                    source = excluded.source, origin = excluded.origin
            """, (key, value, SOURCE, origin))
            row = db.execute("""
                SELECT key, value, approved_at, source, origin FROM approved_memories WHERE key = ?
            """, (key,)).fetchone()
        return ApprovedMemory(*row), exists

    def forget(self, key: str) -> bool:
        key = normalize_key(key)
        with closing(self._connect()) as db, db:
            result = db.execute("DELETE FROM approved_memories WHERE key = ?", (key,))
            return result.rowcount > 0


# Lightweight, deterministic relevance scoring, not semantic inference.
_STOP_WORDS = set("a an the i me my you your is are was were what which who how do does did of to for in on and or it tell about remember".split())


def _words(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.casefold())) - _STOP_WORDS


def rank_memories(memories: list[ApprovedMemory], prompt: str) -> list[ApprovedMemory]:
    words = _words(prompt)
    # Input order is newest first; stable sort preserves recency for ties.
    return sorted(memories, key=lambda item: (
        2 * len(words & _words(item.key)) + len(words & _words(item.value))
    ), reverse=True)
