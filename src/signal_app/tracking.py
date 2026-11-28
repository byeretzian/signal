from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from signal_app.models import Artist, ArtistTracking


def track_artist(session: Session, artist: Artist) -> ArtistTracking:
    tracking = session.get(ArtistTracking, artist.id)
    if tracking is None:
        tracking = ArtistTracking(artist_id=artist.id, status="watched")
        session.add(tracking)
    else:
        tracking.status = "watched"
    session.commit()
    session.refresh(tracking)
    return tracking


def untrack_artist(session: Session, artist_id: uuid.UUID) -> bool:
    tracking = session.get(ArtistTracking, artist_id)
    if tracking is None:
        return False
    session.delete(tracking)
    session.commit()
    return True


def list_tracked_artists(session: Session, *, include_snapshots: bool = True) -> list[Artist]:
    query = (
        select(Artist)
        .join(ArtistTracking)
        .where(ArtistTracking.status == "watched")
        .options(selectinload(Artist.external_ids), selectinload(Artist.tracking))
        .execution_options(populate_existing=True)
        .order_by(Artist.name, Artist.id)
    )
    if include_snapshots:
        query = query.options(selectinload(Artist.snapshots))
    return list(session.scalars(query))
