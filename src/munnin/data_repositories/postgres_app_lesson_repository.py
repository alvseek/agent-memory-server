"""PostgreSQL implementation of ``AppLessonRepository``, the twin of the SQLite one."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import psycopg
from psycopg.rows import dict_row

from munnin.data_entities.app_lesson import AppLesson, SectionCount
from munnin.data_entities.postgres_migrations import ensure_schema


class PostgresAppLessonRepository:
    """Implements ``AppLessonRepository`` over PostgreSQL."""

    def __init__(self, dsn: str, *, user_id: str) -> None:
        self._dsn = dsn
        self._user_id = user_id
        self._ensured = False

    @contextmanager
    def _conn(self) -> Iterator[psycopg.Connection]:
        conn = psycopg.connect(self._dsn, row_factory=dict_row)
        try:
            if not self._ensured:
                ensure_schema(conn)
                self._ensured = True
            yield conn
            conn.commit()
        finally:
            conn.close()

    def active(self, apps: Sequence[str]) -> list[AppLesson]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT uuid, app, access, section, lesson, created_date FROM app_lesson"
                " WHERE user_id = %s AND app = ANY(%s) AND deleted_date IS NULL"
                " ORDER BY created_date, uuid",
                (self._user_id, list(apps)),
            ).fetchall()
        return [AppLesson(**row) for row in rows]

    def counts(self) -> list[SectionCount]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT app, access, section, COUNT(*) AS count FROM app_lesson"
                " WHERE user_id = %s AND deleted_date IS NULL GROUP BY app, access, section",
                (self._user_id,),
            ).fetchall()
        return [SectionCount(**row) for row in rows]

    def add(self, lesson: AppLesson) -> tuple[AppLesson, bool]:
        place = (lesson.app, lesson.access, lesson.section, lesson.lesson)
        with self._conn() as conn:
            while True:
                # Waits for another connection that is adding the same lesson just now.
                cur = conn.execute(
                    "INSERT INTO app_lesson (uuid, user_id, app, access, section, lesson,"
                    " created_date) VALUES (%s,%s,%s,%s,%s,%s,%s)"
                    " ON CONFLICT (user_id, app, access, section, lesson)"
                    " WHERE deleted_date IS NULL DO NOTHING",
                    (lesson.uuid, self._user_id, *place, lesson.created_date),
                )
                if cur.rowcount == 1:
                    return lesson, True
                row = conn.execute(
                    "SELECT uuid, app, access, section, lesson, created_date FROM app_lesson"
                    " WHERE user_id = %s AND app = %s AND access = %s AND section = %s"
                    " AND lesson = %s AND deleted_date IS NULL",
                    (self._user_id, *place),
                ).fetchone()
                if row is not None:
                    return AppLesson(**row), False
                # It was deleted between the two statements, so the way is free: add it again.

    def delete(self, uuid: str, deleted_date: str) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "UPDATE app_lesson SET deleted_date = COALESCE(deleted_date, %s)"
                " WHERE uuid = %s AND user_id = %s",
                (deleted_date, uuid, self._user_id),
            )
        return cur.rowcount > 0
