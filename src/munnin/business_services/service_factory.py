"""Build a memory service bound to one tenant and one backend.

The composition root used to construct a single ``MemoryService`` at boot, which meant the
answer to "whose memory is this?" was decided before the first request arrived. This moves
that decision to where it belongs: each caller names its own tenant, and gets a service
that can reach nothing else.

``MemoryService`` keeps its existing constructor — the tenant was always a constructor
argument, it was simply only ever supplied once. Below the repository, the backend is
chosen here: SQLite (the default) or PostgreSQL (the deployed store), both satisfying the
same ``MemoryRepository`` Protocol.

The content loader is deliberately **not** held here. Framework content is identical for
every tenant, so putting it in a per-tenant factory would imply a variation that does not
exist; the adapters take it directly, as they always have.

The sharing repository is held here for the same reason the memory one is: a
``SharingService`` is bound to one caller, and the factory is the one place that knows which
backend that caller's store lives on.
"""

from __future__ import annotations

from pathlib import Path

from valaskjalf_memory.opening import Storage
from valaskjalf_workspace_access import WorkspaceAccess, WorkspaceAccessDenied

from munnin.business_services.episode_page import DEFAULT_MAX_BODY_BYTES
from munnin.business_services.lesson_service import LessonService
from munnin.business_services.memory_service import MemoryService
from munnin.business_services.sharing_service import SharingService, TenantAccessRevoked
from munnin.data_repositories.app_lesson_repository import (
    AppLessonRepository,
    SqliteAppLessonRepository,
)
from munnin.data_repositories.memory_repository import MemoryRepository
from munnin.data_repositories.postgres_app_lesson_repository import PostgresAppLessonRepository
from munnin.data_repositories.postgres_memory_repository import PostgresMemoryRepository
from munnin.data_repositories.sharing_repository import SharingRepository
from munnin.data_repositories.sqlite_memory_repository import SqliteMemoryRepository


class ServiceFactory:
    """Hands out per-tenant services over one store (SQLite or PostgreSQL)."""

    def __init__(
        self,
        db_path: Path,
        *,
        backend: str = "sqlite",
        db_url: str | None = None,
        sharing: SharingRepository | None = None,
        workspace_access: WorkspaceAccess | None = None,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
            raise ValueError("max_body_bytes must be a whole number of bytes")
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be a positive number of bytes")
        self._db_path = Path(db_path)
        self._backend = backend
        self._db_url = db_url
        self._sharing = sharing
        self._workspace_access = workspace_access
        self._max_body_bytes = max_body_bytes
        self._storage = Storage(self._open_service, workspace_access)
        self._lessons = Storage(self._open_lessons, workspace_access)

    def _repository(self, user_id: str) -> MemoryRepository:
        if self._backend == "postgres":
            if not self._db_url:
                raise ValueError("the postgres backend needs a db_url (MUNNIN_DB_URL)")
            return PostgresMemoryRepository(self._db_url, user_id=user_id)
        return SqliteMemoryRepository(self._db_path, user_id=user_id)

    def for_user(self, user_id: str) -> MemoryService:
        """Authorize the home account and bind a service to its selected workspace.

        When workspace access is configured, it is consulted on every call, even when
        the resulting workspace service is already cached. Fixed/local callers can omit it.
        Services are kept per tenant rather than rebuilt per request, for one concrete
        reason: the repository runs the schema migrations on its first connection and then
        remembers, so a fresh instance per request would re-check the migration history on
        every single call. The cached objects hold a path/dsn and a string, so the cost of
        keeping one per tenant is nothing next to that."""
        return self._for_caller(self._storage, user_id)

    def lessons_for(self, user_id: str) -> LessonService:
        """The app lessons of the selected workspace, under the same rule as ``for_user``."""
        return self._for_caller(self._lessons, user_id)

    def _for_caller[View](self, storage: Storage[View], user_id: str) -> View:
        if self._workspace_access is None:
            return storage.for_workspace(user_id)
        try:
            return storage.for_caller(user_id)
        except WorkspaceAccessDenied as exc:
            label = self._sharing.account_label(exc.selected_user_id) if self._sharing else None
            raise TenantAccessRevoked(exc.selected_user_id, label) from exc

    def _for_workspace(self, user_id: str) -> MemoryService:
        """Bind an already-authorized workspace, or a newly-created home for profile seeding."""
        return self._storage.for_workspace(user_id)

    def _open_service(self, user_id: str) -> MemoryService:
        return MemoryService(
            self._repository(user_id),
            user_id=user_id,
            # One policy for every tenant: the ceiling is a property of the transport, not
            # of whose rows are being read, so it is deliberately not per-tenant state.
            max_body_bytes=self._max_body_bytes,
        )

    def _open_lessons(self, user_id: str) -> LessonService:
        repo: AppLessonRepository
        if self._backend == "postgres":
            if not self._db_url:
                raise ValueError("the postgres backend needs a db_url (MUNNIN_DB_URL)")
            repo = PostgresAppLessonRepository(self._db_url, user_id=user_id)
        else:
            repo = SqliteAppLessonRepository(self._db_path, user_id=user_id)
        return LessonService(repo)

    def sharing_for(self, home_user_id: str) -> SharingService:
        """The sharing rules for one caller, with the selection they have stored.

        The selection is read here rather than handed in by the resolver, and that is the
        point: the resolver refuses a revoked selection, while this path must still answer
        so that ``use_tenant`` is reachable and the caller can get out.
        """
        if self._sharing is None:
            raise RuntimeError(
                "this factory was built without a sharing repository, so the membership "
                "tools are not wired"
            )
        return SharingService(
            self._sharing,
            home_user_id=home_user_id,
            selected_user_id=self._sharing.find_active(home_user_id),
        )
