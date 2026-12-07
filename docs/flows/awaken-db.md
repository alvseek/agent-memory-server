---
doc_type: flow
flow: "Awaken (DB payload consumption)"
---

# Flow: Awaken (DB payload consumption)

**Trigger**: A DB/Munnin client awakens an agent — MCP `awaken(domain)` tool call, or its HTTP twin `GET /api/awaken?agent_id={domain}`.
**Type**: `sequenceDiagram` — the flow is a multi-participant request/response over time (client → adapter → service → repository → store), which the sequence grammar captures best.
**Participants**: Client (a DB-world agent), MCP/HTTP adapter ([api_mcp/server.py](../../src/munnin/api_mcp/server.py) `awaken` tool · [api_http/api.py](../../src/munnin/api_http/api.py) `/api/awaken`), [MemoryService](../../src/munnin/business_services/memory_service.py) `awaken()`, [MemoryRepository](../../src/munnin/data_repositories/memory_repository.py) → SQLite or PostgreSQL (Valaskjalf).

---

## Diagram

```mermaid
sequenceDiagram
    participant C as Client (DB agent)
    participant A as Adapter (MCP tool / HTTP /api/awaken)
    participant S as MemoryService.awaken()
    participant R as MemoryRepository (SQLite or PostgreSQL · Valaskjalf)

    C->>+A: awaken(domain)
    A->>+S: service.awaken(domain)
    S->>S: validate_domain(domain)

    Note over S,R: all reads are hot-read filtered<br/>(soft-deleted + archived excluded)
    S->>+R: query_shared()
    R-->>-S: shared records (stored bodies remain unchanged)
    S->>S: project shared knowledge to metadata-only knowledge_index
    S->>+R: query(domain, identity / reasoning / emotional)
    R-->>-S: identity-layer records (whole)
    S->>+R: query(domain, knowledge) · query(domain, episode)
    R-->>-S: knowledge index · episode list

    S->>S: sort episodes desc → latest_episode (or None)
    S->>S: page_body(latest, limit=3, max_body_bytes) → 3 timestamp groups + next_cursor
    S-->>-A: payload {shared{reasoning,knowledge_index,ras,user_profile}, identity,<br/>reasoning, emotional, knowledge_index, episodic_index, latest_episode(page)}
    A-->>-C: JSON payload (DATA only)

    Note over C: ⚠ GAP — the awakening PROCESS is NOT in the payload:<br/>Phase 1/Phase 2 flow, sub-agent-read prohibition, report format.<br/>The client must supply it from its own bootstrap.
```

## Steps

1. **Entry** — client calls `awaken(domain)`. MCP: [`awaken` tool](../../src/munnin/api_mcp/server.py) (`server.py:120`). HTTP twin: [`GET /api/awaken`](../../src/munnin/api_http/api.py) (`api.py:175`). Both delegate straight to `service.awaken(domain)`.
2. **Validate** — `MemoryService.awaken()` (`memory_service.py:110`) runs `validate_domain(domain)` (kebab domain, and not the reserved word `shared` — fleet memory is not an agent and has no awaken target of its own).
3. **Layer i — fleet-shared memory** — `repo.query_shared()` supplies `reasoning`, `ras` and a single `user_profile` as whole bodies (with `reasoning="index"`, the rules become `shared.reasoning_index` rows instead — see step 4), but knowledge becomes `shared.knowledge_index`: UUID, title, authored summary, tags, project and dates, without content. A client fetches relevant knowledge deliberately through `get`; an empty index is valid. Fleet memory lives in its own `shared_record` table and is owned by no agent. `ras` holds universal triggers. `user_profile` is `None` when nobody has been asked yet, distinct from a present record with an empty field.
4. **Layer ii — agent identity** — three `repo.query(domain, …)` calls for `identity` / `reasoning` / `emotional`, projected **whole**. The caller's `reasoning` argument chooses the form of both reasoning lanes: `bodies` (the default every existing reader renders) keeps them whole, while `index` replaces them with one `{uuid, name, conclusion}` row per rule under `shared.reasoning_index` and `reasoning_index` — the record id, the rule's Display Name (or its title) and its Final Conclusion line, derived the same way the always-on block derives it — and the client reads a body with `get` when the rule applies. The body keys are then absent, so one key never carries two shapes.
5. **Layer iii — indexes** — `repo.query(domain, knowledge)` → `_index` (metadata only) and `repo.query(domain, episode)` sorted `created_date desc, id desc` → `episodic_index`; `latest_episode` = a **page** of `episodes[0]` via `page_body(..., limit=3, max_body_bytes=config.max_body_bytes)` — up to three timestamp groups, with `blocks_returned`/`blocks_total`/`next_cursor` — or `None` when the agent has no episodes. A record type that is not an episode is never split, so every other body stays one whole block.
6. **Assemble + return** — service returns the payload dict; the adapter serializes it to the client as JSON.
7. **Client processing** — the client renders the 4 layers into working memory. **This is where the gap lives** (see below).

## Preconditions & Notes

- **Preconditions**: the DB was populated by the [importer](../../src/munnin/data_migrations/importer.py) (markdown → records) or by live `insert`s; the `control-files` submodule is *not* needed for `awaken` (it's only needed for served Prompts/Resources).
- **Branches**: `latest_episode` is `None` when the agent has zero episodes (the only branch — no `alt` needed). Deleted + archived rows are excluded at the repository (hot-read), so no filtering branch surfaces in the service.
- **External dependency**: the store backend — SQLite (`data/valaskjalf-memory.db`) or PostgreSQL (`MUNNIN_DB_URL`). The trace stops at the repository boundary.
- **⚠ Process-instruction gap (the reason this doc exists — `[CONFIRM]` intentional-vs-close):**
  - The payload from `MemoryService.awaken()` carries **data only** — the 4 memory layers. It contains **no awakening *process***: the Phase 1 → Phase 2 protocol, the "don't delegate awakening reads to a sub-agent" rule, and the consolidated report format all live in [awaken-agent.md](../../control-files/procedures/awaken-agent.md) + `core-instruction-control-files.md`.
  - Confirmed by code: the [importer](../../src/munnin/data_migrations/importer.py) imports fleet-shared reasoning/knowledge/user-profile + per-agent identity/reasoning/emotional/knowledge/episodes — it **never** imports `core-instruction-control-files.md` or `awaken-agent.md`. Neither is a DB record, so neither reaches the payload: `awaken-agent` is served as a procedure whose process rides in the prompt, and the instruction component is inlined into it ([loader.py](../../src/munnin/content/loader.py)).
  - **Asymmetry vs the markdown fleet**: in the markdown pathway, [awaken-agent.md](../../control-files/procedures/awaken-agent.md) carries **both** the read mechanics *and* the process. In the DB pathway, the `awaken` tool carries the data; the process has no server-side home.
  - **Open decision**: is this intentional (the client's bootstrap owns the awakening process — arguably correct, since "how to process your identity" is client behavior, not stored memory) or a gap to close (e.g. serve the awakening protocol as an MCP Prompt, or add a bootstrap section to the `awaken` payload)?

## Related

- [awaken-agent.md](../../control-files/procedures/awaken-agent.md) — the markdown-pathway awakening procedure (carries data reads *and* process).
- [control-files/docs/flows/awaken-agent.md](../../control-files/docs/flows/awaken-agent.md) — the markdown-pathway awaken flow doc (sibling to this one).
- [loader.py](../../src/munnin/content/loader.py) — the served-content seam; documents why `awaken-agent` + push/pull/refresh are not served.
- ADR-013 (`shared-memory/agent-memory/context/…` / central `docs/adr/2026-08-08-memory-server-db-and-store-ownership.md`) — the DB/transport model this flow realizes.
