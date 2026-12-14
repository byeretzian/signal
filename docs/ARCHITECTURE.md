# Architecture

## Context

Signal must answer natural-language music questions without delegating numerical truth to an LLM.
Milestone 1 proves the central execution loop while keeping local setup and failure diagnosis simple.

```mermaid
flowchart LR
    Web[Operator web app] --> API[FastAPI and LangGraph]
    API --> Tools[Typed catalog and deterministic analytics]
    MB[MusicBrainz] --> Tools
    Tools --> DB[(PostgreSQL)]

    LB[ListenBrainz] --> Collect[Scheduled collector]
    Collect -->|Snapshots and queued runs| DB
    DB --> Draft[Draft worker]
    Tools -->|Growth and freshness evidence| Draft
    Draft -->|Draft and attempt history| DB
    Reviewer[Human reviewer] -->|Approve exact draft hash| DB
    DB --> Publisher[Publisher and undo]
    Publisher -->|Publication| DB
    DB -->|Read-only build| Pages[Public GitHub Pages watchlist]
```

Production collection and the Pages build use GitHub Actions and Neon. The operator app can run
locally. The [Cloud Run runbook](../infrastructure/cloud-run/README.md) documents another deployment
of the same worker commands. The attempt-history path is verified by the local PostgreSQL walkthrough.

## Decisions

### Modular monolith first

Directories named `services` are domain boundaries, not independent deployments. FastAPI assembles
them in one process. This preserves simple database transactions, a fast test loop, and one local
debugging surface. A boundary should become a service only when scaling or ownership evidence calls
for it.

### Provider-neutral domain

`ArtistMetadataProvider`, `ReleaseMetadataProvider`, and `ListeningMetricsProvider` protocols return
Pydantic normalized models. Provider wire models and response quirks stay inside their adapters.
Provider identifiers have their own relational tables instead of provider-named columns.

### Explicit imports

Artist search is a read-only GET. Persistence is an explicit POST using a selected MusicBrainz ID.
This avoids surprising GET side effects and makes retries and idempotency clear.

### Deterministic analytics

`calculate_growth` reads two persisted endpoint snapshots and returns a typed `GrowthResult`.
It owns range validation, nearest-date tolerance, missing values, and zero denominators. Neither the
prompt nor the response formatter performs the formula.

### Narrow LangGraph

The graph has four responsibilities: interpret, route, execute, and present. The interpreter returns
a strict `QuestionPlan`. The execution node calls the deterministic function and records tool name,
arguments, success, and duration. Unsupported requests take a branch that calls no tool and states
the limitation.

If `OPENAI_API_KEY` is present, the interpreter uses the configured OpenAI chat model with structured
output. Otherwise a narrow offline interpreter supports the documented growth question. This keeps
local development and CI useful without disguising the fallback as a general LLM.

The tool-calling design follows the official OpenAI model: tools have schema-constrained arguments,
the application executes them, and resulting data grounds the response. The relevant official guide
is https://developers.openai.com/api/docs/guides/function-calling.

### MCP as transport, not business logic

`signal_app.mcp_server` translates MCP requests to the same typed catalog and analytics functions
the API uses, over a read-only session. No SQL or formulas are reimplemented in an MCP handler.
Setup and client configuration are in `services/mcp/README.md`.

## Reliability

MusicBrainz requests use:

- A meaningful configured `User-Agent`.
- A shared one-request-per-second limiter.
- Explicit timeout.
- Bounded exponential retry for network errors, 429, and transient 5xx responses.
- Typed validation and structured provider exceptions.
- Structured timing logs.

ListenBrainz artist popularity uses its typed batch endpoint with one MusicBrainz artist ID per
refresh. The adapter sends an optional user token, honors `X-RateLimit-Reset-In` on retries, validates
the returned artist ID and nonnegative counts, and records the cumulative metric semantics in
snapshot metadata. The UTC date comes from the observation. Manual refreshes can update the
current day's row until daily collection records it. Collection then preserves its snapshot ID
and values for the digest. An interruption leaves an observation gap if no run succeeds that day.
Imported artists are placed on a provider-neutral watchlist. The same ingestion function powers
single-artist API refreshes, batch watchlist refreshes, and the scheduler-ready command-line entry
point, so collection behavior does not depend on a particular transport.

API requests receive correlation IDs. Agent runs receive run IDs. Tool and provider calls record
duration and outcome without logging credentials.

## Daily workflows

GitHub Actions schedules daily collection. The same collector can run in Cloud Run. A Postgres transaction
locks the UTC day's collection and uses per-artist savepoints to retain the successful
observations when individual artists fail. The collection outcome and registered workflow
triggers commit together. The drafter takes a short row lock to commit a token and expiry for its
claim. It finishes reading evidence before calling the optional model and commits the draft only
while it holds the active token. A later worker records an expired claim, applies bounded retry
delays, and replaces the work using a new token. The stored attempt history records the wait,
execution duration when known, error class, and retry time.

The artist-growth digest uses `calculate_growth` on exact ListenBrainz endpoints 30 days
apart and records IDs, dates, and listener counts in the reviewed draft. An optional model can
highlight a verified result. A human approves the draft hash under a reviewer login, and a
publisher with a separate database role checks the hash before inserting the publication.
Undo records a timestamp and actor and removes the entry from active digest history. The
watchlist freshness report uses the same queue and drafter and ends with a read-only result.

## Failure semantics

| Failure | Behavior |
| --- | --- |
| Database health failure | `/health` returns 503 |
| MusicBrainz transient exhaustion | API returns 502 with structured detail |
| Invalid MusicBrainz JSON shape | Provider response error; nothing persisted |
| ListenBrainz transient exhaustion | API returns 502; no snapshot is committed |
| Missing MusicBrainz artist ID | Metrics refresh returns 409 |
| Artist absent | API returns 404 |
| Missing snapshots | Tool returns `insufficient_data` |
| Zero starting metric | Absolute change returned; percentage explicitly undefined |
| Unsupported question | No tool execution; limitation returned |

## Future seams

- Add a cache implementation behind the provider rather than inside routes.
- Expose tools via MCP.
- Persist agent/tool run events to an observability store.
- Execute JSONL evaluation cases against graph traces.
- Split deployments only when operational evidence supports it.
