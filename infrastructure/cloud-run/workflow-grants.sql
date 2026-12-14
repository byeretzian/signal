-- Run as the schema owner after creating these group roles and the separate login identities.
GRANT USAGE ON SCHEMA public TO signal_collector, signal_drafter, signal_reviewer,
    signal_publisher, signal_api;

GRANT SELECT ON artists, artist_tracking, artist_external_ids, releases, release_artists,
    release_external_ids, artist_metric_snapshots, collection_runs, workflow_runs
    TO signal_collector;
-- PostgreSQL row locking requires an UPDATE grant on at least one column.
GRANT UPDATE (updated_at) ON artists TO signal_collector;
GRANT UPDATE (last_refreshed_at) ON artist_tracking TO signal_collector;
GRANT INSERT, UPDATE ON artist_metric_snapshots, collection_runs TO signal_collector;
GRANT INSERT (workflow, snapshot_date, queued_at, trigger_input) ON workflow_runs TO signal_collector;

GRANT SELECT ON artist_metric_snapshots, collection_runs, workflow_runs TO signal_drafter;
GRANT UPDATE (draft, drafted_at, failure_count, last_error, last_failed_at, next_retry_at) ON workflow_runs TO signal_drafter;
GRANT UPDATE (attempt_count, attempts, claim_token, claim_expires_at) ON workflow_runs TO signal_drafter;

GRANT SELECT ON workflow_runs, digest_approvals TO signal_reviewer;
GRANT INSERT ON digest_approvals TO signal_reviewer;

GRANT SELECT ON workflow_runs, digest_approvals, digest_publications TO signal_publisher;
GRANT INSERT ON digest_publications TO signal_publisher;
GRANT UPDATE (undone_at, undone_by) ON digest_publications TO signal_publisher;

GRANT SELECT ON collection_runs, digest_publications TO signal_api;
GRANT SELECT (workflow, snapshot_date, drafted_at, failure_count, last_error, last_failed_at, next_retry_at)
    ON workflow_runs TO signal_api;
-- The API also needs the existing catalog, tracking, and snapshots permissions.
-- Run Alembic as the schema owner before launching the API with the signal_api login.
