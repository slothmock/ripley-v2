"""Human-reviewed source records, separate from personal memory and chat."""

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from core.memory import normalize_key, validate_value

MAX_KNOWLEDGE = 100
REVIEW_SOURCE = "authenticated_user_review"


@dataclass(frozen=True)
class Knowledge:
    key: str
    statement: str
    reference: str
    reviewed_at: str
    review_source: str = REVIEW_SOURCE

    @property
    def value(self):
        return self.statement


class SQLiteKnowledge:
    def __init__(self, path: Path):
        self.path = Path(path)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS verified_knowledge (
                    key TEXT PRIMARY KEY,
                    statement TEXT NOT NULL,
                    reference TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,
                    review_source TEXT NOT NULL
                        CHECK (review_source = 'authenticated_user_review')
                )
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def list(self) -> list[Knowledge]:
        with closing(self._connect()) as db:
            rows = db.execute("""
                SELECT key, statement, reference, reviewed_at, review_source
                FROM verified_knowledge ORDER BY reviewed_at DESC, key
            """).fetchall()
        return [Knowledge(*row) for row in rows]

    def verify(self, key, statement, reference) -> tuple[Knowledge, bool]:
        key = normalize_key(key)
        try:
            statement = validate_value(statement)
            reference = validate_value(reference)
        except ValueError as exc:
            raise ValueError("Both the statement and reviewed source reference must be printable text (1–400 UTF-8 bytes each).") from exc
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            exists = db.execute("SELECT 1 FROM verified_knowledge WHERE key = ?", (key,)).fetchone() is not None
            if not exists and db.execute("SELECT COUNT(*) FROM verified_knowledge").fetchone()[0] >= MAX_KNOWLEDGE:
                raise ValueError("Knowledge store is full. Remove an entry first.")
            db.execute("""
                INSERT INTO verified_knowledge (key, statement, reference, reviewed_at, review_source)
                VALUES (?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'), ?)
                ON CONFLICT(key) DO UPDATE SET statement=excluded.statement,
                    reference=excluded.reference, reviewed_at=excluded.reviewed_at,
                    review_source=excluded.review_source
            """, (key, statement, reference, REVIEW_SOURCE))
            row = db.execute("""
                SELECT key, statement, reference, reviewed_at, review_source
                FROM verified_knowledge WHERE key = ?
            """, (key,)).fetchone()
        return Knowledge(*row), exists

    def remove(self, key) -> bool:
        with closing(self._connect()) as db, db:
            return db.execute(
                "DELETE FROM verified_knowledge WHERE key = ?", (normalize_key(key),)
            ).rowcount > 0
