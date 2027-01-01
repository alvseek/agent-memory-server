"""The transport-agnostic memory-service core.

Both adapters (MCP + HTTP) call THIS; it calls the injected repository. No
transport concerns leak in here. Memory operations (awaken, update_episodic,
add_reasoning, ...) land in Phase 5; Phase 4 provides only liveness.
"""

from __future__ import annotations

import hashlib
import re
import uuid as _uuid
from typing import Any, Literal

from munnin import __version__
from munnin.business_services.archive_rule import partition_episodes
from munnin.business_services.episode_page import (
    DEFAULT_MAX_BODY_BYTES,
    PageBody,
    count_groups,
    page_body,
)
from munnin.data_entities.edit_context import TenantConflict, record_revision
from munnin.data_entities.episode_entry import stamped_entry
from munnin.data_entities.memory_record import (
    Agent,
    EpisodeMetadata,
    MemoryRecord,
    RecordType,
    SharedRecord,
    validate_domain,
)
from munnin.data_entities.search_hit import DEFAULT_LIMIT, Filters, GrepHit, SearchHit
from munnin.data_repositories.memory_repository import MemoryRepository

#: How many timestamp groups an awakening carries. The agreed bounded starting context: the
#: newest page of the latest episode at no extra call, with its cursor when more remains.
AWAKEN_BLOCK_LIMIT = 3
AwakenMode = Literal["full", "fresh", "profile"]
#: How an awakening carries reasoning: whole records (the default every existing reader
#: depends on) or one index row per rule, whose body the caller fetches when it needs it.
AwakenReasoning = Literal["bodies", "index"]

#: Write-time ceiling only: legacy summaries remain readable and are never truncated.
CONTENT_SUMMARY_MAX_CHARACTERS = 1_000


def _validate_summary_length(summary: str | None) -> None:
    """Count Unicode code points, not UTF-8 bytes, without changing authored text."""
    if summary is not None and len(summary) > CONTENT_SUMMARY_MAX_CHARACTERS:
        raise ValueError(
            f"content_summary must be at most {CONTENT_SUMMARY_MAX_CHARACTERS} characters; "
            f"received {len(summary)} characters"
        )

#: The record types a browse index reads a ``content_summary`` from: ``episodic_index`` and
#: ``knowledge_index``, the two the awakening hands back as metadata-only listings. Every
#: other type is loaded whole at awakening, and the markdown backend has no artifact to author
#: a one-liner into for them, so requiring one there would ask for data nothing reads.
_SUMMARY_REQUIRED = (RecordType.episode, RecordType.knowledge)


def _whole(r: SharedRecord) -> dict[str, Any]:
    """Always-load section item — full body included."""
    return {
        "uuid": r.uuid,
        "title": r.title,
        "created_date": r.created_date,
        "modified_date": r.modified_date,
        "content": r.full_content,
    }


def _episode(r: SharedRecord | None, page: PageBody | None) -> dict[str, Any] | None:
    """The latest-episode item: a page of the record plus its ``project``, so a caller can
    tell a project-matched episode from the fallback without a second field.

    The body is a page, never the whole rolling document: ``blocks_returned`` /
    ``blocks_total`` say how much of it arrived and a non-null ``next_cursor`` says more
    remains. The two counts measure timestamp groups, not sub-episode headings."""
    if r is None:
        return None
    return {**_whole(r), **page.fields(), "content": page.content, "project": r.project}


def _index(r: SharedRecord) -> dict[str, Any]:
    """Browse section item — metadata only, no body (fetched on demand). Carries
    ``project`` so a caller can pick the episode for a project without loading bodies,
    and ``content_summary`` so the reader can judge whether to fetch one at all."""
    return {
        "uuid": r.uuid,
        "title": r.title,
        "content_summary": r.content_summary,
        "tags": r.tags,
        "project": r.project,
        "created_date": r.created_date,
        "modified_date": r.modified_date,
    }


def _record_metadata(r: SharedRecord) -> dict[str, Any]:
    """Public record metadata, without the body. Omits the
    internal ``id`` (never leaves the store) and ``user_id`` (tenancy-internal).

    ``agent_id`` appears only on agent-owned memory, because only ``MemoryRecord``
    has one. That is what makes a merged result **self-labelling**: a caller reading
    a mixed list can tell fleet memory from an agent's by the field's presence,
    without an envelope to unpack or a sentinel value to recognise."""
    return {
        "uuid": r.uuid,
        **({"agent_id": r.agent_id} if isinstance(r, MemoryRecord) else {}),
        "record_type": r.record_type.value,
        "project": r.project,
        "title": r.title,
        "content_summary": r.content_summary,
        "tags": r.tags,
        "created_date": r.created_date,
        "modified_date": r.modified_date,
        "archived_date": r.archived_date,
    }


def _record(r: SharedRecord) -> dict[str, Any]:
    """Full public record projection, including the body."""
    return {**_record_metadata(r), "content": r.full_content}


def _paged_record(r: SharedRecord, page: PageBody) -> dict[str, Any]:
    """A deliberate single-record read: the record, with ``content`` replaced by one page
    and the three page fields beside it.

    Every type carries the fields, episode or not, so one response shape answers "did I
    receive the whole body?" — and for a non-episode record the answer is always
    ``blocks_total == 1``, because a record that is not an episode is one atomic block.
    """
    return {**_record(r), **page.fields(), "content": page.content}


def _browse(r: SharedRecord, blocks_total: int) -> dict[str, Any]:
    """A browse listing entry: every metadata field a caller filters on, the group count it
    needs to know whether a body is worth fetching, and **no** body.

    ``_record`` minus ``content`` is not this function — keeping them apart is the point, so
    no future edit can hand a listing a body through a shared dict."""
    return {
        "uuid": r.uuid,
        **({"agent_id": r.agent_id} if isinstance(r, MemoryRecord) else {}),
        "record_type": r.record_type.value,
        "project": r.project,
        "title": r.title,
        "content_summary": r.content_summary,
        "tags": r.tags,
        "created_date": r.created_date,
        "modified_date": r.modified_date,
        "archived_date": r.archived_date,
        "blocks_total": blocks_total,
    }


def _hit(h: SearchHit) -> dict[str, Any]:
    """A search result: the record's metadata plus the plain-text excerpt that matched.

    No body and no ``full_content`` — the match is what was asked for, and a caller that
    wants the record reads it by uuid. ``agent_id`` appears only on agent-owned memory, the
    same self-labelling rule the browse projection uses."""
    return {
        "uuid": h.uuid,
        **({"agent_id": h.agent_id} if h.agent_id is not None else {}),
        "record_type": h.record_type.value,
        "project": h.project,
        "title": h.title,
        "content_summary": h.content_summary,
        "tags": h.tags,
        "created_date": h.created_date,
        "modified_date": h.modified_date,
        "archived_date": h.archived_date,
        "snippet": h.snippet,
    }


def _grep_hit(h: GrepHit) -> dict[str, Any]:
    """A regex hit: the record's metadata, the field that matched and its matching line.

    ``entry`` and ``cursor`` are the dated heading above the line in an episode and the
    cursor ``get`` opens that entry at; both are null otherwise. No body, as for ``_hit``."""
    return {
        "uuid": h.uuid,
        **({"agent_id": h.agent_id} if h.agent_id is not None else {}),
        "record_type": h.record_type.value,
        "project": h.project,
        "title": h.title,
        "content_summary": h.content_summary,
        "tags": h.tags,
        "created_date": h.created_date,
        "modified_date": h.modified_date,
        "archived_date": h.archived_date,
        "matched_in": h.matched_in,
        "line": h.line,
        "entry": h.entry,
        "cursor": h.cursor,
    }


def _filters(
    agent_id: str | None,
    record_type: str | None,
    project: str | None,
    tag: str | None,
    include_archived: bool,
) -> Filters:
    """What a search narrows by. ``record_type`` is coerced to the enum, as ``query`` does
    (invalid → ``ValueError``), and an empty one means any type, as there."""
    return Filters(
        agent_id=agent_id,
        record_type=RecordType(record_type) if record_type else None,
        project=project,
        tag=tag,
        include_archived=include_archived,
    )


def _episode_metadata(m: EpisodeMetadata) -> dict[str, Any]:
    """The scan's item shape: what the rule decided on, and nothing it did not read."""
    return {
        "uuid": m.uuid,
        "project": m.project,
        "title": m.title,
        "content_summary": m.content_summary,
        "tags": m.tags,
        "created_date": m.created_date,
        "modified_date": m.modified_date,
    }


def _agent(a: Agent) -> dict[str, Any]:
    """The agent entity's public shape. Carries ``uuid`` where the roster does not: a
    creation response confirms what was actually stored, while the roster stays three
    short fields per agent because whole identities overrun the client's output cap."""
    return {"agent_id": a.agent_id, "name": a.name, "role": a.role, "uuid": a.uuid}


#: A reasoning pattern's compression-survival capsule: everything after its final marker,
#: to the end of the body. Anchored at the end on purpose — the template puts the marker
#: last, and text appended after it is not part of the capsule.
_FINAL_CONCLUSION = re.compile(r"\*\*Final Conclusion\*\*:\s*(.*)\Z", re.DOTALL)

#: The template's sanctioned opt-out. A rule declaring it says it has no capsule, which
#: is intent, not a defect, so it leaves the block without being reported.
_NONE_DECLARED = "none declared"


def _final_conclusion(body: str) -> str | None:
    """The one line the always-on block keeps for a rule, or ``None`` when it has none."""
    match = _FINAL_CONCLUSION.search(body or "")
    if not match:
        return None
    return " ".join(match.group(1).split()) or None


#: The short name a rule gives itself, on its own line in the body. Rules written before the
#: field existed have none, and their stored title stands in.
_DISPLAY_NAME = re.compile(r"\*\*Display Name\*\*:[ \t]*([^\r\n]*)")


def _display_name(body: str) -> str | None:
    match = _DISPLAY_NAME.search(body or "")
    if not match:
        return None
    return match.group(1).strip() or None


def _reasoning_index_row(r: SharedRecord) -> dict[str, Any]:
    """One reasoning rule as an index row: its record id, a name and its conclusion.

    The conclusion is derived exactly as the always-on block derives it, so a line in the
    installed file and a line in this index cannot disagree. A rule with no usable capsule
    — no marker, a blank one, or the template's ``None declared`` — keeps its row with a
    null conclusion, so it stays visible and fetchable by id instead of disappearing. The
    id is the record's own, never the UUID a body may state, because only the record id
    is an address ``get`` accepts."""
    body = r.full_content or ""
    conclusion = _final_conclusion(body)
    if conclusion is not None and conclusion.casefold().startswith(_NONE_DECLARED):
        conclusion = None
    return {
        "uuid": r.uuid,
        "name": _display_name(body) or r.title or r.uuid,
        "conclusion": conclusion,
    }


def _short_id(uuid: str) -> str:
    """The first eight hex characters of a record id: the form rules already use to cite
    each other, and a prefix ``get`` accepts (it takes any unique prefix of six or more)."""
    return uuid.replace("-", "").lower()[:8]


def _rule_heading(record: SharedRecord) -> str:
    """A rule's heading in the always-on block: its title with its record id in brackets,
    so a body stays fetchable from the installed file alone, after compaction has removed
    every tool result. An untitled rule already shows its id as the heading."""
    if not record.title:
        return record.uuid
    return f"{record.title} ({_short_id(record.uuid)})"


def _anchor_hash(content: str) -> str:
    """The short hash that an installed always-on file is compared by."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]


def _permanent_layer_projection(shared: list[SharedRecord]) -> tuple[str, str, list[str]]:
    """The permanent layer's block, derived from records: ``(content, version, skipped)``.

    The universal RAS triggers come first, in the store's insertion order, which preserves
    the order the source file authored them in. Then one entry per reasoning record, in
    authoring order: the stored title as a heading, and the rule's ``Final Conclusion`` as
    the paragraph under it. A reasoning record tagged ``full_anchor`` contributes its
    complete Markdown body instead, without adding a heading or folding whitespace.

    A rule with no capsule is left out and named in ``skipped``: dropping it silently
    would remove it from the always-on layer with nothing to notice. ``None declared`` is
    the template's explicit opt-out and is left out without a report.

    ``version`` is the newest ``modified_date`` among the records the block includes, so it
    moves when a rule is edited instead of being typed by hand. ``hash`` stays over the
    assembled text, which is what tells a stale local copy from a current one."""
    ras = sorted(
        (r for r in shared if r.record_type is RecordType.ras), key=lambda r: r.id or 0
    )
    rules = sorted(
        (r for r in shared if r.record_type is RecordType.reasoning),
        key=lambda r: (r.created_date or "", r.id or 0),
    )

    parts: list[str] = []
    included: list[SharedRecord] = []
    skipped: list[str] = []

    for record in ras:
        body = (record.full_content or "").strip()
        if body:
            parts.append(body)
            included.append(record)

    for record in rules:
        if "full_anchor" in record.tags:
            body = record.full_content or ""
            if body.strip():
                parts.append(body)
                included.append(record)
            else:
                skipped.append(record.title or record.uuid)
            continue
        conclusion = _final_conclusion(record.full_content or "")
        if conclusion is None:
            skipped.append(record.title or record.uuid)
            continue
        if conclusion.casefold().startswith(_NONE_DECLARED):
            continue
        parts.append(f"### {_rule_heading(record)}\n{conclusion}")
        included.append(record)

    version = max(
        (r.modified_date or r.created_date or "" for r in included), default=""
    )
    return "\n\n".join(parts), version[:10], skipped


class MemoryService:
    """Assembly + writes over the store. Constructed with a repository (DI) and the
    server-side ``user_id`` (v1: a constant, never from agent input).

    ``max_body_bytes`` is the content ceiling one page of a record body may reach. It is
    injected rather than read from the environment here: the composition root owns the
    policy, and a service that looked the value up ambiently could not be tested at a
    second setting. Every tenant gets the same policy — it is a transport fact, not data —
    while each service still reaches only its own rows."""

    def __init__(
        self,
        repo: MemoryRepository,
        *,
        user_id: str,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
            raise ValueError("max_body_bytes must be a whole number of bytes")
        if max_body_bytes < 1:
            raise ValueError("max_body_bytes must be a positive number of bytes")
        self._repo = repo
        self._user_id = user_id
        self._max_body_bytes = max_body_bytes

    def health(self) -> dict[str, str]:
        return {"status": "ok", "service": "munnin", "version": __version__}

    def version(self) -> str:
        return __version__

    def _edit_context(self, record: SharedRecord) -> dict[str, str]:
        return {
            "uuid": record.uuid,
            "tenant": self._user_id,
            "revision": record_revision(record),
        }

    def _check_edit_context(
        self, expected_revision: str | None, expected_tenant: str | None
    ) -> bool:
        if expected_revision is None and expected_tenant is None:
            return False
        if not expected_revision or not expected_tenant:
            raise ValueError("expected_revision and expected_tenant must be supplied together")
        # This is a precondition against the authenticated tenant, never a selector.
        if expected_tenant != self._user_id:
            raise TenantConflict("acting account changed; reload before saving")
        return True

    def _guarded_result(self, record: SharedRecord) -> dict[str, Any]:
        return {**_record_metadata(record), "edit_context": self._edit_context(record)}

    def _page_of(
        self,
        record: SharedRecord,
        *,
        cursor: str | None = None,
        limit: int | None = None,
    ) -> PageBody:
        """One page of a record's body under this tenant's configured ceiling.

        Splitting is decided by the **record type**, never by what the text happens to
        contain: only an episode is a rolling document, so an identity or a knowledge body
        keeps its H3 headings and stays one block."""
        return page_body(
            record.full_content or "",
            cursor=cursor,
            limit=limit,
            max_body_bytes=self._max_body_bytes,
            splittable=record.record_type is RecordType.episode,
        )

    def awaken(
        self,
        domain: str,
        caller: dict[str, Any] | None = None,
        *,
        mode: AwakenMode = "full",
        reasoning: AwakenReasoning = "bodies",
    ) -> dict[str, Any]:
        """Load profile and knowledge, then reasoning (fresh/full), then history (full).

        Excluded layers have no keys. Full history is project-blind: the caller selects
        its own project from the index if the newest episode belongs elsewhere.

        ``reasoning`` chooses the form of the two reasoning lanes. ``bodies`` returns whole
        records under ``shared.reasoning`` and ``reasoning``, which is what every existing
        reader renders. ``index`` returns one ``{uuid, name, conclusion}`` row per rule
        under ``shared.reasoning_index`` and ``reasoning_index`` instead, and the body keys
        are absent, so one key never carries two shapes. In profile mode there is no
        reasoning, so the choice changes nothing.

        With the index comes ``shared.anchor_hash``, the hash of ``permanent_layer()``: an
        agent compares it with the one in its installed always-on file and so knows whether
        that copy is old. Only there, because other readers turn every field into a prompt.
        """
        domain = validate_domain(domain)
        if mode not in ("profile", "fresh", "full"):
            raise ValueError(f"unknown awakening mode: {mode}")
        if reasoning not in ("bodies", "index"):
            raise ValueError(f"unknown reasoning form: {reasoning}")

        shared = self._repo.query_shared()
        shared_knowledge = [r for r in shared if r.record_type is RecordType.knowledge]
        shared_ras = [r for r in shared if r.record_type is RecordType.ras]
        # Filtered from the same fetch rather than re-queried — layer i is one round trip.
        profile = next((r for r in shared if r.record_type is RecordType.user_profile), None)

        identity = self._repo.query(agent_id=domain, record_type=RecordType.identity)
        emotional = self._repo.query(agent_id=domain, record_type=RecordType.emotional)

        knowledge_idx = self._repo.query(agent_id=domain, record_type=RecordType.knowledge)
        payload: dict[str, Any] = {
            "agent_id": domain,
            # Who is signed in, when the face knows. Omitted rather than nulled when it
            # does not, so a caller can tell "nobody told us" from "a guest".
            **({"caller": caller} if caller is not None else {}),
            # layer i - always-load for every agent
            "shared": {
                "knowledge_index": [_index(r) for r in shared_knowledge],
                "ras": [_whole(r) for r in shared_ras],
                "user_profile": _whole(profile) if profile else None,
            },
            # layer ii — this agent's identity
            "identity": [_whole(r) for r in identity],
            "emotional": [_whole(r) for r in emotional],
            "knowledge_index": [_index(r) for r in knowledge_idx],
        }
        if mode == "profile":
            return payload

        shared_rules = [r for r in shared if r.record_type is RecordType.reasoning]
        agent_rules = self._repo.query(agent_id=domain, record_type=RecordType.reasoning)
        if reasoning == "index":
            payload["shared"]["reasoning_index"] = [
                _reasoning_index_row(r) for r in shared_rules
            ]
            payload["reasoning_index"] = [_reasoning_index_row(r) for r in agent_rules]
            payload["shared"]["anchor_hash"] = _anchor_hash(_permanent_layer_projection(shared)[0])
        else:
            payload["shared"]["reasoning"] = [_whole(r) for r in shared_rules]
            payload["reasoning"] = [_whole(r) for r in agent_rules]
        if mode == "fresh":
            return payload

        episodes = sorted(
            self._repo.query(agent_id=domain, record_type=RecordType.episode),
            key=lambda r: (r.created_date or "", r.id or 0),
            reverse=True,
        )
        latest = episodes[0] if episodes else None
        payload["episodic_index"] = [_index(r) for r in episodes]
        payload["latest_episode"] = _episode(
            latest, self._page_of(latest, limit=AWAKEN_BLOCK_LIMIT) if latest else None
        )
        return payload

    def permanent_layer(self) -> dict[str, Any]:
        """The always-on permanent layer a client writes into its system prompt.

        Derived, per tenant, from the store's own records: the universal RAS triggers and
        the reasoning lane, projected into one block. This is the slice that must survive
        context compaction, which is why it is assembled here rather than pulled from
        ``awaken`` — ``awaken`` returns the full, perishable layer, and a tool result is
        eaten by compaction.

        Nothing is stored for it and nothing is authored, so there is no second copy to
        drift from the rules, and one tenant's reasoning never reaches another's. ``version``
        and ``hash`` are both derived: the date from the newest record the block includes,
        the hash over the assembled text, so a client can tell a stale local copy from a
        current one. ``skipped`` names any rule left out for having no capsule."""
        content, version, skipped = _permanent_layer_projection(self._repo.query_shared())
        return {
            "version": version,
            "hash": _anchor_hash(content),
            "content": content,
            "skipped": skipped,
        }

    # --- reads (load by id / browse / full-text) ---

    def get(
        self,
        uuid: str,
        *,
        cursor: str | None = None,
        limit: int | None = None,
        include_edit_context: bool = False,
    ) -> dict[str, Any] | None:
        """Load one record by id — the whole body by default, or one page of it.

        A uuid someone chose is a deliberate read, so the default is the whole record, still
        capped by the content ceiling (an unbounded body is what truncates silently). Passing
        ``cursor``/``limit`` asks for a page instead: ``cursor`` is a ``next_cursor`` from a
        previous read and resumes *at* that timestamp group, and ``limit`` counts groups.
        Excludes soft-deleted; ``None`` if absent. An unknown cursor or nonpositive limit
        raises ``ValueError`` rather than falling back to page one.
        """
        r = self._repo.get(uuid)
        if r is None:
            return None
        page = self._page_of(r, cursor=cursor, limit=limit)
        result = _paged_record(r, page)
        if include_edit_context:
            result["edit_context"] = self._edit_context(r)
            body = r.full_content or ""
            result["edit_body"] = {
                "sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
                "characters": len(body),
                "segments": [
                    {"source_start": start, "characters": end - start}
                    for start, end in page.source_segments
                ],
            }
        return result

    def coding_reasoning(self) -> list[dict[str, Any]]:
        """The coding-reasoning lane, loaded whole.

        Fleet memory like ``shared.reasoning``, but only ever on a deliberate ask: ``awaken``
        selects its universal layer by ``record_type is reasoning``, so this lane never
        reaches a chat agent. This reuses ``query_shared``'s type filter rather than adding a
        repository op, because the lane is one record type over a read that already exists."""
        return [
            _whole(r)
            for r in self._repo.query_shared(record_type=RecordType.coding_reasoning)
        ]

    def query(
        self,
        *,
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        include_archived: bool = False,
    ) -> list[dict[str, Any]]:
        """Filter memory by exact field values — metadata only, never bodies.

        A browse answers "which records match, and how big is each one"; a body is a
        deliberate ``get``. ``blocks_total`` is the number of pagination units the body
        holds, derived from the same splitter ``get`` pages with, so a caller can tell a
        one-block document from a thirty-block rolling episode before fetching anything.
        ``record_type`` is a string coerced to the enum (invalid → ``ValueError``). Naming
        an ``agent_id`` reads that agent alone; omitting it also returns fleet-shared
        memory, and those rows carry no ``agent_id`` key."""
        rtype = RecordType(record_type) if record_type else None
        rows = self._repo.query(
            agent_id=agent_id,
            record_type=rtype,
            project=project,
            include_archived=include_archived,
        )
        return [
            _browse(
                r,
                count_groups(
                    r.full_content or "",
                    splittable=r.record_type is RecordType.episode,
                ),
            )
            for r in rows
        ]

    def search(
        self,
        text: str,
        *,
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        tag: str | None = None,
        include_archived: bool = True,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Word search across agent and fleet-shared memory: ``{total, hits}``.

        A *hit* is not a record: the metadata a browse entry carries plus a plain-text
        ``snippet``, and no body. Read the record with ``get`` when the match is worth opening.
        ``total`` counts every match, so a page cut at ``limit`` does not look complete.

        On PostgreSQL a record matches with some of the words, better matches first, in one
        list; on SQLite every word must match and the filters other than ``include_archived``
        are refused (see the repository). Archived rows are included by default; soft-deleted
        rows never surface. Agent hits carry ``agent_id``; fleet hits do not. Bad input raises
        ``ValueError``."""
        page = self._repo.find(
            text,
            filters=_filters(agent_id, record_type, project, tag, include_archived),
            limit=limit,
        )
        return {"total": page.total, "hits": [_hit(h) for h in page.hits]}

    def grep(
        self,
        pattern: str,
        *,
        case_sensitive: bool = False,
        agent_id: str | None = None,
        record_type: str | None = None,
        project: str | None = None,
        tag: str | None = None,
        include_archived: bool = True,
        limit: int = DEFAULT_LIMIT,
    ) -> dict[str, Any]:
        """Regex search over titles, summaries, tags and texts, newest change first:
        ``{total, hits}``, each hit with the line that matched and, for an episode, the dated
        entry and the cursor ``get`` opens it at. PostgreSQL only. An invalid, too long or
        too slow pattern raises a ``ValueError`` whose message never holds the pattern."""
        page = self._repo.grep(
            pattern,
            case_sensitive=case_sensitive,
            filters=_filters(agent_id, record_type, project, tag, include_archived),
            limit=limit,
        )
        return {"total": page.total, "hits": [_grep_hit(h) for h in page.hits]}

    def create_agent(
        self,
        *,
        agent_id: str,
        name: str | None = None,
        role: str | None = None,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        """Bring a new agent into being — the row its memory will point at.

        An agent has to exist before anything can be written for it, so this is the first
        call in creating one, not an optional registration step. Refuses an existing
        domain with ``ValueError`` rather than refreshing it: re-running creation against
        a live agent is a mistake, and overwriting its name silently would be a worse
        answer than an error. ``uuid`` is the agent's own "digital soul" id from its
        identity document — content, not a key."""
        return _agent(
            self._repo.create_agent(
                Agent(
                    user_id="",  # repo stamps server-side
                    agent_id=validate_domain(agent_id),
                    name=name,
                    role=role,
                    uuid=uuid,
                )
            )
        )

    def list_agents(self) -> list[dict[str, Any]]:
        """The fleet roster: every agent domain plus its display name and one-line role.

        A plain column read. Name and role are parsed once, at import, and stored on the
        agent row — so this no longer pulls identity bodies through the service to regex
        them on every request, and no longer runs past the MCP output cap that truncates
        silently. An agent is listed because it has a row, which also means a newly
        created agent with no memory yet appears immediately.

        An agent with no readable identity keeps ``name``/``role`` of ``None`` — the
        caller renders it, never drops it, because absent identity is a finding."""
        return [
            {"agent_id": a.agent_id, "name": a.name, "role": a.role}
            for a in self._repo.list_agents()
        ]

    # --- writes (Edit-tool parity; record assembled server-side) ---

    def insert(
        self,
        *,
        record_type: str,
        content: str,
        content_summary: str | None = None,
        agent_id: str | None = None,
        scope: str = "agent",
        title: str | None = None,
        tags: list[str] | None = None,
        project: str | None = None,
        uuid: str | None = None,
    ) -> dict[str, Any]:
        """Append a new item. Assembles the record server-side (the repo stamps
        ``user_id`` + defaults dates); generates a ``uuid`` if absent. Idempotent upsert
        on ``uuid``.

        ``content_summary`` is required for the types a browse index reads - ``episode`` and
        ``knowledge``: one line saying what the record holds, shown beside its title wherever
        a listing is rendered. It is what a reader decides on before fetching a body, so it is
        authored rather than derived, and a blank one is refused instead of stored as an
        absent answer. Every other type is loaded whole at awakening, so a summary there would
        be data nothing reads. ``edit_metadata`` replaces it when the content it describes
        changes.

        ``scope`` decides which table the row goes to, and it has to be explicit: an
        insert is the one write that chooses *where* — every other write addresses a
        record that already exists, so its uuid answers the question. ``scope="agent"``
        (the default) requires a real kebab ``agent_id``; ``scope="shared"`` forbids one,
        because fleet memory has no owner. Both contradictions raise ``ValueError`` rather
        than guessing, since either guess would put the row in a table the caller did not
        mean. An unknown ``scope``, an invalid domain, or an invalid ``record_type`` also
        raise ``ValueError``.

        A ``scope="shared"`` insert of an agent-only ``record_type`` (an episode, say) is
        refused by the shared table's own CHECK. That check is deliberately not duplicated
        here: the schema is the single enforcer of what fleet memory may contain."""
        if scope not in ("agent", "shared"):
            raise ValueError(f"invalid scope {scope!r}: expected 'agent' or 'shared'")
        rtype = RecordType(record_type)
        _validate_summary_length(content_summary)
        if content_summary is not None and not content_summary.strip():
            raise ValueError(
                "blank content_summary is not a value: leave it off, or clear a stored one "
                "with edit_metadata's clearing."
            )
        if rtype in _SUMMARY_REQUIRED and not content_summary:
            raise ValueError(
                f"content_summary is required for a {rtype.value}: one line saying what the "
                "record holds, which a listing shows beside its title."
            )
        common: dict[str, Any] = {
            "uuid": uuid or _uuid.uuid4().hex,
            "user_id": "",  # repo stamps server-side
            "record_type": rtype,
            "full_content": content,
            "title": title,
            "content_summary": content_summary,
            "tags": tags or [],
            "project": project,
        }
        if scope == "shared":
            if agent_id is not None:
                raise ValueError(
                    "scope='shared' takes no agent_id: fleet memory has no owner"
                )
            return _record(self._repo.insert_shared(SharedRecord(**common)))
        if agent_id is None:
            raise ValueError("scope='agent' requires an agent_id")
        return _record(
            self._repo.insert(
                MemoryRecord(agent_id=validate_domain(agent_id), **common)
            )
        )

    def create_episode(
        self, *, agent_id: str, title: str, entry_title: str, body: str,
        content_summary: str, project: str | None = None, tags: list[str] | None = None,
    ) -> dict[str, Any]:
        if not title.strip():
            raise ValueError("episode title must not be blank")
        return self.insert(
            record_type="episode", agent_id=agent_id, title=title,
            content=stamped_entry(agent_id, entry_title, body), content_summary=content_summary,
            project=project, tags=tags,
        )

    def prepend_episode_entry(
        self, uuid: str, entry_title: str, body: str, content_summary: str,
    ) -> dict[str, Any]:
        _validate_summary_length(content_summary)
        if not content_summary or not content_summary.strip():
            raise ValueError("content_summary is required for an episode entry")
        return _record(self._repo.prepend_episode_entry(uuid, entry_title, body, content_summary))

    def edit(
        self,
        uuid: str,
        old_string: str,
        new_string: str,
        replace_all: bool = False,
        *,
        expected_revision: str | None = None,
        expected_tenant: str | None = None,
    ) -> dict[str, Any]:
        """Targeted string replace inside a record's body (Edit-tool parity). Raises
        ``LookupError`` if missing/deleted, ``ValueError`` if ``old_string`` is absent or
        (without ``replace_all``) ambiguous.

        The body only. Every metadata field is ``edit_metadata``'s business, so a body
        edit and the summary that describes it are two calls: the summary is a claim about
        the body, and the op that owns it is named for that."""
        guarded = self._check_edit_context(expected_revision, expected_tenant)
        record = self._repo.edit(
            uuid, old_string, new_string, replace_all,
            **({"expected_revision": expected_revision} if guarded else {}),
        )
        return self._guarded_result(record) if guarded else _record(record)

    def edit_metadata(
        self,
        uuid: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        project: str | None = None,
        content_summary: str | None = None,
        clearing: list[str] | None = None,
        expected_revision: str | None = None,
        expected_tenant: str | None = None,
    ) -> dict[str, Any]:
        """Change a record's metadata, leaving its body alone.

        Edit ``title``, ``tags``, ``project`` or ``content_summary`` independently of
        body changes. An episode-entry write installs its own summary with its body.

        A field that is not passed keeps its stored value, so this is not a replace and
        never reads the body first. ``clearing`` names fields to remove, written as SQL
        NULL, and it is the only way to unset one: omitting a field means "leave it", and
        for ``project`` a blank string would still read as a project row, because both
        engines filter the corpora on ``project IS NULL``.

        A blank ``title``, ``project`` or ``content_summary`` is refused, the same way a
        blank summary is refused at insert: clearing has a name of its own, so an empty
        value can only arrive by accident. ``tags=[]`` is a value rather than a blank, and
        empties the list.

        Raises ``LookupError`` for a missing or deleted record, and ``ValueError`` when
        nothing would change or ``clearing`` names something that is not one of the four.
        Returns updated metadata only; use ``get`` to retrieve the unchanged body.
        """
        guarded = self._check_edit_context(expected_revision, expected_tenant)
        _validate_summary_length(content_summary)
        for name, value in (
            ("title", title),
            ("project", project),
            ("content_summary", content_summary),
        ):
            if value is not None and not value.strip():
                raise ValueError(
                    f"blank {name} is not a value: name it in `clearing` to remove it"
                )
        record = self._repo.set_fields(
                uuid,
                title=title,
                tags=tags,
                project=project,
                content_summary=content_summary,
                clearing=tuple(clearing or ()),
                **({"expected_revision": expected_revision} if guarded else {}),
            )
        return self._guarded_result(record) if guarded else _record_metadata(record)

    def append(self, uuid: str, text: str) -> dict[str, Any]:
        """Add ``text`` verbatim to the end of a record's body (caller controls
        newlines). Raises ``LookupError`` if missing/deleted."""
        return _record(self._repo.append(uuid, text))

    def prepend(self, uuid: str, text: str) -> dict[str, Any]:
        """Add ``text`` verbatim to the start of a record's body (caller controls
        newlines). Raises ``LookupError`` if missing/deleted."""
        return _record(self._repo.prepend(uuid, text))

    def multi_edit(self, uuid: str, edits: list[dict[str, Any]]) -> dict[str, Any]:
        """Apply a sequence of edits to one record atomically. Each edit is a dict with
        ``old_string`` + ``new_string`` (+ optional ``replace_all``); they apply in order,
        all-or-nothing. Raises ``LookupError`` if missing/deleted, ``ValueError`` if the
        list is empty, an edit is malformed, or an ``old_string`` is absent/ambiguous."""
        try:
            specs = [
                (e["old_string"], e["new_string"], bool(e.get("replace_all", False)))
                for e in edits
            ]
        except (KeyError, TypeError) as exc:
            raise ValueError(
                "each edit needs 'old_string' and 'new_string'"
            ) from exc
        return _record(self._repo.multi_edit(uuid, specs))

    def archive(self, uuid: str) -> dict[str, str]:
        """Retire a record from the hot index (still searchable). Raises ``LookupError`` if
        absent."""
        uuid = self._repo.archive(uuid)
        return {"uuid": uuid, "status": "archived"}

    def soft_delete(self, uuid: str) -> dict[str, str]:
        """Tombstone a record (excluded from all reads). Raises ``LookupError`` if absent."""
        uuid = self._repo.soft_delete(uuid)
        return {"uuid": uuid, "status": "deleted"}

    def archive_memories(
        self, agent_id: str, *, days: int = 30, apply: bool = False
    ) -> dict[str, Any]:
        """Scan one agent's live episodes for themes that may be archived.

        ``apply=False`` is a dry run and writes nothing: it returns the three sets the
        rule produced. ``apply=True`` archives exactly ``auto`` (tagged ``finished`` and
        unprotected) and returns the uuids it archived. ``ask`` is never written here,
        because deciding an aging theme is a per-record judgment, and ``protected`` is
        reported with the reason each row was spared. An agent this account does not
        have raises, because an empty scan would otherwise read as "nothing to do".
        """
        if not 1 <= days <= 3650:
            raise ValueError("days must be between 1 and 3650")
        known = {agent.agent_id for agent in self._repo.list_agents()}
        if agent_id not in known:
            # An unknown agent scans to three empty lists, which reads exactly like
            # "nothing to archive". The store refuses an unknown agent on writes through
            # its foreign key; this read agrees with that rather than inventing an answer.
            raise ValueError(f"no agent {agent_id!r} in this account")
        partition = partition_episodes(
            self._repo.query_episode_metadata(validate_domain(agent_id)), days=days
        )
        archived: list[str] = []
        if apply:
            for row in partition.auto:
                self._repo.archive(row.uuid)
                archived.append(row.uuid)
        return {
            "agent_id": agent_id,
            "days": days,
            "applied": apply,
            "archived": archived,
            "auto": [_episode_metadata(row) for row in partition.auto],
            "ask": [_episode_metadata(row) for row in partition.ask],
            "protected": [
                {**_episode_metadata(row.record), "reason": row.reason}
                for row in partition.protected
            ],
        }

    def unarchive(self, uuid: str) -> dict[str, str]:
        """Return an archived record to the hot index. Raises ``LookupError`` when the
        record is absent or soft-deleted."""
        uuid = self._repo.unarchive(uuid)
        return {"uuid": uuid, "status": "active"}
