from __future__ import annotations

from datetime import date

from sqlalchemy import select
from sqlalchemy.orm import Session

from signal_app.domain import ListeningMetricsProvider
from signal_app.models import Artist, ArtistMetricSnapshot, utc_now


class MissingArtistExternalIdError(LookupError):
    pass


def _artist_external_id(artist: Artist, provider: str) -> str:
    external_id = next(
        (item.external_id for item in artist.external_ids if item.provider == provider),
        None,
    )
    if external_id is None:
        raise MissingArtistExternalIdError(
            f"Artist {artist.id} has no {provider} external identifier"
        )
    return external_id


def refresh_artist_metrics(
    session: Session,
    *,
    artist: Artist,
    provider: ListeningMetricsProvider,
    snapshot_date: date | None = None,
    commit: bool = True,
) -> ArtistMetricSnapshot:
    """Fetch and idempotently persist one provider-reported daily artist snapshot."""
    musicbrainz_id = _artist_external_id(artist, "musicbrainz")
    metrics = provider.get_artist_metrics(musicbrainz_id)
    observed_at = utc_now()
    observed_on = snapshot_date or observed_at.date()
    # Serialize the lookup and write with manual and scheduled refreshes.
    session.execute(select(Artist.id).where(Artist.id == artist.id).with_for_update())
    snapshot = session.scalar(
        select(ArtistMetricSnapshot).where(
            ArtistMetricSnapshot.artist_id == artist.id,
            ArtistMetricSnapshot.snapshot_date == observed_on,
            ArtistMetricSnapshot.source == metrics.source,
        )
    )
    if snapshot is None:
        snapshot = ArtistMetricSnapshot(
            artist_id=artist.id,
            snapshot_date=observed_on,
            source=metrics.source,
        )
        session.add(snapshot)
    if snapshot.provider_metadata and snapshot.provider_metadata.get("daily_collection"):
        if commit:
            session.commit()
        return snapshot
    snapshot.listen_count = metrics.listen_count
    snapshot.listener_count = metrics.listener_count
    snapshot.provider_metadata = {**metrics.metadata, "observed_at": observed_at.isoformat()}
    if artist.tracking is not None:
        artist.tracking.last_refreshed_at = observed_at
    session.flush()
    if commit:
        session.commit()
    return snapshot
