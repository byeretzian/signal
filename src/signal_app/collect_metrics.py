from __future__ import annotations

import argparse
import json
import os
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from signal_app.config import get_settings
from signal_app.db import SessionLocal
from signal_app.domain import ListeningMetricsProvider
from signal_app.ingestion import MissingArtistExternalIdError, refresh_artist_metrics
from signal_app.models import Artist, ArtistMetricSnapshot, CollectionRun, utc_now
from signal_app.providers.errors import ProviderError
from signal_app.providers.listenbrainz import ListenBrainzProvider
from signal_app.tracking import list_tracked_artists
from signal_app.workflows import queue_workflows


class ObservationDateChangedError(Exception):
    pass


def collect(session: Session, provider: ListeningMetricsProvider, trigger: str) -> CollectionRun:
    day = utc_now().date()
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(734912, :day)"), {"day": day.toordinal()}
        )
    run = session.get(CollectionRun, day)
    if run is not None and not run.failed:
        session.commit()
        return run

    results: list[dict[str, Any]] = []
    for artist in list_tracked_artists(session, include_snapshots=False):
        result = {"artist_id": str(artist.id), "artist_name": artist.name}
        try:
            with session.begin_nested():
                if utc_now().date() != day:
                    raise ObservationDateChangedError("Collection window closed at midnight UTC")
                session.execute(select(Artist.id).where(Artist.id == artist.id).with_for_update())
                snapshot = session.scalar(
                    select(ArtistMetricSnapshot).where(
                        ArtistMetricSnapshot.artist_id == artist.id,
                        ArtistMetricSnapshot.snapshot_date == day,
                        ArtistMetricSnapshot.source == "listenbrainz",
                        ArtistMetricSnapshot.provider_metadata["synthetic"]
                        .as_boolean()
                        .is_not(True),
                    )
                )
                if snapshot is None:
                    snapshot = refresh_artist_metrics(
                        session, artist=artist, provider=provider, commit=False
                    )
                    if snapshot.snapshot_date != day:
                        raise ObservationDateChangedError("Observation crossed midnight UTC")
                snapshot.provider_metadata = {
                    **snapshot.provider_metadata,
                    "daily_collection": True,
                }
                result["snapshot_id"] = str(snapshot.id)
        except (MissingArtistExternalIdError, ProviderError, ObservationDateChangedError) as exc:
            result["error"] = str(exc)
        results.append(result)

    failed = sum("error" in result for result in results)
    if run is None:
        run = CollectionRun(snapshot_date=day, trigger=trigger)
        session.add(run)
    run.trigger = trigger
    run.completed_at = utc_now()
    run.results = results
    run.failed = failed
    session.flush()
    queue_workflows(session, run)
    session.commit()
    return run


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--summary-only", action="store_true")
    args = parser.parse_args()
    settings = get_settings()
    provider = ListenBrainzProvider(
        base_url=settings.listenbrainz_base_url,
        user_agent=settings.listenbrainz_user_agent,
        user_token=settings.listenbrainz_user_token,
        timeout_seconds=settings.listenbrainz_timeout_seconds,
    )
    with SessionLocal() as session:
        trigger = (
            os.getenv("SIGNAL_COLLECTION_TRIGGER")
            or os.getenv("CLOUD_RUN_EXECUTION")
            or "manual-cli"
        )
        run = collect(session, provider, trigger)
        print(
            json.dumps(
                {
                    "snapshot_date": run.snapshot_date.isoformat(),
                    "trigger": run.trigger,
                    "failed": run.failed,
                    "artists": len(run.results),
                    **({} if args.summary_only else {"results": run.results}),
                }
            )
        )
        return int(bool(run.failed))


if __name__ == "__main__":
    raise SystemExit(main())
