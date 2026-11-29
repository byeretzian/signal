-- Apply as the owner after creating a dedicated password login with this name.
GRANT USAGE ON SCHEMA public TO signal_dashboard_reader;
GRANT SELECT (id, name) ON artists TO signal_dashboard_reader;
GRANT SELECT (artist_id, status) ON artist_tracking TO signal_dashboard_reader;
GRANT SELECT ON artist_metric_snapshots TO signal_dashboard_reader;
GRANT SELECT (completed_at, failed) ON collection_runs TO signal_dashboard_reader;
GRANT SELECT (workflow, snapshot_date, failure_count, drafted_at, last_error, next_retry_at)
    ON workflow_runs TO signal_dashboard_reader;
GRANT SELECT (snapshot_date, draft, undone_at) ON digest_publications TO signal_dashboard_reader;
