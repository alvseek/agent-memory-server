"""Lessons about apps — the seam and its SQLite implementation.

Bound to one tenant like the memory repository, so no call can name another one. What may be
saved is the lesson service's decision; what lives here is the one rule that needs the
database: an active lesson exists once per app, access and section, also when two connections
add it together.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol

from munnin.data_entities.app_lesson import AppLesson, SectionCount
from munnin.data_entities.schema_migrations import apply_migrations


class AppLessonRepository(Protocol):
    """The active lessons of one tenant."""

    def active(self, apps: Sequence[str]) -> list[AppLesson]:
        """The active lessons of these apps together, oldest first."""
        ...

    def counts(self) -> list[SectionCount]:
        """Every section with an active lesson, in no particular order."""
        ...

    def add(self, lesson: AppLesson) -> tuple[AppLesson, bool]:
        """Store a lesson. Returns the active row and whether this call added it."""
        ...

    def delete(self, uuid: str, deleted_date: str) -> bool:
        """Tombstone a lesson. ``False`` when this tenant has none with that ID; deleting one
        twice keeps the first date."""
        ...


class SqliteAppLessonRepository:
    """The SQLite implementation."""

    def __init__(self, db_path: Path, *, user_id: str) -> None:
        self._db_path = Path(db_path)
        self._user_id = user_id
        self._ensured = False

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        if str(self._db_path) != ":memory:":
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            if not self._ensured:
                apply_migrations(conn)
                self._ensured = True
            yield conn
            conn.commit()
        finally:
            conn.close()

    def active(self, apps: Sequence[str]) -> list[AppLesson]:
        marks = ",".join("?" * len(apps))
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT uuid, app, access, section, lesson, created_date FROM app_lesson"
                f" WHERE user_id = ? AND app IN ({marks}) AND deleted_date IS NULL"
                " ORDER BY created_date, uuid",
                (self._user_id, *apps),
            ).fetchall()
        return [AppLesson(**row) for row in rows]

    def counts(self) -> list[SectionCount]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT app, access, section, COUNT(*) AS count FROM app_lesson"
                " WHERE user_id = ? AND deleted_date IS NULL GROUP BY app, access, section",
                (self._user_id,),
            ).fetchall()
        return [SectionCount(**row) for row in rows]

    def add(self, lesson: AppLesson) -> tuple[AppLesson, bool]:
        place = (lesson.app, lesson.access, lesson.section, lesson.lesson)
        with self._conn() as conn:
            # The insert takes the write lock even when it adds nothing, so the row that was
            # in its way cannot be deleted before it is read.
            cur = conn.execute(
                "INSERT INTO app_lesson (uuid, user_id, app, access, section, lesson, created_date)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT (user_id, app, access, section, lesson)"
                " WHERE deleted_date IS NULL DO NOTHING",
                (lesson.uuid, self._user_id, *place, lesson.created_date),
            )
            if cur.rowcount == 1:
                return lesson, True
            row = conn.execute(
                "SELECT uuid, app, access, section, lesson, created_date FROM app_lesson"
                " WHERE user_id = ? AND app = ? AND access = ? AND section = ? AND lesson = ?"
                " AND deleted_date IS NULL",
                (self._user_id, *place),
            ).fetchone()
        return AppLesson(**row), False

    def delete(self, uuid: str, deleted_date: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE app_lesson SET deleted_date = COALESCE(deleted_date, ?)"
                " WHERE uuid = ? AND user_id = ?",
                (deleted_date, uuid, self._user_id),
            )
        return cur.rowcount > 0
