"""Munnin's memory repository over PostgreSQL: the shared memory view plus Munnin's migrations."""

from __future__ import annotations

from valaskjalf_memory.postgres_memory import PostgresMemoryView

from munnin.data_entities.postgres_migrations import ensure_schema


class PostgresMemoryRepository(PostgresMemoryView):
    """Implements ``MemoryRepository`` (structural). Migrates the store on first connection."""

    def __init__(self, dsn: str, *, user_id: str) -> None:
        super().__init__(dsn, user_id=user_id, prepare=ensure_schema)
