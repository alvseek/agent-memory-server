"""Postgres schema/migration-runner tests (marked ``postgres``).

These need a running PostgreSQL; they are skipped unless ``MUNNIN_PG_TEST_URL`` is set,
so the default local suite stays SQLite-only and fast (high-wizard decision 5).
"""

from __future__ import annotations

import os

import psycopg
import pytest

from munnin.data_entities import postgres_migrations as pgm

URL = os.getenv("MUNNIN_PG_TEST_URL")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="MUNNIN_PG_TEST_URL not set"),
]


def _fresh_schema(conn: psycopg.Connection) -> None:
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    conn.commit()


def _expected() -> list[str]:
    """The migration files that should run, read from the directory rather than typed.

    A typed pair of them went stale the day a third migration landed, and this job only runs
    with PostgreSQL behind it, so the red sat on ``main`` and masked every later failure."""
    return [m.name for m in pgm.known()]


def test_ensure_schema_creates_tables_indexes_and_fts_column() -> None:
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        ran = pgm.ensure_schema(conn)
        assert ran == _expected()
        with conn.cursor() as cur:
            cur.execute(
                "select tablename from pg_tables where schemaname='public' order by 1"
            )
            tables = {r[0] for r in cur.fetchall()}
            assert {
                "account",
                "user_identity",
                "agent",
                "shared_record",
                "memory_record",
                "migration_history",
            } <= tables
            # The summary column has to be on BOTH record tables: the pair differs by the
            # owner and nothing else, so a column on one and not the other is a bug.
            cur.execute(
                "select table_name from information_schema.columns "
                "where column_name='content_summary' "
                "and table_name in ('memory_record','shared_record') order by 1"
            )
            assert [r[0] for r in cur.fetchall()] == ["memory_record", "shared_record"]
            cur.execute(
                "select data_type from information_schema.columns "
                "where table_name='memory_record' and column_name='search_tsv'"
            )
            assert cur.fetchone() == ("tsvector",)
            cur.execute(
                "select indexname from pg_indexes "
                "where tablename in ('memory_record','shared_record')"
            )
            indexes = {r[0] for r in cur.fetchall()}
            assert {"idx_memory_search", "idx_shared_search"} <= indexes


def test_ensure_schema_is_idempotent() -> None:
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        assert pgm.ensure_schema(conn) == _expected()
        assert pgm.ensure_schema(conn) == []
        assert {m.version: s for m, s in pgm.status(conn)} == {
            m.version: "applied" for m in pgm.known()
        }


def test_generated_tsvector_populates_and_searches() -> None:
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        pgm.ensure_schema(conn)
        with conn.cursor() as cur:
            cur.execute(
                "insert into account(user_id, created_date) values ('u','2026-01-01')"
            )
            cur.execute(
                "insert into agent(user_id, agent_id, created_date) "
                "values ('u','meta','2026-01-01')"
            )
            cur.execute(
                "insert into memory_record"
                "(uuid, user_id, agent_id, record_type, created_date, modified_date,"
                " title, full_content) "
                "values ('x','u','meta','episode','2026-01-01','2026-01-01',"
                " 'Memory note','the store moved to postgres')"
            )
        conn.commit()
        with conn.cursor() as cur:
            cur.execute(
                "select uuid from memory_record "
                "where search_tsv @@ plainto_tsquery('simple', %s)",
                ("postgres",),
            )
            assert cur.fetchone() == ("x",)


def test_the_lesson_migration_only_adds_its_table_to_an_existing_store(monkeypatch) -> None:
    """A store as the previous release left it: its history is recorded, and only 0005 runs."""
    every = pgm.known()
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        with monkeypatch.context() as patch:
            patch.setattr(pgm, "known", lambda: [m for m in every if m.version < "0005"])
            pgm.ensure_schema(conn)
        conn.execute("insert into account(user_id, created_date) values ('u','2026-01-01')")
        conn.commit()

        def columns() -> set[tuple]:
            return set(conn.execute(
                "select table_name, column_name, data_type, is_nullable "
                "from information_schema.columns where table_schema = 'public'"
            ).fetchall())

        before = columns()
        assert pgm.ensure_schema(conn) == ["0005_app_lesson"]
        assert columns() - before == {
            ("app_lesson", "uuid", "text", "NO"),
            ("app_lesson", "user_id", "text", "NO"),
            ("app_lesson", "app", "text", "NO"),
            ("app_lesson", "access", "text", "NO"),
            ("app_lesson", "section", "text", "NO"),
            ("app_lesson", "lesson", "text", "NO"),
            ("app_lesson", "created_date", "text", "NO"),
            ("app_lesson", "deleted_date", "text", "YES"),
        }
        assert before <= columns()
        assert conn.execute("select user_id from account").fetchall() == [("u",)]
