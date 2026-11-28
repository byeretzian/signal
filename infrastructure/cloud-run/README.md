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
