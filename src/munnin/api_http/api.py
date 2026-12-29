"""FastAPI adapter — the HTTP face (REST twin of the MCP surface).

Exposes the full memory data-primitive surface over the shared MemoryService core:
``/health`` + ``/api/awaken`` + the generic read/write ops. ``ValueError`` → 400,
``LookupError`` → 404.

Every ``/api`` route sits behind a token. The guard is declared **once** per router, rather
than per handler — a per-handler guard is a list you can forget to add to, and forgetting is
silent. Adding a route to this file therefore guards it by construction, and
``test_route_coverage`` fails if one is ever hung unprotected by mistake.

Two guarded routers, not one, and the split is deliberate. Memory routes resolve the
remembered tenant selection, so a revoked selection makes them refuse. The membership
routes resolve the caller's **home** tenant only, because they are the way out of a
revoked selection: a door that refuses to open until you step out of the room is not an
exit. Which router a route belongs on is therefore a real decision, and the membership
set is the only thing on the home-only one.

The tenant arrives the same way: a dependency verifies the caller, resolves them to a
tenant and hands the handler a service already bound to it. Nothing is stashed in ambient
per-request state, deliberately — the handlers here are synchronous and FastAPI runs them
in a threadpool, so a context variable would be one thread-reuse bug away from serving a
caller somebody else's rows, and it would fail by returning data rather than by raising.

``/health`` is the sole open route on this face, and deliberately so — the deploy's
health gate calls it without a credential, so guarding it would fail the cutover. It
reads nothing from the store, so there is nothing to scope. (The anonymous HTML pages —
landing, privacy, terms — are the other open surface, and they live in ``api_pages`` on
their own router rather than here, so this file's rule stays one sentence: everything
under ``/api`` is guarded.)
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from fastapi.routing import APIRoute
from fastmcp.server.auth import AuthProvider
from pydantic import BaseModel, ConfigDict, Field

from munnin import __version__
from munnin.business_services.identity_service import IdentityService
from munnin.business_services.memory_service import (
    CONTENT_SUMMARY_MAX_CHARACTERS,
    AwakenMode,
    AwakenReasoning,
    MemoryService,
)
from munnin.business_services.service_factory import ServiceFactory
from munnin.business_services.sharing_service import (
    NotOwner,
    NotPermitted,
    SharingError,
    SharingService,
)
from munnin.content.discovery import CatalogKind, EmptyCatalogQuery, catalog_rows
from munnin.content.loader import ContentLoader
from munnin.data_entities.edit_context import EditConflict
from munnin.data_entities.record_reference import (
    AmbiguousRecordReference,
    InvalidRecordReference,
)
from munnin.data_entities.search_hit import DEFAULT_LIMIT

_UNAUTHENTICATED = {"WWW-Authenticate": "Bearer"}


class _RecordReferenceRoute(APIRoute):
    """One error translation for every memory route, including reads and lifecycle writes."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await original(request)
            except AmbiguousRecordReference as exc:
                raise HTTPException(status_code=409, detail=exc.detail()) from exc
            except InvalidRecordReference as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except EditConflict as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc

        return handle


class MarkdownResponse(PlainTextResponse):
    """A served document, delivered as its own bytes rather than a JSON field.

    Starlette appends ``; charset=utf-8`` for any ``text/*`` media type.
    """

    media_type = "text/markdown"


class _WriteBody(BaseModel):
    """A request body that refuses fields it does not define.

    Pydantic ignores unknown keys by default, and for a write that turns a caller's mistake
    into a 200 with a silent no-op: a field this op no longer takes, or one belonging to a
    sibling op, is dropped and nothing says so. Every write body inherits this, so the
    mistake becomes a 422 that names the field. The MCP face cannot do the same — the
    transport ignores an undeclared argument before the server ever sees it — which is why
    removing a parameter has to move the served procedure text in the same change.
    """

    model_config = ConfigDict(extra="forbid")


class CreateAgentBody(_WriteBody):
    agent_id: str
    name: str | None = None
    role: str | None = None
    uuid: str | None = None


class InsertBody(_WriteBody):
    record_type: str
    content: str
    content_summary: str | None = Field(
        default=None,
        description="Authored nonblank summary, required for episode and knowledge. "
        f"Maximum {CONTENT_SUMMARY_MAX_CHARACTERS} Unicode characters; "
        "longer input is rejected, never truncated. Aim for 300-500 characters.",
    )
    agent_id: str | None = None
    scope: str = "agent"
    title: str | None = None
    tags: list[str] | None = None
    project: str | None = None
    uuid: str | None = None
    template_version: str | None = None


class EpisodeEntryBody(_WriteBody):
    entry_title: str
    body: str
    content_summary: str
    template_version: str | None = None


class CreateEpisodeBody(EpisodeEntryBody):
    agent_id: str
    title: str
    project: str | None = None
    tags: list[str] | None = None


class PrependEpisodeEntryBody(EpisodeEntryBody):
    uuid: str


class EditBody(_WriteBody):
    uuid: str
    old_string: str
    new_string: str
    replace_all: bool = False
    expected_revision: str | None = None
    expected_tenant: str | None = None


class EditMetadataBody(_WriteBody):
    uuid: str
    title: str | None = None
    tags: list[str] | None = None
    project: str | None = None
    content_summary: str | None = Field(
        default=None,
        description="New nonblank authored summary; omit/null to keep the stored value. "
        f"Maximum {CONTENT_SUMMARY_MAX_CHARACTERS} Unicode characters; "
        "longer input is rejected, never truncated. Aim for 300-500 characters.",
    )
    clearing: list[str] | None = None
    expected_revision: str | None = None
    expected_tenant: str | None = None


class AppendBody(_WriteBody):
    uuid: str
    text: str


class EditOp(_WriteBody):
    old_string: str
    new_string: str
    replace_all: bool = False


class MultiEditBody(_WriteBody):
    uuid: str
    edits: list[EditOp]


class UuidBody(_WriteBody):
    uuid: str


class ArchiveMemoriesBody(_WriteBody):
    agent_id: str
    days: int = 30
    apply: bool = False


class TenantBody(_WriteBody):
    tenant: str | None = None


class InviteBody(_WriteBody):
    days: int = 7


class InviteCodeBody(_WriteBody):
    code: str


class MemberBody(_WriteBody):
    member: str


def build_router(
    factory: ServiceFactory,
    content: ContentLoader | None = None,
    *,
    auth: AuthProvider | None,
    identity: IdentityService,
    local_user_id: str | None = None,
) -> APIRouter:
    """The HTTP face.

    Exactly one of ``auth`` (token mode) and ``local_user_id`` (local mode) must be given,
    and the check below is what keeps an unguarded face unreachable by omission: passing
    neither raises rather than quietly building a router that answers everyone, and
    passing both raises rather than guessing which one decides who the caller is.
    ``identity`` is required in both modes even though only token mode reads it: a
    token-mode router cannot exist without it, and one signature is easier to hold to
    that rule than two.
    """
    if (auth is None) == (local_user_id is None):
        raise ValueError(
            "build_router needs exactly one of auth (token mode) or local_user_id (local "
            "mode); neither would leave the HTTP face unguarded, both would leave it "
            "ambiguous who a request acts as"
        )

    async def _home_caller(request: Request) -> str:
        """The tenant this caller's login belongs to, or 401.

        In local mode every request acts as the one configured tenant. Otherwise this
        uses the **same** provider object the MCP face was given. Two independently
        configured verifiers would have to agree with each other forever, with nothing
        reporting the moment they stopped.
        """
        if local_user_id is not None:
            return local_user_id
        if auth is None:
            # Unreachable: the constructor refused a router with neither mode. Kept as a
            # real raise rather than an ``assert`` so it survives ``python -O`` and reads
            # as the invariant it is.
            raise RuntimeError("token-mode router built without a verifier")
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            raise HTTPException(401, "missing bearer token", headers=_UNAUTHENTICATED)
        access = await auth.verify_token(token)
        if access is None:
            raise HTTPException(401, "invalid token", headers=_UNAUTHENTICATED)
        iss, sub = access.claims.get("iss"), access.claims.get("sub")
        if not iss or not sub:
            # Verified, but it names nobody. Choosing a tenant here would be guessing at
            # an identity, which is the failure the (iss, sub) key exists to prevent.
            raise HTTPException(401, "token names no subject", headers=_UNAUTHENTICATED)
        return identity.resolve(
            str(iss),
            str(sub),
            email=access.claims.get("email"),
            display_name=access.claims.get("name"),
        )

    def _caller(home: str = Depends(_home_caller)) -> MemoryService:
        """The tenant this request acts on: the caller's own, or a selection still permitted.

        The factory authorizes the home account for both faces. A revoked selection answers
        403 naming the tenant rather than quietly
        serving the caller's own memory, which would look like a successful request.
        """
        try:
            return factory.for_user(home)
        except NotPermitted as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    def _sharing_service(home: str = Depends(_home_caller)) -> SharingService:
        """The sharing rules for this caller, with the selection they have stored.

        On the home tenant, not the resolved one: the membership routes must stay reachable
        while every memory route is refusing a revoked selection.
        """
        return factory.sharing_for(home)

    def _tenant_service(service: MemoryService = Depends(_caller)) -> MemoryService:
        """A service that can reach this caller's records and no others."""
        return service

    router = APIRouter()
    # Every route below this line is guarded, including the served-content ones: one rule
    # with no exceptions is checkable, and an unauthenticated exception is what produced
    # the hole this work closes.
    api = APIRouter(dependencies=[Depends(_caller)], route_class=_RecordReferenceRoute)

    @router.get("/health")
    def health() -> dict[str, str]:
        # Deliberately tenant-free and deliberately open (decision 17): the deploy's
        # health gate reaches this without a credential, so resolving a caller here would
        # fail the cutover. It reads nothing from the store, so there is nothing to scope.
        return {"status": "ok", "service": "munnin", "version": __version__}

    @api.get("/api/awaken")
    def awaken(
        agent_id: str,
        mode: AwakenMode = "full",
        reasoning: AwakenReasoning = "bodies",
        svc: MemoryService = Depends(_tenant_service),
        sharing: SharingService = Depends(_sharing_service),
    ) -> dict[str, Any]:
        """Profile loads identity and knowledge; fresh adds reasoning; full adds history.
        ``reasoning=index`` returns one ``{uuid, name, conclusion}`` row per rule under
        ``shared.reasoning_index`` and ``reasoning_index`` in place of the whole rules under
        ``shared.reasoning`` and ``reasoning``; it changes nothing in profile mode.
        Project-blind:
        no project is accepted or resolved, and ``latest_episode`` is the newest episode
        overall; the returned index carries ``project`` on every entry so a caller selects.
        ``latest_episode`` is a page of up to three timestamp groups with
        ``blocks_returned``/``blocks_total``/``next_cursor``. Shared knowledge is metadata
        under ``shared.knowledge_index``; agent knowledge is also index-only.
        Read relevant bodies through /api/record/{uuid}, not by preloading the directory.
        ``caller`` names the person signed in, which is not the account being read when
        they are a guest in it."""
        try:
            return svc.awaken(
                agent_id, caller=sharing.caller_block(), mode=mode, reasoning=reasoning
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/api/coding-reasoning")
    def coding_reasoning(svc: MemoryService = Depends(_tenant_service)) -> list[dict[str, Any]]:
        """The coding-reasoning lane, loaded whole. Deliberately not part of ``/api/awaken``."""
        return svc.coding_reasoning()

    # --- reads ---

    @api.get("/api/record/{uuid}")
    def get_record(
        uuid: str,
        cursor: str | None = None,
        limit: int | None = None,
        include_edit_context: bool = False,
        svc: MemoryService = Depends(_tenant_service),
    ) -> dict[str, Any]:
        """Load one record's body by id — whole by default, or one page of it.

        ``cursor`` is a ``next_cursor`` from a previous read and resumes *at* that timestamp
        group; ``limit`` counts timestamp groups. Every response carries
        ``blocks_returned`` / ``blocks_total`` / ``next_cursor``; a non-null cursor is the only
        signal that more remains. An unknown cursor or a nonpositive limit is a 400.
        include_edit_context adds the resolved UUID, acting tenant and opaque revision;
        require the same context on every page before enabling an editor's Save."""
        try:
            record = svc.get(
                uuid, cursor=cursor, limit=limit, include_edit_context=include_edit_context
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if record is None:
            raise HTTPException(status_code=404, detail=f"record not found: {uuid}")
        return record

    @api.get("/api/query")
    def query(
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        include_archived: bool = False,
        svc: MemoryService = Depends(_tenant_service),
    ) -> list[dict[str, Any]]:
        """Filter memory by exact field values — metadata only, never bodies.
        ``blocks_total`` says how many timestamp groups each record's body holds, and the
        body is one ``GET /api/record/{uuid}`` away. Omitting ``agent_id`` also returns
        fleet-shared memory, whose rows carry no ``agent_id``."""
        try:
            return svc.query(
                agent_id=agent_id,
                record_type=record_type,
                project=project,
                include_archived=include_archived,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/api/search")
    def search(
        text: str,
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        tag: str | None = None,
        include_archived: bool = True,
        limit: int = DEFAULT_LIMIT,
        svc: MemoryService = Depends(_tenant_service),
    ) -> dict[str, Any]:
        """Word search, best match first: ``{total, hits}``, each hit metadata plus a
        plain-text ``snippet``, never a body. Read a hit with ``GET /api/record/{uuid}``. For
        an exact pattern use ``/api/grep``. Bad input is a 400."""
        try:
            return svc.search(
                text,
                agent_id=agent_id,
                record_type=record_type,
                project=project,
                tag=tag,
                include_archived=include_archived,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/api/grep")
    def grep(
        pattern: str,
        case_sensitive: bool = False,
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        tag: str | None = None,
        include_archived: bool = True,
        limit: int = DEFAULT_LIMIT,
        svc: MemoryService = Depends(_tenant_service),
    ) -> dict[str, Any]:
        """Regex search, newest change first: ``{total, hits}``, each hit with the matching
        line and, in an episode, its dated entry and cursor. An invalid, too long or too slow
        pattern, and any request on the SQLite store, is a 400."""
        try:
            return svc.grep(
                pattern,
                case_sensitive=case_sensitive,
                agent_id=agent_id,
                record_type=record_type,
                project=project,
                tag=tag,
                include_archived=include_archived,
                limit=limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/api/agents")
    def list_agents(svc: MemoryService = Depends(_tenant_service)) -> list[dict[str, Any]]:
        """The fleet roster — ``agent_id`` + name + role, metadata only."""
        return svc.list_agents()

    # --- writes ---

    @api.post("/api/agents")
    def create_agent(
        body: CreateAgentBody, svc: MemoryService = Depends(_tenant_service)
    ) -> dict[str, Any]:
        """Create a new agent. 400 if the domain is invalid or already taken — creation
        never overwrites a live agent's identity."""
        try:
            return svc.create_agent(
                agent_id=body.agent_id, name=body.name, role=body.role, uuid=body.uuid
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/insert")
    def insert(body: InsertBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, Any]:
        """Append a new item (record assembled server-side). ``scope="agent"`` (default)
        needs an ``agent_id`` that already exists; ``scope="shared"`` takes none. Gated
        record types (episode|reasoning|emotional|knowledge|coding_reasoning) need the
        ``template_version`` of the template the content was built against — missing or
        stale is a 400."""
        try:
            if content is not None and content.available():
                content.check_template_version(body.record_type, body.template_version)
            return svc.insert(
                agent_id=body.agent_id,
                scope=body.scope,
                record_type=body.record_type,
                content=body.content,
                content_summary=body.content_summary,
                title=body.title,
                tags=body.tags,
                project=body.project,
                uuid=body.uuid,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/create-episode")
    def create_episode(
        body: CreateEpisodeBody,
        svc: MemoryService = Depends(_tenant_service),
    ) -> dict[str, Any]:
        """Create an episode with a server-stamped UTC heading above its first entry body."""
        try:
            if content is not None and content.available():
                content.check_template_version("episode", body.template_version)
            return svc.create_episode(**body.model_dump(exclude={"template_version"}))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/prepend-episode-entry")
    def prepend_episode_entry(
        body: PrependEpisodeEntryBody,
        svc: MemoryService = Depends(_tenant_service),
    ) -> dict[str, Any]:
        """Save the UTC-stamped entry and its listing summary in one transaction."""
        try:
            if content is not None and content.available():
                content.check_template_version("episode", body.template_version)
            return svc.prepend_episode_entry(
                body.uuid, body.entry_title, body.body, body.content_summary
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/edit")
    def edit(body: EditBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, Any]:
        """Targeted string replace inside a record's body (Edit-tool parity). The body
        only; a summary change goes to ``/api/edit-metadata``. Both expected_revision and
        expected_tenant enable a transactional guarded save returning metadata/edit_context
        without a body. Omit both for the existing response. Conflict is HTTP 409."""
        try:
            return svc.edit(
                body.uuid,
                body.old_string,
                body.new_string,
                body.replace_all,
                expected_revision=body.expected_revision,
                expected_tenant=body.expected_tenant,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/edit-metadata")
    def edit_metadata(
        body: EditMetadataBody, svc: MemoryService = Depends(_tenant_service)
    ) -> dict[str, Any]:
        """Change a record's metadata without touching its body. A field left out keeps
        its stored value, ``clearing`` removes one, and ``tags=[]`` empties the list.
        Returns updated metadata only, without content; use get to retrieve the body."""
        try:
            return svc.edit_metadata(
                body.uuid,
                title=body.title,
                tags=body.tags,
                project=body.project,
                content_summary=body.content_summary,
                clearing=body.clearing,
                expected_revision=body.expected_revision,
                expected_tenant=body.expected_tenant,
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/append")
    def append(body: AppendBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, Any]:
        """Add text verbatim to the end of a record's body."""
        try:
            return svc.append(body.uuid, body.text)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/api/prepend")
    def prepend(body: AppendBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, Any]:
        """Add text verbatim to the start of a record's body."""
        try:
            return svc.prepend(body.uuid, body.text)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/api/multi-edit")
    def multi_edit(
        body: MultiEditBody, svc: MemoryService = Depends(_tenant_service)
    ) -> dict[str, Any]:
        """Apply a sequence of edits to one record atomically (all-or-nothing)."""
        try:
            return svc.multi_edit(body.uuid, [op.model_dump() for op in body.edits])
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/archive")
    def archive(body: UuidBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, str]:
        """Retire a record from the hot index (still searchable)."""
        try:
            return svc.archive(body.uuid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/api/archive-memories")
    def archive_memories(
        body: ArchiveMemoriesBody, svc: MemoryService = Depends(_tenant_service)
    ) -> dict[str, Any]:
        """Scan an agent's episodes; ``apply`` archives the tagged, unprotected set."""
        try:
            return svc.archive_memories(body.agent_id, days=body.days, apply=body.apply)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.post("/api/unarchive")
    def unarchive(body: UuidBody, svc: MemoryService = Depends(_tenant_service)) -> dict[str, str]:
        """Clear a record's archive date (back in the hot index)."""
        try:
            return svc.unarchive(body.uuid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.post("/api/soft-delete")
    def soft_delete(
        body: UuidBody, svc: MemoryService = Depends(_tenant_service)
    ) -> dict[str, str]:
        """Tombstone a record (excluded from all reads)."""
        try:
            return svc.soft_delete(body.uuid)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # --- served content (twin of the MCP Prompts/Resources) ---
    # The two list endpoints answer with JSON, since a list of names is data. A single
    # prompt or template is a document, so it is returned as raw markdown: an installed
    # slash command and a served Prompt are byte-identical, and that only holds if the
    # bytes reach the caller unwrapped. Errors stay JSON — FastAPI's HTTPException shape.
    #
    # These take no service: framework content is identical for every tenant. They are
    # still guarded, by the router, because who may *read* the framework is a separate
    # question from whose memory it is (decision 13).

    def _search_catalog(kind: CatalogKind, query: str) -> list[dict[str, str]]:
        try:
            return catalog_rows(content, kind, query)
        except EmptyCatalogQuery as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @api.get("/api/search/procedures")
    def search_procedure(query: str) -> list[dict[str, str]]:
        """Match a phrase in served procedure names or titles and return catalog metadata."""
        return _search_catalog("procedures", query)

    @api.get("/api/search/resources")
    def search_resources(query: str) -> list[dict[str, str]]:
        """Match a phrase in served resource names or titles and return catalog metadata."""
        return _search_catalog("resources", query)

    @api.get("/api/prompts")
    def list_prompts() -> dict[str, list[str]]:
        """List the served memory-procedure prompt names."""
        names = content.list_prompts() if content is not None else []
        return {"prompts": names}

    @api.get("/api/prompts/{name}", response_class=MarkdownResponse)
    def get_prompt(name: str) -> MarkdownResponse:
        """Return a memory procedure composed with the DB storage backend."""
        if content is None:
            raise HTTPException(status_code=404, detail="content not available")
        try:
            return MarkdownResponse(content.get_prompt(name))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @api.get("/api/resources")
    def list_resources() -> dict[str, list[str]]:
        """List the served resource names — templates and agent-facing scripts."""
        names = content.list_resources() if content is not None else []
        return {"resources": names}

    @api.get("/api/resources/{name}", response_class=MarkdownResponse)
    def get_resource(name: str) -> MarkdownResponse:
        """Return a framework resource verbatim — a template or a script."""
        if content is None:
            raise HTTPException(status_code=404, detail="content not available")
        try:
            return MarkdownResponse(content.get_resource(name))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # --- sharing: twin of the MCP membership tools ---
    #
    # These hang on their own guarded router, and the guard is the **home** caller.
    # That is the whole point of it existing separately from ``api``: those routes
    # resolve the remembered selection and refuse a revoked one, while these must
    # keep answering so the caller can switch away. A way out that sits behind the
    # door it opens is not a way out.
    identity_api = APIRouter(dependencies=[Depends(_home_caller)])

    def _sharing_failure(exc: SharingError) -> HTTPException:
        """A refusal a caller can act on: 403 when permission is missing, 400 when the ask is."""
        status = 403 if isinstance(exc, (NotOwner, NotPermitted)) else 400
        return HTTPException(status_code=status, detail=str(exc))

    @identity_api.get("/api/tenants")
    def list_tenants(
        sharing: SharingService = Depends(_sharing_service),
    ) -> list[dict[str, Any]]:
        """Every tenant open to you: your own first, then the ones you were granted."""
        return [
            {
                "user_id": ref.user_id,
                "role": ref.role,
                "label": ref.label,
                "active": ref.active,
                "revoked": ref.revoked,
            }
            for ref in sharing.list_tenants()
        ]

    @identity_api.post("/api/tenants/use")
    def use_tenant(
        body: TenantBody, sharing: SharingService = Depends(_sharing_service)
    ) -> dict[str, Any]:
        """Select the tenant your calls act in. ``null`` returns to your own."""
        try:
            ref = sharing.use_tenant(body.tenant)
        except SharingError as exc:
            raise _sharing_failure(exc) from exc
        return {"user_id": ref.user_id, "role": ref.role, "label": ref.label, "active": True}

    @identity_api.get("/api/members")
    def list_members(
        sharing: SharingService = Depends(_sharing_service),
    ) -> list[dict[str, Any]]:
        """Everyone with access to the tenant you are acting in, the owner included."""
        return sharing.list_members()

    @identity_api.post("/api/invites")
    def create_invite(
        body: InviteBody, sharing: SharingService = Depends(_sharing_service)
    ) -> dict[str, Any]:
        """Mint a single-use code that admits whoever redeems it to this tenant."""
        try:
            invite = sharing.create_invite(body.days)
        except SharingError as exc:
            raise _sharing_failure(exc) from exc
        return {
            "code": invite.code,
            "tenant_user_id": invite.tenant_user_id,
            "created_date": invite.created_date,
            "expires_date": invite.expires_date,
        }

    @identity_api.post("/api/invites/revoke")
    def revoke_invite(
        body: InviteCodeBody, sharing: SharingService = Depends(_sharing_service)
    ) -> dict[str, Any]:
        """Retire a code before it is redeemed."""
        try:
            sharing.revoke_invite(body.code)
        except SharingError as exc:
            raise _sharing_failure(exc) from exc
        return {"code": body.code, "revoked": True}

    @identity_api.post("/api/invites/redeem")
    def redeem_invite(
        body: InviteCodeBody, sharing: SharingService = Depends(_sharing_service)
    ) -> dict[str, Any]:
        """Join the tenant an invitation names, as a guest. Does not switch you into it."""
        try:
            return sharing.redeem(body.code)
        except SharingError as exc:
            raise _sharing_failure(exc) from exc

    @identity_api.post("/api/members/revoke")
    def revoke_member(
        body: MemberBody, sharing: SharingService = Depends(_sharing_service)
    ) -> dict[str, Any]:
        """End somebody's access to the tenant you are acting in, which you must own."""
        try:
            sharing.revoke_member(body.member)
        except SharingError as exc:
            raise _sharing_failure(exc) from exc
        return {"member": body.member, "revoked": True}

    router.include_router(identity_api)
    router.include_router(api)
    return router
