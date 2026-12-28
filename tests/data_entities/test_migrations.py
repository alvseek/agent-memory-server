"""The schema migration runner — history, ordering, idempotency, and the retrofitted case.

The base schema is applied with ``IF NOT EXISTS``, so a database that already has it is
unaffected; every later migration then runs once on both a fresh and an existing store.
These tests exercise both paths, because the existing-store path is the one the runner
exists for.
"""

from __future__ import annotations

import sqlite3

import pytest

from munnin.data_entities import schema_migrations
from munnin.data_entities.schema_migrations import apply_migrations, known, status


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    return conn


def _base_sql() -> str:
    return next(m for m in known() if m.version == "0001").sql


def _shared_ddl(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT sql FROM sqlite_master WHERE name = 'shared_record'").fetchone()[0]


def _history(conn: sqlite3.Connection) -> set[str]:
    return {r["version"] for r in conn.execute("SELECT version FROM migration_history")}


def test_a_fresh_database_applies_every_migration_and_records_them() -> None:
    conn = _conn()
    ran = apply_migrations(conn)
    assert ran == [m.name for m in known()]
    assert _history(conn) == {m.version for m in known()}


def test_a_fresh_database_admits_ras() -> None:
    """The whole point of 0002: the widened CHECK is present on a new store."""
    conn = _conn()
    apply_migrations(conn)
    conn.execute(
        "INSERT INTO shared_record "
        "(uuid, user_id, record_type, created_date, modified_date, full_content) "
        "VALUES ('s1', 'alvi', 'ras', 'd', 'd', 'body')"
    )  # no CHECK failure
    assert conn.execute("SELECT COUNT(*) FROM shared_record").fetchone()[0] == 1


def test_reapplying_is_a_no_op() -> None:
    conn = _conn()
    apply_migrations(conn)
    assert apply_migrations(conn) == []


def test_an_existing_base_schema_gets_the_ras_migration() -> None:
    """The retrofitted case: an old database carries the base schema and no history. 0001
    is idempotent so it records as a no-op; the later migrations are the ones that change
    anything, and the store ends able to hold `ras` and the coding lane."""
    conn = _conn()
    conn.executescript(_base_sql())  # as an existing store looks before the runner existed
    assert "ras" not in _shared_ddl(conn)
    ran = apply_migrations(conn)
    assert ran == [
        "0001_init",
        "0002_shared_record_ras",
        "0003_record_content_summary",
        "0004_shared_record_coding_reasoning",
        "0005_tenant_sharing",
        "0006_app_lesson",
    ]
    assert "'ras'" in _shared_ddl(conn)
    assert "'coding_reasoning'" in _shared_ddl(conn)
    assert conn.execute("SELECT COUNT(*) FROM migration_history").fetchone()[0] == 6


def test_the_ras_migration_preserves_rows_and_rebuilds_the_fts_index() -> None:
    """A table rebuild that dropped the shared rows, or left the FTS index stale, would
    pass a schema-only check and be worthless."""
    conn = _conn()
    conn.executescript(_base_sql())
    conn.execute(
        "INSERT INTO shared_record "
        "(id, uuid, user_id, record_type, created_date, modified_date, full_content) "
        "VALUES (7, 's1', 'alvi', 'reasoning', 'd', 'd', 'deep thought')"
    )
    conn.commit()
    apply_migrations(conn)
    assert conn.execute("SELECT COUNT(*) FROM shared_record").fetchone()[0] == 1
    hits = conn.execute("SELECT rowid FROM shared_fts WHERE shared_fts MATCH 'thought'").fetchall()
    assert [h[0] for h in hits] == [7]


def test_the_coding_reasoning_migration_preserves_content_summary() -> None:
    """0004 rebuilds `shared_record`, and `content_summary` was added by 0003, after 0002's
    rebuild. A copy of 0002's column list would drop the value on every existing row, which
    a schema-only check cannot see. The migration file is run directly here, on a store
    already at the 0003 shape, so the copy path is what is exercised."""
    conn = _conn()
    for name in ("0001_init", "0002_shared_record_ras", "0003_record_content_summary"):
        conn.executescript(next(m for m in known() if m.name == name).sql)
    conn.execute(
        "INSERT INTO shared_record "
        "(id, uuid, user_id, record_type, created_date, modified_date, full_content, "
        "content_summary) VALUES "
        "(7, 's1', 'alvi', 'reasoning', 'd', 'd', 'deep thought', 'a summary')"
    )
    conn.commit()
    conn.executescript(
        next(m for m in known() if m.name == "0004_shared_record_coding_reasoning").sql
    )
    row = conn.execute("SELECT content_summary FROM shared_record WHERE id = 7").fetchone()
    assert row["content_summary"] == "a summary"


def test_status_reports_pending_then_applied() -> None:
    conn = _conn()
    assert [state for _, state in status(conn)] == ["pending"] * len(known())
    apply_migrations(conn)
    assert [state for _, state in status(conn)] == ["applied"] * len(known())


def test_editing_an_applied_migration_is_refused() -> None:
    """An edited migration must fail loudly: re-running it would silently do nothing,
    which is the exact failure the runner was built to end."""
    conn = _conn()
    apply_migrations(conn)
    conn.execute("UPDATE migration_history SET checksum = 'tampered' WHERE version = '0001'")
    conn.commit()
    with pytest.raises(RuntimeError, match="changed after it was applied"):
        apply_migrations(conn)


def test_the_sharing_migration_upgrades_an_existing_store_without_touching_its_rows() -> None:
    """The retrofit path, which is the one that matters: a live store already holds a
    tenant and its memory, and 0005 adds a column and two tables. The files are run
    directly, in order, on a store at the 0004 shape, so what is exercised is the upgrade
    itself rather than a fresh database that was never at risk."""
    conn = _conn()
    for name in (
        "0001_init",
        "0002_shared_record_ras",
        "0003_record_content_summary",
        "0004_shared_record_coding_reasoning",
    ):
        conn.executescript(next(m for m in known() if m.name == name).sql)
    conn.execute("INSERT INTO account (user_id, created_date) VALUES ('alvi','2026-10-31')")
    conn.execute(
        "INSERT INTO shared_record "
        "(uuid, user_id, record_type, created_date, modified_date, full_content) "
        "VALUES ('s1','alvi','reasoning','d','d','deep thought')"
    )
    conn.commit()

    conn.executescript(next(m for m in known() if m.name == "0005_tenant_sharing").sql)

    active = conn.execute(
        "SELECT active_user_id FROM account WHERE user_id = 'alvi'"
    ).fetchone()[0]
    assert active is None
    assert conn.execute("SELECT COUNT(*) FROM shared_record").fetchone()[0] == 1
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"tenant_access", "tenant_invite"} <= tables


def test_the_lesson_migration_only_adds_its_table_to_an_existing_store(monkeypatch) -> None:
    """A store as the previous release left it: its history is recorded, and only 0006 runs."""
    conn = _conn()
    every = known()
    with monkeypatch.context() as patch:
        patch.setattr(schema_migrations, "known", lambda: [m for m in every if m.version < "0006"])
        apply_migrations(conn)
    conn.execute("INSERT INTO account (user_id, created_date) VALUES ('alvi','2026-12-27')")
    conn.commit()

    def objects() -> dict[str, str]:
        return dict(conn.execute("SELECT name, sql FROM sqlite_master").fetchall())

    before = objects()
    assert apply_migrations(conn) == ["0006_app_lesson"]
    after = objects()
    assert {name: after[name] for name in before} == before
    assert {"app_lesson", "idx_app_lesson_active"} <= set(after) - set(before)
    assert [r["name"] for r in conn.execute("PRAGMA table_info(app_lesson)")] == [
        "uuid", "user_id", "app", "access", "section", "lesson", "created_date", "deleted_date",
    ]
    assert conn.execute("SELECT user_id FROM account").fetchone()[0] == "alvi"
