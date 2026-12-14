# Daily collection on Google Cloud

The job uses the existing API image and the same persistent Postgres database as Signal.
Supply a hosted Postgres SQLAlchemy URL through Secret Manager. For a public endpoint use
TLS (for example `sslmode=require`), or configure the job's Cloud SQL or VPC connection
for a private endpoint. Apply Alembic migrations once with a database migration identity
before enabling the schedule.

Create separate Postgres login identities for the collector, drafter, reviewers, publisher
and API. Create the corresponding NOLOGIN roles listed in [workflow-grants.sql](workflow-grants.sql),
apply the grants as the schema owner, and grant role membership to each identity. Assign an
individual login to each human reviewer so approval records identify the reviewer. The
existing catalog and watchlist permissions remain necessary for the API. Do not run the
workers with schema owner credentials.

Create the Artifact Registry repository and three service accounts for collection, drafting,
and scheduling. Allow the Cloud Build identity to push to the Artifact Registry repository.
The deploy script stages only the API build files and builds the image in Cloud Build. Store the collector
and drafter database URLs in Secret Manager as `signal-collector-database-url` and
`signal-drafter-database-url`. Give each runtime account Secret Accessor on its own secret.

From the repository root, export `PROJECT`, `REGION`, `IMAGE` (a versioned Artifact
Registry URI), `COLLECTOR_SA`, `DRAFTER_SA`, `SCHEDULER_SA`, and
`LISTENBRAINZ_USER_AGENT`, then run:

```sh
bash infrastructure/cloud-run/deploy.sh
```

The drafter polls every 15 minutes and defaults to deterministic drafts. To enable the
optional model highlight, mount `OPENAI_API_KEY` on the drafter only. An optional
`LISTENBRAINZ_USER_TOKEN` belongs on the collector only. Configure private database
connectivity on both jobs if needed.

The date comes from the actual observation in UTC. A run that crosses midnight leaves
unfinished observations for the next daily run. Partial failures are logged and exit 1,
which lets Cloud Run retry. Completed observations are reused on retry. A missed day stays
empty. The schedule dispatches the job at 02:00 UTC. Check Cloud Run execution status for
collection failures and Scheduler logs for dispatch failures.

## Acceptance check

1. Import an artist into the hosted database through Signal. Close any local collector and
   shut down the laptop before 02:00 UTC. After the scheduled time check Scheduler dispatch
   and the corresponding Cloud Run execution, and confirm `GET /metrics/collection-status`
   reports the completed run and the new observation for the artist.
2. Use `gcloud run jobs execute signal-collector --region "$REGION" --project "$PROJECT" --wait`
   on the same UTC day. Confirm the same snapshot ID in the execution logs and one row per
   artist in hosted Postgres.

```sql
SELECT artist_id, snapshot_date, count(*)
FROM artist_metric_snapshots
WHERE source = 'listenbrainz'
GROUP BY artist_id, snapshot_date
HAVING count(*) > 1;
```

The query should return zero rows. Inspect `collection_runs` for the run's execution ID,
completion time, snapshot IDs, and artist failures.

[Google Cloud Scheduler setup for Cloud Run jobs](https://docs.cloud.google.com/run/docs/execute/jobs-on-schedule)


## Review, publish, and undo

Use the reviewer database URL for both commands during human review.

```sh
python -m signal_app.digest_review "$DAY"
python -m signal_app.digest_review "$DAY" --approve "$REVIEWED_HASH"
```

Use the publisher database URL in the separate publishing worker.

```sh
python -m signal_app.digest_publisher publish "$DAY"
python -m signal_app.digest_publisher undo "$DAY"
```

`GET /digests` lists active publications. The publication and approval rows retain the
approved hash, reviewed payload, actor identities, and timestamps after undo. Query
`workflow_runs` for the read-only freshness report and draft/tool audit. A partially
successful day can produce a freshness report immediately. The growth digest is queued
once the daily collection succeeds for the entire watchlist.

The synthetic restart demo runs without provider or model credentials:

```sh
pytest -q tests/integration/test_workflows.py
```

Set `SIGNAL_TEST_POSTGRES_URL` to run the same suite against disposable Postgres schemas.

## Reproduce an interrupted draft

From the repository root, run these commands with Docker and the Python development dependencies
installed. The PostgreSQL container and all observations in the test are disposable synthetic data.

```sh
docker run --rm -d --name signal-recovery-demo \
  -e POSTGRES_USER=signal -e POSTGRES_PASSWORD=signal -e POSTGRES_DB=signal \
  -p 127.0.0.1:55432:5432 postgres:17-alpine
docker exec signal-recovery-demo pg_isready -U signal -d signal

export SIGNAL_TEST_POSTGRES_URL=postgresql+psycopg://signal:signal@127.0.0.1:55432/signal
pytest -q -s \
  tests/integration/test_workflows.py::test_interrupted_draft_write_can_be_retried \
  tests/integration/test_workflows.py::test_postgres_recovery_fences_stale_worker_and_publishes_once

docker stop signal-recovery-demo
```

The first test rolls back an interrupted draft write after the claim has committed. The second
holds the first worker in a controlled model call, advances the clock past the claim deadline,
and checks that writes from the original worker are rejected both before and after replacement.
It verifies two attempts, one growth draft, a required human approval, and one publication even
when publish is replayed. Undo removes it from the active history and another publish call leaves
it undone.

To investigate an actual drafting failure, start with `GET /metrics/collection-status` and match
the workflow and UTC date to the row below using the reviewer connection. The attempt array
distinguishes `WorkerClaimExpired` from a completed attempt and records when a retry is eligible.
The triggering execution identifier links back to the collection run. Apply revision
`20261208_0006` before deploying the worker with this attempt history.

```sql
SELECT workflow, snapshot_date, trigger_input->>'execution' AS collection_execution,
       drafted_at, claim_expires_at, attempt_count, failure_count, last_error,
       next_retry_at, jsonb_pretty(attempts::jsonb) AS attempts
FROM workflow_runs
WHERE workflow = 'artist-growth'
ORDER BY snapshot_date DESC
LIMIT 1;
```
