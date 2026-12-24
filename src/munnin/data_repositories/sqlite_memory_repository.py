"""Munnin's memory repository over SQLite: the shared memory view plus Munnin's migrations."""

from __future__ import annotations

from pathlib import Path

from valaskjalf_memory.sqlite_memory import SqliteMemoryView

from munnin.data_entities.schema_migrations import apply_migrations


class SqliteMemoryRepository(SqliteMemoryView):
    """Implements ``MemoryRepository`` (structural). Migrates the store on first connection."""

    def __init__(self, db_path: Path, *, user_id: str) -> None:
        super().__init__(db_path, user_id=user_id, prepare=apply_migrations)
