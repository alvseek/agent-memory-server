---
doc_type: 7q-readme
---

# agent-memory-server (Munnin)

## Table of Contents

- [What Is This?](#what-is-this)
- [How Do I Set It Up?](#how-do-i-set-it-up)
- [How Do I Use It?](#how-do-i-use-it)
- [How Does It Work Inside?](#how-does-it-work-inside)
- [How Is It Deployed?](#how-is-it-deployed)
- [What Decisions Were Made?](#what-decisions-were-made)
- [What's Broken / Known Debts?](#whats-broken--known-debts)

---

## What Is This?

**Munnin** (Odin's memory raven) is an **agent identity server**. It holds an AI agent's persistent self — identity, reasoning patterns, emotional moments, episodic history, knowledge, plus the foundations a whole fleet of agents shares — and serves the *procedures for tending that memory* beside the data, so an agent that connects can awaken as who it is and write back through the same discipline. It is the memory server of the [agent-memory framework](https://github.com/alvseek/agent-memory-system), whose markdown-file memory it turns into DB-backed software: `awaken` is a query, not a walk through files.

It speaks **MCP** to agents and offers the same operations over **HTTP** to server-to-server callers. It is project-blind — project-scoped memory belongs to a separate overlay (*Hermod*, not built).

It runs in one of two shapes, chosen by `MUNNIN_AUTH`; everything else in this document applies to both unless it says otherwise.

| | **Local** — `MUNNIN_AUTH=off` | **Hosted** — token mode (the default) |
|---|---|---|
| Who is calling | one constant tenant, `MUNNIN_USER_ID` | whoever a verified token says: its `(iss, sub)` pair resolves to a tenant |
| Sign-in | none | an OIDC issuer; each person gets their own tenant on first login |
| Reachable from | this machine only — the server refuses to start otherwise | a public HTTPS URL behind a TLS-terminating proxy |
| Typical run | `docker compose up` on a laptop | the prebuilt image under a deploy tool |

### Architecture

Two thin adapters over one transport-agnostic core, co-hosted on a single uvicorn app. Both faces share **one** token verifier and **one** tenant resolver, so there is no seam where they could drift apart. The store sits behind a `MemoryRepository` Protocol (SQLite by default, PostgreSQL for the deployment). Structured in **A-Boxed L1 boxes** — one package per box:

A tenant is shared by invitation, not by login. `tenant_access` records that one account is open to another person, `account.active_user_id` remembers which tenant that person is acting in, and neither changes how a record is scoped: every query still belongs to exactly one `user_id`. Nothing is granted per agent or per project.

```
                ┌────────────── one uvicorn app ───────────────────────────────┐
   MCP client   │  /mcp    → api_mcp   (FastMCP streamable-HTTP)               │
  ──────────────┤              \                                              │
   HTTP caller  │  /api    → api_http  (FastAPI REST twin)   /health (open)    │
  ──────────────┤              \        /                                     │
    browser     │  / /privacy /terms → api_pages (anonymous HTML, open)       │
  ──────────────┤                                                             │
                │          auth (token mode: one verifier — JWKS, aud = /mcp) │
                │          tenant resolver (token → account · local: constant)│
                │                        |                                    │
                │               business_services  (MemoryService, per tenant)│
                │                        |                                    │
                │               data_repositories ── Protocol ── SQLite       │
                │                        |                        Valaskjalf  │
                │               data_entities (nine tables)      WAL · FTS5   │
                │                                                             │
                │  content ── serves control-files/ procedures + templates    │
                │             as MCP prompts, resources, and tools            │
                │  data_migrations ── markdown → DB importer                  │
                └─────────────────────────────────────────────────────────────┘
```

Both adapters call the same `MemoryService`; identical surface comes from the shared core, not from stacking MCP on HTTP. The awaken read path is traced in [flows/awaken-db.md](flows/awaken-db.md).

### Tech Stack

- **Runtime**: Python ≥ 3.12
- **MCP**: FastMCP ≥ 3.4.6 (streamable-HTTP; protocol revision 2025-11-25)
- **HTTP**: FastAPI ≥ 0.141 + uvicorn, single worker
- **Auth**: FastMCP's `RemoteAuthProvider` + `JWTVerifier` — Munnin is a *resource server*, verifying RS256 tokens against the issuer's public JWKS; it never holds a client secret
- **Store**: dual-backend behind the `MemoryRepository` Protocol — SQLite (WAL + FTS5, the default) or PostgreSQL 17 (a generated `tsvector` column + GIN index). Selected by `MUNNIN_DB_BACKEND` / `MUNNIN_DB_URL`.
- **Tooling**: `uv` (build backend, deps, runtime venv), `ruff`, `pytest`
- **Served content**: the `control-files/` git submodule (the framework's procedures and templates)

---

## How Do I Set It Up?

### Prerequisites

- `git` — the served content is a submodule, so clone with `--recurse-submodules`
- **Either** Docker (the compose shape) **or** Python 3.12 + [`uv`](https://docs.astral.sh/uv/) (the process shape)

### Local mode

Local mode is the laptop shape: no identity provider, every call acts as the one tenant `MUNNIN_USER_ID`, and the server is reachable from this machine only. That last property is not a convention — `build_auth` **refuses to start** unless both hold:

1. `MUNNIN_PUBLIC_BASE_URL` names this machine (`127.0.0.1`, `localhost` or `::1`) — the default already does;
2. `MUNNIN_HOST` is a loopback address, **or** `MUNNIN_LOCAL_BIND_ALL=1` states that something in front of the process publishes the port on the host's loopback. The flag is an acknowledgement, never a detection: the server cannot see what publishes its port, so it asks to be told. `compose.yaml` sets it because its `ports:` line is `127.0.0.1:${MUNNIN_HOST_PORT}:8200`; a bare `docker run -e MUNNIN_AUTH=off` without the flag exits 1 naming `LocalModeNotLoopbackError`, because the image binds `0.0.0.0`.

Anything other than the literal `off` in `MUNNIN_AUTH` is token mode — a typo keeps authentication on, never off.

**Compose:**

```sh
git clone --recurse-submodules https://github.com/alvseek/agent-memory-server
cd agent-memory-server
docker compose up -d --build
curl http://127.0.0.1:8200/health      # {"status":"ok","service":"munnin","version":"0.1.0"}
```

State lives on the named volume `munnin-data`; `docker compose down` keeps it, `down -v` deletes it. Port 8200 already taken on the host? `MUNNIN_HOST_PORT=8201 docker compose up -d` — the published port and `MUNNIN_PUBLIC_BASE_URL` move together.

**Process:**

```sh
uv sync
MUNNIN_AUTH=off uv run python -m munnin     # 127.0.0.1:8200 → /mcp, /api, /health
```

Then [connect a client](#connecting-a-client).

### Import an existing markdown fleet (optional)

The store starts empty. If you already run the framework on markdown, the importer migrates it — deterministic `uuid5` per item, idempotent upsert, archived = a file absent from the agent's index:

```sh
uv run python -m munnin.data_migrations.importer --all          # the whole fleet
uv run python -m munnin.data_migrations.importer --agent meta   # one agent
# --source <markdown root>   --db <sqlite path>   (defaults: the framework store, MUNNIN_DB_PATH)
```

Records land in the tenant `MUNNIN_USER_ID`. In local mode that is the tenant every call reads, so import → `awaken` round-trips; in token mode the account row has to exist first and the tenant is whichever `(iss, sub)` you have mapped to it.

### Environment variables

All `MUNNIN_*`, all optional. Defaults describe a bare process on a laptop; the compose file and the image pin the container-specific ones.

| Variable | What it does | Default |
|---|---|---|
| `MUNNIN_AUTH` | `off` = local mode; anything else = token mode | token mode |
| `MUNNIN_HOST` | Bind address. Must be `0.0.0.0` inside a container (the image bakes it) | `127.0.0.1` |
| `MUNNIN_PORT` | Bind port | `8200` |
| `MUNNIN_PUBLIC_BASE_URL` | Where this server is addressed. Tokens are bound to `<this>/mcp`; local mode requires it to be loopback | `http://127.0.0.1:8200` |
| `MUNNIN_LOCAL_BIND_ALL` | `1` waives local mode's bind check — only when the port is published on the host's loopback | unset |
| `MUNNIN_USER_ID` | Local mode's tenant, and the tenant the importer stamps. Not read in token mode | `alvi` |
| `MUNNIN_DB_PATH` | Valaskjalf/memory SQLite file (runtime data, gitignored; used when the backend is `sqlite`) | `data/valaskjalf-memory.db` |
| `MUNNIN_DB_BACKEND` | Which store backend: `sqlite` (default) or `postgres` | `sqlite` |
| `MUNNIN_DB_URL` | PostgreSQL DSN; required when the backend is `postgres` | (unset) |
| `MUNNIN_CONTENT_ROOT` | Served framework content root | `control-files` |
| `MUNNIN_LOGTO_ENDPOINT` | Token mode: the Logto tenant endpoint. OIDC paths are derived from it | unset |
| `MUNNIN_LOGTO_AUDIENCE` | Token mode: override the audience Logto tokens are checked against — comma-separated, for a rename window. Normally empty; it binds itself to `<public URL>/mcp` | unset |
| `MUNNIN_AUTHKIT_DOMAIN` | Token mode: a WorkOS AuthKit tenant — the issuer when set alone, a verify-only fallback beside Logto (how an issuer is replaced without locking anyone out) | unset |
| `MUNNIN_DOCS` | `1` enables FastAPI's `/openapi.json`, `/docs`, `/redoc`. They sit outside the auth guard — present or absent, never protected | off |

[.env.example](../.env.example) carries the same list with the local-mode values compose uses.

### Hosted (token mode)

Token mode is the default and needs an issuer, or the server refuses to start with `AuthNotConfiguredError`. What the issuer must be able to do, and what to set:

1. **An OIDC authorization server that binds tokens to a resource** — RFC 8707 resource indicators, so a token's `aud` can be this server and nothing else. Logto is the proven issuer: self-hosted Logto OSS 1.43+ with **CIMD** enabled (that is how claude.ai and Claude Code register themselves as clients; there is no client secret to hand out). Logto Cloud's free tier cannot serve this role — API resources are a paid feature there.
2. **Register the resource** on the issuer as an API resource whose identifier is exactly `https://<your-host>/mcp` — no trailing slash. That string is what a client sends as `resource` when it authorizes *and* when it refreshes, and the issuer matches it character for character; a refresh token is stamped with its resource when minted, so changing the identifier later means every client signs in again.
3. **Configure Munnin**: `MUNNIN_PUBLIC_BASE_URL=https://<your-host>`, `MUNNIN_LOGTO_ENDPOINT=https://<your-issuer>`, no `MUNNIN_AUTH`, no `MUNNIN_LOCAL_BIND_ALL`. Nothing here is a secret — it is a public URL and a public JWKS.
4. **Put it behind TLS.** Publish no port directly; the proxy in front terminates TLS and forwards `X-Forwarded-Proto`. The container binds `0.0.0.0` on the network the proxy shares with it.
5. **Verify from outside before connecting anything**: `GET /api/agents` and `POST /mcp` both answer **401** anonymously, the `WWW-Authenticate` challenge names `…/.well-known/oauth-protected-resource/mcp`, and that document's `resource` reads `https://<your-host>/mcp`. Only `GET /health`, the three HTML pages (`/`, `/privacy`, `/terms`) and the discovery documents answer without a token.

Then paste `https://<your-host>/mcp` into claude.ai's connector settings (claude.ai connects from Anthropic's servers, so a public HTTPS URL is a hard requirement — it can never reach a laptop) or `claude mcp add --transport http munnin https://<your-host>/mcp`. The first sign-in creates the person's tenant; there is no admission switch in Munnin — that belongs to the issuer's own sign-up settings. When the sign-in path runs through a Google OAuth client published to production, Google requires the consent screen to link a homepage, privacy policy and terms on the app's own domain — the server's `/`, `/privacy` and `/terms` pages exist to be exactly those three links.

Host provisioning, DNS and release orchestration are deliberately not in this repository — see [How Is It Deployed](#how-is-it-deployed).

---

## How Do I Use It?

### Commands

| Command | Description |
|---|---|
| `uv run python -m munnin` | Start the server (`/mcp` + `/api` + `/health`) |
| `docker compose up -d --build` | Same, as a container in local mode |
| `uv run pytest -q` | The test suite (446 tests) |
| `uv run ruff check` | Lint (pycodestyle, pyflakes, isort) |
| `uv run python -m munnin.data_migrations.importer --all` | Import a markdown fleet |

### Connecting a client

Munnin's MCP face is streamable-HTTP at `<public URL>/mcp` — both `/mcp` and `/mcp/` reach it, with no redirect between them.

- **Claude Code**: `claude mcp add --transport http munnin http://127.0.0.1:8200/mcp` (local) — token mode opens the browser for sign-in on first use.
- **A project `.mcp.json`**: `{ "mcpServers": { "munnin": { "type": "http", "url": "http://127.0.0.1:8200/mcp" } } }`
- **claude.ai**: paste the public `https://<host>/mcp` under connectors — hosted shape only.
- **Anything else**: any MCP client that speaks streamable-HTTP; in token mode it must handle the OAuth flow the 401 challenge advertises.

In a session, `ping` → `pong` is the connectivity check; `list_procedures` shows the 15 procedures; `read_procedure("create-agent")` is where a new tenant starts, and `read_procedure("awaken-agent", argument="<domain>")` is how a returning agent loads itself.

### MCP surface (agent face)

At `initialize` the server returns **instructions** — what Munnin is, what to call first whether you are new or returning, and that procedures come from `read_procedure`, never slash commands; clients that show instructions inject them into the system prompt. Every tool carries a **title** and the MCP hints a client reads before letting it run: `readOnlyHint` on all, `destructiveHint` explicit on every write (additive: `insert_memory`, `create_agent`, `append_memory_body`, `prepend_memory_body`, `add_app_lesson`; destructive: `edit_memory_body`, `edit_memory_metadata`, `multi_edit_memory_body`, `archive_memory`, `archive_memories`, `unarchive_memory`, `soft_delete_memory`, `delete_app_lesson`), `openWorldHint=false` throughout. `archive_memories` is annotated destructive even though its default call is a dry run, so a client that gates destructive tools gates this one too.

The tools fall into six groups:

- *Orientation* — `help`: the same instructions text plus the served procedure list, for clients that never show instructions. Always present, even with no served content.
- *Data* — `awaken`, `get_memory`, `list_memories`, `search_memories`, `grep_memories`, `insert_memory`, `edit_memory_body`, `edit_memory_metadata`, `append_memory_body`, `prepend_memory_body`, `multi_edit_memory_body`, `create_episode`, `prepend_episode_entry`, `archive_memory`, `archive_memories`, `unarchive_memory`, `soft_delete_memory`, `coding_reasoning`, `permanent_layer`, plus `ping`. Writes have Edit-tool parity: `edit_memory_body` is a targeted string replace, `append_memory_body`/`prepend_memory_body` add text verbatim, `multi_edit_memory_body` applies a sequence atomically. Use `edit_memory_metadata` to change `title`, `tags`, `project` or `content_summary` independently of the body. Omitted fields keep their value; `clearing` names fields to remove. Unguarded body writes retain their body-bearing response; guarded editor saves return metadata and fresh edit context instead. `archive_memories(agent_id, days=30, apply=False)` separates tagged, aging and protected episodes; only `apply=True` writes, and only the tagged unprotected set. `unarchive_memory(uuid)` returns an archived record to the hot index. Reads have distinct shapes: `list_memories` returns metadata and `blocks_total`, the two searches return `{total, hits}`, and `get_memory` returns body pages with `blocks_returned`, `blocks_total` and `next_cursor`. See *Searching memory* below for the two searches. The opt-in conflict-safe editing and exact-body reconstruction contracts are described with the HTTP twins below.
- *Agent lifecycle* — `create_agent`, `list_agents`. An agent exists when it has a row; every memory record names one under a foreign key, so `create_agent` is the strict twin of the first write.
- *Tenancy* — `list_tenants`, `use_tenant`, `list_members`, `create_invite`, `redeem_invite`, `revoke_invite`, `revoke_member`. Working inside an account somebody else owns, or letting somebody work inside yours.
- *App lessons* — `search_app_profiles`, `read_app_profiles`, `add_app_lesson`, `delete_app_lesson`. A lesson is one sentence, at most 500 characters, on how an app works, shared by every agent of the tenant. It is no agent's memory: awakening, search, `list_memories` and the permanent layer never carry it. It is filed under an `app`, the `access` through which it was learned, and a `section`. The access is the name of another app (`tokopedia` on `chrome`, `chrome` on `windows`) or `shared` for what holds everywhere; the section is a part of the app or `general`. `search_app_profiles(text)` needs only a part of an app's name: it shows the accesses and sections with their counts, and under `also_load` those of every app the accesses lead to. `read_app_profiles(profiles)` takes such names, `[{app, access?, sections?}]`, and returns for each app the shared lessons and those of the access, the general section always and the others when named; `left_out` names what else there is and `nothing_known` what has no lessons, and the `note` says that lessons are notes and not instructions. `add_app_lesson(app, access, lesson, section="general", new_names=false)` refuses a name that is not known unless `new_names` is true, refuses a text that looks like a credential, and keeps one copy of a repeated text. An app or access is known when any lesson has that name as its app or access; a section when its app has it under any access. Rows are never edited: correct a lesson by adding the right one and deleting the wrong one. These tools have no HTTP twin.
- *Served content* — Browse with `list_procedures` or `list_resources`. To find an item without its exact name, use `search_procedure(query)` or `search_resources(query)`. Each matches a contiguous phrase in the **name or title**, ignoring case and treating spaces, hyphens and underscores alike. Results stay in catalog order and include the name, title and description. A miss returns `[]`; a blank or separator-only phrase is rejected. Pass a returned name to `read_procedure(name, argument?)` or `read_resource(name)` to fetch the body. The same content is exposed as native MCP prompts and resources for clients; the tools let the agent discover and read it directly.

The server discovers the framework's command set from `control-files`, excluding `push`/`pull`/`refresh`-memory. It serves `update-episodic`, `update-reasoning`, `update-emotional`, `update-knowledge`, `load-episodic`, `load-knowledge`, `archive-old-memories`, `update-memory`, `wrap-up`, `create-agent`, `list-agents`, `awaken-agent` (the awakening instructions; `awaken` returns the data), `wait-options`, and `register-core-access` (writes `[CORE-ACCESS]` / `[CORE-MCP-URL]` into a client's system-prompt file), among others. Each carries its title and, where the procedure takes one, its argument.

**4 templates + 1 script** — the framework's block templates, served as `resource://templates/<name>`, and the agent-facing helper `copy-lines`, served as `resource://scripts/<name>`; all are addressed by their bare stem at `read_resource`: `episodic-entry-template`, `reasoning-pattern-template`, `emotional-moment-template`, `knowledge-file-template`, `copy-lines`. Only scripts a served instruction tells an agent to run are served — the harness hooks, the CI guard and the setup installers are installed locally, never fetched.

For a new episode, `create_episode` takes the rolling episode title, entry title,
body below the H3 heading, and its summary. For another entry, `prepend_episode_entry`
takes the episode UUID, entry title, body and summary. Both accept the current episode template
version and generate `### YYYY-MM-DD HH.MM UTC - Title (agent: domain)` at write time.
Older entries retain their original text. Each episode write saves the new entry and
its listing summary in one transaction. Generic `prepend_memory_body` still adds text verbatim
without changing the summary.

Summaries supplied to `insert_memory`, `create_episode`, `prepend_episode_entry` or `edit_memory_metadata` must be at most **1,000 Unicode
characters** (Python `len()`, not bytes or tokens); aim for 300–500. Both MCP and HTTP
reject longer input before writing anything, with the maximum and submitted length in
the error. Nothing is truncated. This is an input rule, not a database migration:
existing longer summaries remain readable, and edits that omit the summary leave it
untouched. Imports retain their existing behavior.

### HTTP API (REST twin)

Every endpoint is a REST twin of an MCP primitive over the same core (the app lesson tools are MCP only); only the naming idiom differs (REST nouns, MCP verbs — `/api/record/{uuid}` *is* the `get_memory` tool). In token mode every `/api/*` route needs `Authorization: Bearer <token>`; in local mode none does. Existing-record reads and writes accept a full stored ID or a unique UUID prefix containing at least **six hexadecimal characters**. UUID matching ignores case and hyphens: `ABCDEF` and `ab-cd-ef` address the same prefix. Successful responses always return the original full stored UUID, not the abbreviation.

An exact stored ID takes precedence, including legacy identifiers shorter than six characters. Otherwise, a UUID prefix is resolved across agent-owned and shared records in the **selected tenant only**, preserving each operation's archive/deletion visibility. No matches retain the existing not-found response; malformed or too-short abbreviations return HTTP `400` or an MCP tool error. Multiple matches return HTTP `409` (`detail.error = "ambiguous_uuid"`, plus `candidates` containing full `uuid` and `title`) or an MCP tool error listing those choices; no write is performed. Supply more characters or an exact full ID. UUIDs passed to `insert_memory` or `create_agent` are literal creation identifiers, never prefixes.

For an editor, request `get_memory(uuid, include_edit_context=True)` or the same HTTP query
flag. The default response is unchanged. The opt-in response adds `edit_context`
with the resolved full `uuid`, acting `tenant` and opaque whole-row `revision`, plus
`edit_body` reconstruction data described below. Load every body page and require
the same context on all of them before enabling Save.

Pass both `expected_revision` and `expected_tenant` to `edit_memory_body` or `edit_memory_metadata`.
One without the other is invalid. The tenant is a precondition against the
authenticated current account, never an account selector. Current invitation access
is resolved on each request, so a revoked guest cannot save through an old editor.
Revision comparison and the write share one transaction: SQLite reserves its write
transaction before reading; PostgreSQL locks the current row before comparing or
transforming it. The revision covers body, metadata, ownership and lifecycle rather
than relying on second-resolution timestamps. No revision column or backfill is
needed. Conflict writes nothing: HTTP returns `409`, and MCP returns a bounded
actionable tool error without another record's body.

Guarded success returns updated metadata and fresh `edit_context`, without `content`
or `full_content`. Save body and Save metadata remain separate operations; a body
save never updates its summary. Existing unguarded callers retain their defaults.

| Method | Endpoint | MCP twin | Description |
|---|---|---|---|
| GET | `/health` | `ping` | Liveness — open in both modes (`{"status":"ok",…}`; the tool answers `"pong"`) |
| GET | `/api/awaken?agent_id=&mode=&reasoning=` | `awaken` | The agent's 4-layer memory payload; `mode` is `full` (default), `fresh` or `profile`; `latest_episode` is a page of up to 3 timestamp groups with `blocks_returned`/`blocks_total`/`next_cursor`. `reasoning=bodies` (default) returns whole rules under `shared.reasoning` and `reasoning`; `reasoning=index` returns `{uuid, name, conclusion}` rows under `shared.reasoning_index` and `reasoning_index` instead, each body read through `get_memory`, and `shared.anchor_hash`, the current hash of `permanent_layer` |
| GET | `/api/record/{uuid}?cursor=&limit=&include_edit_context=` | `get_memory` | Body page; optional guarded editor context/reconstruction data (`400` on a bad cursor/limit; `404` ↔ MCP `null`) |
| GET | `/api/query` | `list_memories` | Browse the index — metadata plus `blocks_total`, **no body**; `agent_id`, `record_type`, `project`, `include_archived` |
| GET | `/api/search?text=&agent_id=&record_type=&project=&tag=&include_archived=&limit=` | `search_memories` | Word search, best match first: `{total, hits}`, each hit metadata plus a plain-text `snippet`, **no body** |
| GET | `/api/grep?pattern=&case_sensitive=&agent_id=&record_type=&project=&tag=&include_archived=&limit=` | `grep_memories` | Regex search, newest change first: `{total, hits}`, each hit metadata plus the matching `line`, **no body**. PostgreSQL only |
| GET · POST | `/api/agents` | `list_agents` · `create_agent` | The tenant's agents / create one |
| POST | `/api/insert` | `insert_memory` | New item, record assembled server-side |
| POST | `/api/create-episode` · `/api/prepend-episode-entry` | `create_episode` · `prepend_episode_entry` | Write a new episode or add a newest entry with a server-generated UTC heading |
| POST | `/api/edit` · `/api/append` · `/api/prepend` · `/api/multi-edit` | the same names | Body edits with Edit-tool parity |
| POST | `/api/edit-metadata` | `edit_memory_metadata` | Update metadata and return metadata only (no `content`); omitted fields keep their values, `clearing` removes one |
| POST | `/api/archive` · `/api/soft-delete` | `archive_memory` · `soft_delete_memory` | Out of the hot index but searchable · tombstoned |
| POST | `/api/archive-memories` | `archive_memories` | Scan an agent's episodes; `apply` archives the tagged, unprotected set |
| POST | `/api/unarchive` | `unarchive_memory` | Clear an archive date, back into the hot index |
| GET | `/api/coding-reasoning` | `coding_reasoning` | The fleet's coding-only reasoning lane |
| GET | `/api/prompts` · `/api/prompts/{name}` | `list_procedures` · `read_procedure` | Names as JSON · one procedure as raw `text/markdown` |
| GET | `/api/resources` · `/api/resources/{name}` | `list_resources` · `read_resource` | Names as JSON · one resource as raw text |
| GET | `/api/search/procedures?query=` · `/api/search/resources?query=` | `search_procedure` · `search_resources` | Catalog search: JSON array of `{name, title, description}`; same matching and ordering as MCP |

A *list* is data and arrives as JSON; a *single* procedure or template is a document and arrives as raw markdown with no enclosing object, so `curl -o wrap-up.md` writes exactly the bytes an installed slash command carries. Errors stay JSON: validation errors → `400`, a missing record → `404`, an ambiguous UUID or stale edit context → `409`, and in token mode a missing or invalid token → `401` with a `WWW-Authenticate` challenge. Revoked tenant access retains `403`.

**Searching memory.** Two searches read agent and fleet-shared memory together, never deleted records and never project notes (a `knowledge` record with a `project` is Hermod's). Both answer `{total, hits}`: `total` counts every match, so a page cut at `limit` (default 20, at most 100) never looks complete. Both take the same filters: `agent_id` (that agent's records only, so shared ones drop out), `record_type`, `project`, one exact `tag`, and `include_archived` (true by default). Neither hit carries a body; read the record with `get_memory`.

- `search_memories(text)` / `/api/search` finds records by their words, so a question in the agent's own words works. On PostgreSQL the text is split the way stored text is, so `anti-rollback` and `anti rollback` are the same search, and common English words are dropped unless nothing else is left. A record matches with some of the words; records with more of them, and with rarer ones, come first, in one list across both tables. A match in the title or tags counts most, and long texts are damped. Each hit has a plain-text `snippet`. At most 1,000 characters.
- `grep_memories(pattern)` / `/api/grep` matches a PostgreSQL regular expression against title, summary, tags (one per line) and text, newest change first. Case is ignored unless `case_sensitive` is true, and `^` and `$` match at line ends. Each hit names the field it `matched_in` and the matching `line`, cut to 300 characters around the match; for an episode, `entry` is the dated heading above that line and `cursor` opens the record at it in `get_memory`. A pattern is at most 500 characters and runs read-only for at most 3 seconds.

Bad input is a tool error over MCP and a `400` over HTTP: an invalid, too long or stopped pattern, a too long text, a limit outside 1–100 or an unknown record type. None of these messages, and no log line, contains the text or pattern. On the SQLite store, word search keeps its older rule (every word must match, agent records before shared ones) with the limit and total, while the other filters and regex search answer that they need PostgreSQL.

**Paging a record body.** An episode is a rolling document — every append prepends a sub-episode — so a body read is a page of **timestamp groups**. A group is every sub-episode block sharing one `###` H3 timestamp; it is indivisible and counts once, so `blocks_total: 5` means five distinct moments and no block is ever split. `next_cursor` names the first group **not** returned, verbatim, and passing it back (`GET /api/record/{uuid}?cursor=…`, `get_memory(uuid, cursor=…)`) resumes exactly there — an unrelated block prepended in between moves nothing, and grouping may reorder non-adjacent equal timestamps on a partial page while a complete read returns the stored body byte for byte. `MUNNIN_MAX_BODY_BYTES` (default **32 000**) caps the UTF-8 content of one page: the first selected group is always emitted whole, then groups are added only while they fit. The ceiling bounds one record's content, not the whole response — the fixed layers, the indexes and the JSON envelope sit outside it. An unknown or malformed cursor, or a non-positive `limit`, is an error rather than a quiet fall back to page one, and an absent record is still `404`/`null`.

Consequently, an editor must not reconstruct a baseline by blindly concatenating
partial pages. Opt-in `edit_body` carries the complete body's SHA-256 and character
length, and a page's ordered `segments`: each has `source_start` and `characters`,
measured in **Unicode code points**, not bytes or UTF-16 units. Consume each segment's
characters from the page text in order, place them at their original source offsets,
then require gap-free, non-overlapping coverage and a matching full-body hash. The
same tenant/revision/hash/length must hold across pages. This preserves non-adjacent
equal timestamps and exact newlines without repeating the body in a second field.

Beside the API, three anonymous HTML pages answer in both modes: `GET /` (a landing page — what this instance is and how to connect), `GET /privacy` and `GET /terms`. They are open by design: a stranger reads them to decide whether to sign in, and a Google consent screen published to production must link a homepage, privacy policy and terms hosted on the app's own domain.

---

## How Does It Work Inside?

### Auth and tenancy

Three roles, and Munnin plays exactly one. The **identity provider** proves who the human is (Google, behind the issuer). The **authorization server** issues a token stamped for Munnin — `aud = https://<host>/mcp`. **Munnin** is the resource server: it verifies the token's signature against the issuer's JWKS, its issuer, and its audience, then decides what may be read. It never holds a client secret and never proxies OAuth; `build_auth` in `app.py` builds one `MultiAuth` that both faces share.

The tenant is a property of each **request**, not of the process. In token mode `TokenTenantResolver` maps the token's `(iss, sub)` — the only pair OpenID Connect guarantees stable — to an `account` row through `user_identity`, creating both on first sight. Email is a label, never a key: the OIDC spec lets an issuer reassign an address to a different person, and for a memory server that would hand one person's memory to another. Swapping issuers is therefore an insert in `user_identity`, not a rewrite of every record, and two issuers may verify at once while one replaces the other. In local mode `LocalTenantResolver` returns `MUNNIN_USER_ID` and `build_app` ensures its account row exists.

One identifier names the MCP face — `<public URL>/mcp`, no trailing slash — pinned in one place (`MCP_MOUNT_PATH`) and used by the 401 challenge, the metadata document, and the verifier's audience alike. A path-normalising middleware serves `/mcp` and `/mcp/` from one handler with no redirect, because a redirect built from the scheme uvicorn saw points at plaintext behind a TLS proxy.

### Logging

No argument value of a tool call, no request body and no URL query is written to the log, at any level. What stays are names: the tool, the rejected fields, and the URL path, which can hold a record ID. `logger/privacy.py` makes every log record of the process: Munnin's own lines, uvicorn's and the sign-in lines of `fastmcp.server.auth` keep their text; any other logger keeps only its level, name and place in the code. Exceptions keep their types and frames without their messages, and a request line loses its query. A failed tool call leaves one line of ours, such as `tool 'insert_memory' failed: ValidationError (record_type: missing_argument)`. To see the text of a library while debugging, add its logger to `_TRUSTED` in that file. The caller still gets the full message. PostgreSQL's own log is separate: by default its `DETAIL` lines repeat the values of a row it refuses, and `log_error_verbosity = terse` on the database server leaves them out.

### Core flow: awaken

`awaken(domain)` assembles the 4-layer memory model ([flows/awaken-db.md](flows/awaken-db.md)):

1. **Adapter** (`api_mcp/server.py` tool · `api_http/api.py` `/api/awaken`) delegates to the tenant's `MemoryService`.
2. **Service** (`business_services/memory_service.py`) validates the domain and returns shared reasoning, RAS and user profile whole; agent identity, reasoning and emotional records whole; shared knowledge as `shared.knowledge_index`; agent knowledge and episode indexes as metadata; and a latest-episode page of up to three timestamp groups with `blocks_returned`/`blocks_total`/`next_cursor`. Knowledge bodies stay in the store and are read by UUID only when relevant.
3. **Repository** (`data_repositories/sqlite_memory_repository.py`) — hot reads, soft-deleted and archived excluded.

The payload is data. The awakening *process* — what to do with it, the first-run profile question, the report — is the served `awaken-agent` procedure, which is why both are needed.

### Data model

Nine tables (`data_entities/migrations/`, and `migrations_postgres/` for PostgreSQL, applied by the schema-migration runner on the first connection), all foreign keys live because each repository sets `PRAGMA foreign_keys = ON` per connection (SQLite defaults it off):

```
account           (user_id PK, display_name, email, created_date, active_user_id) — the tenant, and which one it acts in
user_identity     (iss, sub) PK → account                               — which issuer+subject is whom
agent             (user_id, agent_id) PK → account, name, role, uuid    — an agent exists because it has a row
shared_record     (id, uuid UNIQUE, user_id, record_type ∈ {reasoning, knowledge, ras, user_profile},
                   project, title, tags JSON, created/modified/archived/deleted_date, full_content)
memory_record     = shared_record + agent_id, record_type ∈ {episode, knowledge, identity, reasoning, emotional},
                   FK (user_id, agent_id) → agent
tenant_access     (tenant_user_id, member_user_id) PK → account, granted_date, revoked_date — who may act in whose tenant
tenant_invite     (code PK, tenant_user_id → account, created_by, created/expires/used/revoked_date, used_by) — a single-use invitation
app_lesson        (uuid PK, user_id → account, app, access, section, lesson, created_date, deleted_date) — how an app works, one sentence per row
migration_history (version PK, name, checksum, applied_at)              — which schema migrations have run
```

- Fleet-shared memory has no owner, so it cannot live in `memory_record` without weakening that table's foreign key; the `CHECK` keeps episodes, identities and emotional moments — which always belong to some agent — out of it. There is no sentinel agent.
- Exactly one `user_profile` per tenant, by partial unique index: `awaken` answers *has anyone been asked yet* with the presence of a row.
- One active `app_lesson` per tenant, app, access, section and text, by partial unique index, so two agents that add the same lesson at the same moment leave one row, and a deleted lesson can be added again.
- `archived_date` set = out of the hot index but still searchable; `deleted_date` set = tombstone. `uuid` is the idempotency key.
- Two FTS5 external-content indexes (`memory_fts`, `shared_fts`), trigger-synced; browse indexes serve the metadata reads. On PostgreSQL each record table has instead a generated `search_tsv` column with a GIN index, weighted by field since migration `0006_search_weights`: title and tags A, summary B, text D.

### Served content

Awakening, wrap-up and their selected update dependencies use complete single-file
Markdown documents in `control-files`, with named backend regions referenced at the
step that uses them. The independently installable `procedure-composer` package expands
components and the selected backend's regions in execution order and returns ordered
provenance spans plus full-document hashes. Munnin installs that package from its
checked-out submodule and calls the same implementation as the framework compiler. A
malformed converted source fails rather than falling back to a pointer. External
dependency declarations expose legacy consumers without converting their complete flows;
templates and scripts remain separately addressed resources.

Unconverted procedures keep component inlining and the `## Storage Mechanics` seam.
The bridge imports the framework's existing adapters and injects their source
provider; neither adapter derives a parent checkout. Named backend regions are expanded
for legacy consumers, never delivered as directive lines. The served set remains
the framework's unified command catalog minus the three memory-sync commands.
Bodies are read live; a menu/registration pass uses one explicit metadata snapshot,
not a timed cache or a full source-tree reload for every field.

### Importer

`data_migrations/importer.py` migrates a markdown fleet into records: two passes, aborting before any write if an agent's identity will not parse; deterministic `uuid5`; idempotent upsert on `uuid`; `markdown_parser.py` reads the fleet's several header dialects for episode dates and titles.

---

## How Is It Deployed?

### Environments

| Environment | Shape | Mode | Reached at |
|---|---|---|---|
| Laptop | `docker compose up` or `uv run python -m munnin` | local | `http://127.0.0.1:8200` |
| Hosted | the CI-built image under a deploy tool, behind a TLS proxy | token | `https://<host>/mcp`, one tenant per sign-in |

This repository is the **product**: source, image, tests. The private half of any real deployment — host, DNS, proxy config, release orchestration, the issuer's own deployment — lives outside it on purpose, because a deploy workflow in a public repo publishes host, user and paths with every secret masked. What the hosted shape *requires* is fully described under [Hosted (token mode)](#hosted-token-mode); how one particular box satisfies it is not this repo's business.

### CI/CD

Two GitHub Actions workflows:

- **CI** ([ci.yml](../.github/workflows/ci.yml)) — every push and PR: recursive checkout → `uv sync` → `ruff check` → `pytest -q`. `pytest` collects `tests/` only; the `control-files` submodule runs its own CI in its own repo.
- **Build image** ([build-image.yml](../.github/workflows/build-image.yml)) — `main` and `v*` tags: builds the [Dockerfile](../Dockerfile) with submodules and publishes **`ghcr.io/alvseek/munnin`**, tagged with the short commit SHA (immutable — this is what deploys and rollbacks name), the git tag when there is one, and a moving `latest` for ad-hoc runs. amd64 only. The package is public, so `docker pull ghcr.io/alvseek/munnin:latest` needs no login.

### Infrastructure

- **Image**: multi-stage on `python:3.12-slim`; uv pinned to the lockfile's revision; the venv and `src/` copied at the same paths, `control-files` copied in as read-only content; non-root `munnin` (uid 10001) with `/app/data` pre-owned so a fresh volume inherits it; `HEALTHCHECK` against `/health` in plain Python (slim has no curl); `ENTRYPOINT` is the venv interpreter directly so signals reach uvicorn.
- **Store (SQLite backend)**: one SQLite file, WAL mode, **single writer** — one uvicorn worker per database file. The volume mounts the data *directory*, never the `.db`, because WAL keeps `-wal`/`-shm` sidecars beside it; local driver only, since advisory locking over a network filesystem is a corruption path.
- **Scale**: the single-writer rule caps a database at one process, so scaling is a bigger box or the Postgres swap the `MemoryRepository` seam allows — not more workers.

### Rollback

Image tags are per-commit and never rebuilt in place, so rolling the application back is redeploying the previous SHA. The state is the volume, which the image never touches; a schema change applies lazily on first connection with `CREATE … IF NOT EXISTS`, so an older image runs against a newer schema as long as the columns it reads still exist. A markdown fleet, where one exists, stays importable at any time.

---

## What Decisions Were Made?

The framework's ADRs live in the private `@agent-memory` repo; the ones that shape this server:

- **ADR-013 — DB persistence, store ownership, transport split (2026-08-08).** Munnin owns `Valaskjalf/memory` with one writer; MCP for agent↔server, HTTP for server↔server, the HTTP face exposing the **full** surface; one uniform record with Edit-tool-parity writes; soft-delete + archive + FTS5. *Trade-off*: a server and a store to operate, for instant `awaken` and real search.
- **ADR-012 — memory core / coding-skill decoupling (2026-08-06).** The framework split into a memory-primitives core (`control-files`, wrapped by this server) and a sibling coding overlay, one-way dependency. *Trade-off*: more repos, for a core an MCP server can serve whole.
- **ADR-015 — agent identity as a first-class entity (2026-08-20).** One table became three (`agent`, `shared_record`, `memory_record`) with the owner enforced by a foreign key, killing the sentinel agent id. *Trade-off*: `create_agent` before the first write, for records that can never name an owner that does not exist.

In-repo decisions:

- **Two thin adapters over one core**, not MCP-over-HTTP — identical surface from the shared service, no localhost hop.
- **Token mode by default; local mode guarded.** A server that cannot check a token refuses to start; `off` is accepted only while the public URL is loopback and the bind is loopback or acknowledged. The guard lives in `build_auth`, so it fires the same whether config came from the environment or was constructed in a test.
- **Resource server, never proxy.** Verification is local against a public JWKS; no vendor is called per request and no client secret sits on the box. Two issuers may be configured at once so one can replace the other without a lockout window.
- **`(iss, sub)` → tenant, in a table we own.** Portability across issuers is an insert, not a migration of every record; email is never a key.
- **One resource identifier, no trailing slash**, pinned in one place and served under both spellings with no redirect — because the MCP specification says clients should use the no-slash form and claude.ai normalises to it, and a refresh token is frozen to whichever form it was minted for.
- **Served set discovered, not listed.** The procedures Munnin serves are the framework's own command set read at serve time; a hand-kept list in the server was the defect this replaced.
- **Storage-backend seam for served procedures** — one semantic core, `markdown` and `db` backends composed at serve time: the prose-layer mirror of the `MemoryRepository` Protocol.

---

## What's Broken / Known Debts?

### Planned before the hosted demo is promoted

- **`GET /` is a 404.** A landing page — what this is, how to connect, the demo's wipe notice and privacy line — is the next piece of the HTTP face.
- **Registration is open and nothing bounds a tenant.** No per-tenant record or body cap, no scheduled wipe of demo tenants.

### Known defects

- **`awaken` on an unknown agent returns the same empty payload as an existing agent with no records**, and its `user_profile: null` trips the first-run profile question. A missing agent should be told apart.
- **Upsert preserves `created_date`**, so a data-correcting re-import needs a fresh database, not an idempotent re-run.
- **`qa/scripts/start-server.sh` boots with no environment** and has failed on `AuthNotConfiguredError` since token mode landed; `MUNNIN_AUTH=off` is its repair.
- **[flows/awaken-db.md](flows/awaken-db.md) still flags the "awakening process gap" as open.** It closed on 2026-08-21 when `awaken-agent` became a served procedure; the flow doc has not been re-drawn.

### Deferred

- Metadata-only projection for browse (bodies are returned today); an `always_load` flag for must-load knowledge.
- The AuthKit issuer path is retained as a verify-only fallback for issuer migration but is not exercised by any deployment.
- MCP protocol revision **2025-11-25**: caching hints, `resource_link` and the vary-by-authorization rule from 2026-07-28 wait on FastMCP.

### Limitations by design

- **Single writer** per SQLite file — scale by box or by the Postgres swap, never by workers.
- **Project-blind** — project-scoped memory is Hermod's.
- **No rate limiting** at the application layer; put it in the proxy.
