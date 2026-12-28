"""Local history of completed user/assistant turns; no generated summaries."""

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Protocol

Turn = tuple[str, str]


class History(Protocol):
    def recent(self, limit: int) -> list[Turn]: ...
    def append(self, user: str, assistant: str) -> None: ...
    def clear(self) -> None: ...


class MemoryHistory:
    """Disposable history for the standalone console and unit tests."""

    def __init__(self):
        self.turns: list[Turn] = []

    def recent(self, limit: int) -> list[Turn]:
        return self.turns[-limit:] if limit > 0 else []

    def append(self, user: str, assistant: str) -> None:
        self.turns.append((user, assistant))

    def clear(self) -> None:
        self.turns.clear()


class SQLiteHistory:
    """Single companion transcript; each completed pair is one atomic row."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS turns (
                    id INTEGER PRIMARY KEY,
                    user_text TEXT NOT NULL,
                    assistant_text TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

    def _connect(self):
        return sqlite3.connect(self.path, timeout=5)

    def recent(self, limit: int) -> list[Turn]:
        if limit <= 0:
            return []
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT user_text, assistant_text FROM turns ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return list(reversed(rows))

    def append(self, user: str, assistant: str) -> None:
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO turns (user_text, assistant_text) VALUES (?, ?)",
                (user, assistant),
            )

    def clear(self) -> None:
        with closing(self._connect()) as db, db:
            db.execute("DELETE FROM turns")
