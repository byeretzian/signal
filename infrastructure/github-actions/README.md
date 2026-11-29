# Daily collection with Neon Free and GitHub Actions

The workflow runs at 02:17 UTC each day on GitHub's Linux runners. It uses Neon Postgres
for the watchlist, snapshots, and workflow state. Drafting uses the built-in templates.
Reviewer and publisher credentials stay outside GitHub Actions.

1. Create a Neon Free project for Signal. Use the direct Postgres connection and keep TLS
   enabled. Change the URL scheme from `postgresql://` to `postgresql+psycopg://`.
2. Run `alembic upgrade head` with the Neon database owner's URL in `DATABASE_URL`. If
   migrating an existing Signal database, preserve its watchlist and snapshots in Neon
   before enabling collection.
3. Create the Postgres roles in [the workflow grants](../cloud-run/workflow-grants.sql)
   and apply those grants as the schema owner. Give the collector and drafter distinct
   login roles with membership in `signal_collector` and `signal_drafter`, respectively.
4. Set the GitHub Actions secrets `SIGNAL_COLLECTOR_DATABASE_URL` and
   `SIGNAL_DRAFTER_DATABASE_URL` to the corresponding restricted URLs. Set the repository
   variable `SIGNAL_LISTENBRAINZ_USER_AGENT` to Signal's ListenBrainz user agent.
5. Point the Signal API at the same database using its API credentials. Import an artist
   through the API if this is a fresh watchlist.
6. Once the workflow is on the default branch, run **Daily Signal collection** from
   GitHub Actions. Check the UTC date and counts in the job log and confirm the snapshot
   in the watchlist. Rerun on the same UTC day and confirm it keeps the same snapshot ID.
   Verify the next automatic run has event type `schedule`.

On a public repository, GitHub may disable scheduled workflows after 60 days without
repository activity. Re-enable the workflow from Actions if that happens.

[GitHub scheduled workflow behavior](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)

### Public watchlist

The public site serves static HTML from GitHub Pages. The build reads Neon with a
dedicated login using the permissions in [dashboard-grants.sql](dashboard-grants.sql).
Store that login URL as the Actions secret `SIGNAL_DASHBOARD_DATABASE_URL` and set
the Pages build source to GitHub Actions. The workflow rebuilds after each daily
collection. Run **Publish public watchlist** to refresh immediately after a publication
or undo. Watchlist management, review, and publication stay in the private operator tools.
