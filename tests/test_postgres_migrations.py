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
        with monkeypatch.context() as patch:
            patch.setattr(pgm, "known", lambda: [m for m in every if m.version <= "0005"])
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


_RECORDS = (
    # table, uuid, title, tags, summary, text
    ("memory_record", "m1", "Tray anti-rollback", "menu-caching,pystray",
     "the checkmark goes stale", "an episode about keep-awake and standby"),
    ("memory_record", "m2", None, None, None, None),
    ("shared_record", "s1", "Verdict First", "rule", "answer before the reasons",
     "state the verdict, then the evidence"),
)
_ROW = "uuid, title, tags, content_summary, full_content, created_date, modified_date"


def _seed(conn: psycopg.Connection) -> None:
    conn.execute("insert into account(user_id, created_date) values ('u','2026-01-01')")
    conn.execute(
        "insert into agent(user_id, agent_id, created_date) values ('u','meta','2026-01-01')"
    )
    for table, uuid, title, tags, summary, text in _RECORDS:
        owner = ("agent_id, ", "'meta', ") if table == "memory_record" else ("", "")
        kind = "episode" if table == "memory_record" else "reasoning"
        conn.execute(
            f"insert into {table} (uuid, user_id, {owner[0]}record_type, created_date,"
            " modified_date, title, tags, content_summary, full_content) "
            f"values (%s, 'u', {owner[1]}%s, '2026-01-01', '2026-01-02', %s, %s, %s, %s)",
            (uuid, kind, title, tags, summary, text),
        )
    conn.commit()


def _rows(conn: psycopg.Connection) -> dict[str, list[tuple]]:
    return {
        t: conn.execute(f"select {_ROW} from {t} order by uuid").fetchall()
        for t in ("memory_record", "shared_record")
    }


def _found(conn: psycopg.Connection, table: str, query: str) -> list[str]:
    return [r[0] for r in conn.execute(
        f"select uuid from {table} where search_tsv @@ to_tsquery('simple', %s) order by uuid",
        (query,),
    ).fetchall()]


def _assert_weighted_search(conn: psycopg.Connection) -> None:
    """Title and tags are A, the summary B, the text D, each split at non-alphanumerics."""
    assert _found(conn, "memory_record", "anti:A & rollback:A") == ["m1"]
    assert _found(conn, "memory_record", "menu:A & caching:A & pystray:A") == ["m1"]
    assert _found(conn, "memory_record", "checkmark:B & stale:B") == ["m1"]
    assert _found(conn, "memory_record", "keep:D & awake:D & standby:D") == ["m1"]
    # A word is weighted by where it came from, and nowhere else.
    assert _found(conn, "memory_record", "checkmark:AD") == []
    assert _found(conn, "memory_record", "tray:BD") == []
    assert _found(conn, "shared_record", "verdict:A & verdict:D & reasons:B") == ["s1"]
    for table in ("memory_record", "shared_record"):
        generated, kind = conn.execute(
            "select is_generated, data_type from information_schema.columns "
            "where table_name = %s and column_name = 'search_tsv'", (table,)
        ).fetchone()
        assert (generated, kind) == ("ALWAYS", "tsvector")
    indexes = dict(conn.execute(
        "select indexname, indexdef from pg_indexes "
        "where indexname in ('idx_memory_search', 'idx_shared_search')"
    ).fetchall())
    assert set(indexes) == {"idx_memory_search", "idx_shared_search"}
    assert all("USING gin (search_tsv)" in d for d in indexes.values())


def _assert_todays_search_still_answers(conn: psycopg.Connection) -> None:
    """The query the present search sends, and that the previous Munnin version sends."""
    def search(table: str, text: str) -> list[str]:
        return [r[0] for r in conn.execute(
            f"select uuid from {table} where search_tsv @@ plainto_tsquery('simple', %s) "
            "order by ts_rank(search_tsv, plainto_tsquery('simple', %s)) desc, uuid",
            (text, text),
        ).fetchall()]

    assert search("memory_record", "anti rollback") == ["m1"]
    assert search("memory_record", "keep awake standby") == ["m1"]
    assert search("shared_record", "Verdict First") == ["s1"]
    # New: the summary is part of the index.
    assert search("memory_record", "stale checkmark") == ["m1"]
    assert search("shared_record", "reasons") == ["s1"]


def test_the_search_weights_migration_from_an_empty_store() -> None:
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        assert pgm.ensure_schema(conn)[-1] == "0006_search_weights"
        _seed(conn)
        _assert_weighted_search(conn)
        _assert_todays_search_still_answers(conn)
        # Generated, so a later edit is indexed without any other work.
        conn.execute("update memory_record set content_summary = 'zebra' where uuid = 'm2'")
        conn.commit()
        assert _found(conn, "memory_record", "zebra:B") == ["m2"]


def test_the_search_weights_migration_rebuilds_an_existing_store(monkeypatch) -> None:
    """A store at 0005 with records: only 0006 runs, and no record changes but its index."""
    every = pgm.known()
    with psycopg.connect(URL) as conn:
        _fresh_schema(conn)
        with monkeypatch.context() as patch:
            patch.setattr(pgm, "known", lambda: [m for m in every if m.version <= "0005"])
            pgm.ensure_schema(conn)
        _seed(conn)
        # Before: the summary is not searchable and nothing carries a weight.
        assert _found(conn, "memory_record", "checkmark") == []
        assert _found(conn, "memory_record", "tray:A") == []
        before = _rows(conn)

        assert pgm.ensure_schema(conn) == ["0006_search_weights"]
        assert _rows(conn) == before
        _assert_weighted_search(conn)
        _assert_todays_search_still_answers(conn)
        assert pgm.ensure_schema(conn) == []
