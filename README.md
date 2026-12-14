# Signal

Signal is an evidence-backed music intelligence platform for investigating artists, releases,
labels, and listening trends with natural language. It combines normalized provider data,
deterministic analytics, and a LangGraph agent that shows which tools actually ran.

Milestone 1 is a production-minded vertical slice: search MusicBrainz, persist an artist and basic
releases, attach clearly labeled synthetic demonstration snapshots, and ask how the artist changed
over 30 days. The LLM plans the request; SQL/Python performs the calculation.

Milestone 2 is underway. Its first slice adds provider-reported ListenBrainz popularity snapshots,
idempotent daily refreshes, and explicit provenance without manufacturing historical data.

Explore the [public artist watchlist](https://byeretzian.github.io/signal/) to see the latest real observations and published digests. GitHub Pages refreshes after each hosted collection.

## Three-minute portfolio review

1. Open the [public watchlist](https://byeretzian.github.io/signal/) to see real ListenBrainz
   observations served by GitHub Pages. The [daily run history](https://github.com/byeretzian/signal/actions/workflows/daily-collection.yml)
   shows hosted collection and drafting.
2. Follow the [architecture diagram](docs/ARCHITECTURE.md#context) from provider data to deterministic
   tool output, review, and the public watchlist.
3. Run the [PostgreSQL recovery walkthrough](infrastructure/cloud-run/README.md#reproduce-an-interrupted-draft)
   or inspect the [repository CI runs](https://github.com/byeretzian/signal/actions/workflows/ci.yml).
   The walkthrough uses labeled synthetic observations and a disposable database. The lease and
   attempt history changes require the migration below before they run in the hosted worker.

## Why it exists

Music questions often mix catalog knowledge with numerical claims. Signal separates those concerns:
provider adapters normalize external data, analytics functions calculate important statistics, and
the agent explains verified tool output. When data is absent, it says so.

## Current capabilities

- Search artists using the MusicBrainz JSON API.
- Import normalized artist and release metadata idempotently.
- Persist provider-neutral external identifiers in PostgreSQL.
- Calculate listener or listen-count growth from stored snapshots.
- Route growth questions through a LangGraph workflow and record tool arguments and duration.
- Use an OpenAI-backed structured planner when configured, with a deterministic offline fallback.
- Refresh cumulative ListenBrainz listen and unique-listener counts into one daily snapshot.
- Maintain a manually selected artist watchlist with daily collection status and manual refreshes.
- Discover related artists through ListenBrainz and add selected suggestions in one batch.
- Queue a reviewable artist-growth digest and a read-only freshness report after collection.
- Explore the complete slice in a responsive Next.js interface.

## Architecture

Signal is currently a modular monolith. Next.js calls FastAPI; FastAPI assembles catalog,
analytics, ingestion, and agent modules; PostgreSQL is the system of record. Module boundaries are
transport-independent so MCP adapters can later expose the same tools without copying logic.

See [Architecture](docs/ARCHITECTURE.md) and [Data model](docs/DATA_MODEL.md).

## Run with Docker

Prerequisites: Docker Desktop and Docker Compose.

```bash
cp .env.example .env
# Replace MUSICBRAINZ_CONTACT and MUSICBRAINZ_USER_AGENT with real contact information.
docker compose up --build
```

Then open:

- Web: http://localhost:3000
- API documentation: http://localhost:8000/docs
- Health: http://localhost:8000/health

The API service applies Alembic migrations at startup. API imports do not create synthetic metrics
unless `include_demo_metrics=true` is passed explicitly. The current Milestone 1 web workflow opts
in so its 30-day demonstration remains usable while real ListenBrainz history accumulates.

To seed a standalone demo artist manually:

```bash
docker compose exec api python -m signal_app.seed
```

## Test digest review before history builds up

Run `pytest -q tests/integration/test_workflows.py` to exercise collection, drafting,
review, publication, and undo with disposable, clearly labeled fixtures. These tests
use no provider credentials. With only one real observation, the growth digest should
show insufficient history.

To review an existing draft in the app, configure `DIGEST_REVIEW_DATABASE_URL` with the
restricted reviewer Postgres connection and `DIGEST_REVIEW_TOKEN` with a strong
single-reviewer token. Open `http://localhost:3000/review`, enter the token, and load the
latest draft or a UTC snapshot date. The reviewer connection and the app's
`DATABASE_URL` must point at the same database. Publishing and undo still use the
separate publisher command.

## Run tests locally

Python 3.12 and Node.js 22 LTS are the project targets.

```bash
python -m venv .venv
source .venv/bin/activate
pip install '.[dev]'
pytest
ruff check .
mypy src

npm install
npm run lint:web
npm run typecheck:web
npm run build:web
```

Automated tests mock external HTTP. They do not consume MusicBrainz, ListenBrainz, or OpenAI quota.

## Configuration

| Variable | Required | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | Yes | SQLAlchemy PostgreSQL connection URL |
| `MUSICBRAINZ_USER_AGENT` | Yes | App/version plus valid maintainer contact |
| `MUSICBRAINZ_CONTACT` | Yes | Documented maintainer contact |
| `MUSICBRAINZ_BASE_URL` | No | Defaults to the public v2 API |
| `MUSICBRAINZ_TIMEOUT_SECONDS` | No | External request timeout |
| `LISTENBRAINZ_BASE_URL` | No | Defaults to the public ListenBrainz API |
| `LISTENBRAINZ_USER_AGENT` | Yes | App/version plus valid maintainer contact |
| `LISTENBRAINZ_USER_TOKEN` | No | Optional authentication and higher rate limits |
| `LISTENBRAINZ_TIMEOUT_SECONDS` | No | External request timeout |
| `OPENAI_API_KEY` | No | Enables LLM structured planning |
| `OPENAI_MODEL` | No | Model used only for question planning |
| `CORS_ORIGINS` | No | Comma-separated trusted web origins |
| `NEXT_PUBLIC_API_BASE_URL` | Yes for web | Browser-visible API origin |

MusicBrainz read access does not require an API key, but its public service requires a meaningful
User-Agent and at most one request per second. Never commit `.env` or credentials.

Without `OPENAI_API_KEY`, the complete growth workflow remains usable through a deliberately narrow
rule-based interpreter. Tests always use that deterministic path. With a key, the agent uses a
strict structured output schema to choose the supported action and arguments; the calculation is
still performed only by `calculate_growth`.

## API workflow

1. `GET /artists/search?q=...` returns MusicBrainz candidates without mutating state.
2. `POST /artists/import/{musicbrainz_id}` explicitly persists the chosen artist and releases.
3. `POST /artists/{id}/metrics/refresh` fetches and idempotently stores today's ListenBrainz totals.
4. `GET /watchlist` returns imported artists with real snapshot counts and latest observations.
5. `POST /metrics/refresh-watchlist` refreshes every watched artist and reports partial failures.
6. `GET /artists/{id}` retrieves the normalized record.
7. `POST /query` accepts a question, artist ID, metric source, and optional end date.

ListenBrainz reports cumulative totals, not retroactive daily history. Signal stores the observation
date and calculates growth only after enough real snapshots have accumulated.

For a scheduler or manual batch collection, run:

```bash
docker compose run --rm api python -m signal_app.collect_metrics
```

Example query body:

```json
{
  "question": "How much has this artist grown over the last 30 days?",
  "artist_id": "018f79ad-cbb0-7df9-8bd3-610467f94634",
  "source": "demo"
}
```

The response includes the answer, endpoint snapshots, percentage and absolute change, sources,
caveats, run ID, and verified tool trace.

## Explore an artist

Search for an artist and select a MusicBrainz result. Ask about their profile, catalog
releases, or current ListenBrainz totals without changing the watchlist. Select
**Add to watchlist** to collect daily snapshots for growth questions.

Choose **Find similar artists** from an artist you searched for or already follow. Each
ListenBrainz suggestion links to a recording in MusicBrainz. Check the artists you want
to follow and choose **Add selected**. New artists start building growth history when
their first real snapshot is collected.

The `POST /query` endpoint accepts either a Signal `artist_id` or a `musicbrainz_id`.
A MusicBrainz ID uses real ListenBrainz history by default when Signal has matching
snapshots.

## Hosted collection and digests

For daily collection using Neon Free and GitHub Actions, see the
[GitHub Actions setup](infrastructure/github-actions/README.md).

Cloud Scheduler dispatches the collector at 02:00 UTC. Observations and workflow state
share Signal's hosted Postgres database. See the [deployment and verification runbook](infrastructure/cloud-run/README.md).
The watchlist shows the last successful daily run, overdue artists, and the latest collection errors.
Approved digests are available through `GET /digests`.

The watchlist and `GET /metrics/collection-status` show unresolved drafting failures
for both workflows. Each entry identifies the workflow and snapshot date, failed
attempt count, latest error class, and UTC retry eligibility. The next worker
invocation can retry after one minute for the first failure and five minutes for
the second. The daily schedule may run later. A third failure ends automatic
retries for that run. Successful recovery clears the entry from the watchlist.
Workers commit a two-minute claim before drafting and release database transactions
before model calls. A later worker records an expired claim as a failed attempt and
applies the same retry delays. The original worker's result is discarded if its claim
was reclaimed. `workflow_runs.attempts` records queue wait, measured execution time,
error class, and retry time for each new attempt. An expired claim has no measured
execution time. Apply Alembic revision `20261208_0006` before deploying these changes.

## Roadmap

- Add genre/style, label, track, and richer artist-credit models.
- Add MCP transport adapters over the typed catalog and analytics tools.
- Add 7/30/90-day acceleration, peer percentiles, anomaly detection, and ranking.
- Expand the evaluation runner and observability backend.
- Deploy the web app to Vercel and container workloads to Azure Container Apps with managed
  PostgreSQL and Terraform.

Deployment and the broader scoring system are intentionally outside Milestone 1.
