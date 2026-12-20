import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .api import Part, Phrase
from .dialogue import OPENING, Dialogue

BANGKOK = ZoneInfo("Asia/Bangkok")
PHRASE_TTL = 7 * 24 * 60 * 60
PRACTICE_TTL = 10 * 60


def bangkok_day(moment: datetime | None = None) -> str:
    return (moment.astimezone(BANGKOK) if moment else datetime.now(BANGKOK)).date().isoformat()


@dataclass(frozen=True)
class SavedPhrase:
    id: str
    phrase: Phrase
    steps: tuple[Phrase, ...] = ()

    @property
    def segments(self) -> tuple[Phrase, ...]:
        return self.steps or (self.phrase,)


class Store:
    """Short, synchronous transactions; this single polling process owns the database."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                politeness TEXT NOT NULL DEFAULT 'female',
                quota_day TEXT,
                quota_used INTEGER NOT NULL DEFAULT 0,
                practice_id TEXT,
                practice_until REAL,
                last_practice_message INTEGER
            );
            CREATE TABLE IF NOT EXISTS phrases (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                request_id INTEGER NOT NULL,
                ru TEXT NOT NULL,
                thai TEXT NOT NULL,
                phonetic TEXT NOT NULL,
                parts TEXT NOT NULL,
                voice_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (user_id, request_id)
            );
            CREATE INDEX IF NOT EXISTS phrases_created ON phrases(created_at);
            CREATE TABLE IF NOT EXISTS phrase_steps (
                phrase_id TEXT NOT NULL REFERENCES phrases(id) ON DELETE CASCADE,
                position INTEGER NOT NULL,
                ru TEXT NOT NULL,
                thai TEXT NOT NULL,
                phonetic TEXT NOT NULL,
                parts TEXT NOT NULL,
                PRIMARY KEY (phrase_id, position)
            );
            CREATE TABLE IF NOT EXISTS dialogues (
                user_id INTEGER PRIMARY KEY,
                payload TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS dialogue_openings (
                user_id INTEGER PRIMARY KEY,
                thai TEXT NOT NULL
            );
        """)
        self.next_cleanup = 0.0
        self._purge(time.time())

    def close(self) -> None:
        self.db.close()

    def _purge(self, now: float) -> None:
        if now >= self.next_cleanup:
            with self.db:
                self.db.execute("DELETE FROM phrases WHERE created_at <= ?", (now - PHRASE_TTL,))
            self.next_cleanup = now + 3600

    def politeness(self, user_id: int) -> str:
        row = self.db.execute("SELECT politeness FROM users WHERE id = ?", (user_id,)).fetchone()
        return row["politeness"] if row else "female"

    def dialogue(self, user_id: int) -> Dialogue | None:
        row = self.db.execute("SELECT payload, updated_at FROM dialogues WHERE user_id = ?", (user_id,)).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload"])
        return Dialogue(
            id=data["id"],
            latest=Phrase(*data["latest"]),
            opening_thai=data.get("opening_thai", OPENING.thai),
            history=tuple(tuple(turn) for turn in data["history"]),
            hint=Phrase(*data["hint"]) if data["hint"] else None,
            help_pending=data["help_pending"],
            hints_used=data["hints_used"],
            last_input=data["last_input"],
            updated_at=row["updated_at"],
        )

    def last_dialogue_opening(self, user_id: int) -> str | None:
        row = self.db.execute("SELECT thai FROM dialogue_openings WHERE user_id = ?", (user_id,)).fetchone()
        return row["thai"] if row else None

    def save_dialogue(self, user_id: int, state: Dialogue, *, new_session: bool = False) -> None:
        def pack(phrase: Phrase | None) -> tuple[str, str, str] | None:
            return (phrase.ru, phrase.thai, phrase.phonetic) if phrase else None

        payload = json.dumps({
            "id": state.id, "latest": pack(state.latest), "history": state.history, "hint": pack(state.hint),
            "opening_thai": state.opening_thai,
            "help_pending": state.help_pending, "hints_used": state.hints_used, "last_input": state.last_input,
        }, ensure_ascii=False)
        with self.db:
            self.db.execute("""
                INSERT INTO dialogues (user_id, payload, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload, updated_at = excluded.updated_at
            """, (user_id, payload, time.time()))
            if new_session:
                self.db.execute("""
                    INSERT INTO dialogue_openings (user_id, thai) VALUES (?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET thai = excluded.thai
                """, (user_id, state.opening_thai))

    def clear_dialogue(self, user_id: int) -> None:
        with self.db:
            self.db.execute("DELETE FROM dialogues WHERE user_id = ?", (user_id,))

    def set_politeness(self, user_id: int, politeness: str) -> None:
        with self.db:
            self.db.execute("""
                INSERT INTO users (id, politeness) VALUES (?, ?)
                ON CONFLICT(id) DO UPDATE SET politeness = excluded.politeness
            """, (user_id, politeness))

    def used(self, user_id: int, day: str) -> int:
        row = self.db.execute(
            "SELECT quota_used FROM users WHERE id = ? AND quota_day = ?", (user_id, day)
        ).fetchone()
        return row["quota_used"] if row else 0

    def handled(self, user_id: int, message_id: int) -> bool:
        return self.db.execute("""
            SELECT 1 FROM phrases WHERE user_id = ? AND request_id = ?
            UNION ALL SELECT 1 FROM users WHERE id = ? AND last_practice_message = ?
        """, (user_id, message_id, user_id, message_id)).fetchone() is not None

    @staticmethod
    def _parts_json(parts: tuple[Part, ...]) -> str:
        return json.dumps([(p.reading, p.meaning) for p in parts], ensure_ascii=False)

    def delivered(self, user_id: int, message_id: int, item: SavedPhrase, quota_day: str | None) -> None:
        phrase = item.phrase
        now = time.time()
        # Keep the original NOT NULL column compatible with deployed SQLite volumes.
        with self.db:
            cursor = self.db.execute("""
                INSERT INTO phrases (id, user_id, request_id, ru, thai, phonetic, parts, voice_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, '', ?) ON CONFLICT(user_id, request_id) DO NOTHING
            """, (item.id, user_id, message_id, phrase.ru, phrase.thai, phrase.phonetic,
                  self._parts_json(phrase.parts), now))
            if cursor.rowcount and item.steps:
                self.db.executemany("""
                    INSERT INTO phrase_steps (phrase_id, position, ru, thai, phonetic, parts)
                    VALUES (?, ?, ?, ?, ?, ?)
                """, [(item.id, index, step.ru, step.thai, step.phonetic, self._parts_json(step.parts))
                      for index, step in enumerate(item.steps)])
            if cursor.rowcount and quota_day is not None:
                self.db.execute("""
                    INSERT INTO users (id, quota_day, quota_used) VALUES (?, ?, 1)
                    ON CONFLICT(id) DO UPDATE SET
                        quota_used = CASE WHEN quota_day = excluded.quota_day THEN quota_used + 1 ELSE 1 END,
                        quota_day = excluded.quota_day
                """, (user_id, quota_day))
        self._purge(now)

    def phrase(self, user_id: int, phrase_id: str) -> SavedPhrase | None:
        row = self.db.execute("""
            SELECT * FROM phrases WHERE id = ? AND user_id = ? AND created_at > ?
        """, (phrase_id, user_id, time.time() - PHRASE_TTL)).fetchone()
        if row is None:
            return None
        steps = self.db.execute(
            "SELECT ru, thai, phonetic, parts FROM phrase_steps WHERE phrase_id = ? ORDER BY position",
            (phrase_id,),
        )
        return SavedPhrase(row["id"], self._load_phrase(row), tuple(self._load_phrase(step) for step in steps))

    @staticmethod
    def _load_phrase(row: sqlite3.Row) -> Phrase:
        parts = tuple(Part(p, m) for p, m in json.loads(row["parts"]))
        return Phrase(row["ru"], row["thai"], row["phonetic"], parts)

    def set_parts(self, item: SavedPhrase, position: int, parts: tuple[Part, ...]) -> None:
        with self.db:
            if item.steps:
                self.db.execute("UPDATE phrase_steps SET parts = ? WHERE phrase_id = ? AND position = ?",
                                (self._parts_json(parts), item.id, position))
            else:
                self.db.execute("UPDATE phrases SET parts = ? WHERE id = ?", (self._parts_json(parts), item.id))

    def arm_practice(self, user_id: int, phrase_id: str) -> None:
        with self.db:
            self.db.execute("""
                INSERT INTO users (id, practice_id, practice_until) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    practice_id = excluded.practice_id, practice_until = excluded.practice_until
            """, (user_id, phrase_id, time.time() + PRACTICE_TTL))

    def clear_practice(self, user_id: int, message_id: int | None = None) -> None:
        with self.db:
            self.db.execute("""
                UPDATE users SET practice_id = NULL, practice_until = NULL,
                    last_practice_message = COALESCE(?, last_practice_message)
                WHERE id = ? AND practice_id IS NOT NULL
            """, (message_id, user_id))

    def practice(self, user_id: int) -> str | None:
        row = self.db.execute("SELECT practice_id FROM users WHERE id = ?", (user_id,)).fetchone()
        return row["practice_id"] if row else None

    def practice_phrase(self, user_id: int, target: str) -> SavedPhrase | None:
        row = self.db.execute(
            "SELECT practice_until FROM users WHERE id = ? AND practice_id = ?", (user_id, target)
        ).fetchone()
        return self.phrase(user_id, target.partition(":")[0]) if row and row["practice_until"] > time.time() else None
