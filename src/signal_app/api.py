from __future__ import annotations

import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, timedelta
from functools import lru_cache
from typing import Annotated

import structlog
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from signal_app.agent import (
    GrowthAgent,
    OpenAIQuestionInterpreter,
    QueryResponse,
    RuleBasedQuestionInterpreter,
)
from signal_app.catalog import ArtistNotFoundError, get_artist, import_artist
from signal_app.config import Settings, get_settings
from signal_app.db import get_session
from signal_app.domain import (
    ArtistRead,
    MetricSnapshotRead,
    NormalizedArtist,
    RefreshResultRead,
    ReleaseRead,
    TrackedArtistRead,
    WatchlistRefreshRead,
)
from signal_app.ingestion import MissingArtistExternalIdError, refresh_artist_metrics
from signal_app.logging import configure_logging
from signal_app.models import (
    Artist,
    ArtistMetricSnapshot,
    CollectionRun,
    DigestPublication,
    Release,
    utc_now,
)
from signal_app.providers.errors import ProviderError
from signal_app.providers.listenbrainz import ListenBrainzProvider
from signal_app.providers.musicbrainz import MusicBrainzProvider
from signal_app.review_api import router as review_router
from signal_app.tracking import list_tracked_artists, track_artist, untrack_artist

logger = structlog.get_logger(__name__)


class HealthResponse(BaseModel):
    status: str
    database: str


class ImportedArtistResponse(BaseModel):
    artist: ArtistRead
    release_count: int


class QueryRequest(BaseModel):
    question: str = Field(min_length=3, max_length=1_000)
    artist_id: uuid.UUID
    end_date: date = Field(default_factory=lambda: utc_now().date())
    source: str = Field(default="demo", min_length=1, max_length=50)


def artist_to_read(artist: Artist) -> ArtistRead:
    return ArtistRead(
        id=str(artist.id),
        name=artist.name,
        sort_name=artist.sort_name,
        country=artist.country,
        disambiguation=artist.disambiguation,
        external_ids={item.provider: item.external_id for item in artist.external_ids},
    )


def release_to_read(release: Release) -> ReleaseRead:
    return ReleaseRead(
        id=str(release.id),
        title=release.title,
        release_date=release.release_date,
        release_type=release.release_type,
        status=release.status,
        external_ids={item.provider: item.external_id for item in release.external_ids},
    )


def snapshot_to_read(snapshot: ArtistMetricSnapshot) -> MetricSnapshotRead:
    return MetricSnapshotRead(
        id=str(snapshot.id),
        artist_id=str(snapshot.artist_id),
        snapshot_date=snapshot.snapshot_date,
        source=snapshot.source,
        listen_count=snapshot.listen_count,
        listener_count=snapshot.listener_count,
        provider_metadata=snapshot.provider_metadata,
    )


def tracked_artist_to_read(artist: Artist) -> TrackedArtistRead:
    real_snapshots = sorted(
        (
            snapshot
            for snapshot in artist.snapshots
            if snapshot.source == "listenbrainz" and not snapshot.provider_metadata.get("synthetic")
        ),
        key=lambda snapshot: snapshot.snapshot_date,
    )
    return TrackedArtistRead(
        artist=artist_to_read(artist),
        status=artist.tracking.status if artist.tracking else "watched",
        real_snapshot_count=len(real_snapshots),
        last_real_snapshot=(snapshot_to_read(real_snapshots[-1]) if real_snapshots else None),
    )


@lru_cache
def get_musicbrainz_provider() -> MusicBrainzProvider:
    settings = get_settings()
    return MusicBrainzProvider(
        base_url=settings.musicbrainz_base_url,
        user_agent=settings.musicbrainz_user_agent,
        timeout_seconds=settings.musicbrainz_timeout_seconds,
    )


@lru_cache
def get_listenbrainz_provider() -> ListenBrainzProvider:
    settings = get_settings()
    return ListenBrainzProvider(
        base_url=settings.listenbrainz_base_url,
        user_agent=settings.listenbrainz_user_agent,
        user_token=settings.listenbrainz_user_token,
        timeout_seconds=settings.listenbrainz_timeout_seconds,
    )


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    configure_logging(get_settings().log_level)
    yield


app = FastAPI(
    title="Signal API",
    version="0.1.0",
    description="Evidence-backed music intelligence",
    lifespan=lifespan,
)
app.include_router(review_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=list(get_settings().cors_origins),
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_observability(request: Request, call_next):  # type: ignore[no-untyped-def]
    request_id = request.headers.get("x-request-id", str(uuid.uuid4()))
    started = time.monotonic()
    response = await call_next(request)
    response.headers["x-request-id"] = request_id
    logger.info(
        "api_request",
        request_id=request_id,
        method=request.method,
        path=request.url.path,
        status=response.status_code,
        duration_ms=round((time.monotonic() - started) * 1000, 2),
    )
    return response


@app.get("/health", response_model=HealthResponse)
def health(session: Annotated[Session, Depends(get_session)]) -> HealthResponse:
    try:
        session.execute(text("SELECT 1"))
    except Exception as exc:
        logger.exception("health_database_failed")
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return HealthResponse(status="ok", database="ok")


@app.get("/artists/search", response_model=list[NormalizedArtist])
def search_artists(
    provider: Annotated[MusicBrainzProvider, Depends(get_musicbrainz_provider)],
    q: Annotated[str, Query(min_length=2, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=25)] = 10,
) -> list[NormalizedArtist]:
    try:
        return provider.search_artists(q, limit=limit)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/artists/import/{musicbrainz_id}", response_model=ImportedArtistResponse)
def import_musicbrainz_artist(
    musicbrainz_id: str,
    session: Annotated[Session, Depends(get_session)],
    provider: Annotated[MusicBrainzProvider, Depends(get_musicbrainz_provider)],
    include_demo_metrics: Annotated[bool, Query()] = False,
) -> ImportedArtistResponse:
    try:
        normalized = provider.get_artist(musicbrainz_id)
        releases = provider.get_artist_releases(musicbrainz_id)
        persisted = import_artist(
            session,
            normalized,
            releases,
            include_demo_metrics=include_demo_metrics,
        )
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ImportedArtistResponse(artist=artist_to_read(persisted), release_count=len(releases))


@app.get("/artists/{artist_id}", response_model=ArtistRead)
def read_artist(
    artist_id: uuid.UUID, session: Annotated[Session, Depends(get_session)]
) -> ArtistRead:
    try:
        return artist_to_read(get_artist(session, artist_id))
    except ArtistNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc


@app.get("/artists/{artist_id}/releases", response_model=list[ReleaseRead])
def read_artist_releases(
    artist_id: uuid.UUID, session: Annotated[Session, Depends(get_session)]
) -> list[ReleaseRead]:
    try:
        artist = get_artist(session, artist_id)
    except ArtistNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc
    return [release_to_read(release) for release in artist.releases]


@app.get("/watchlist", response_model=list[TrackedArtistRead])
def read_watchlist(session: Annotated[Session, Depends(get_session)]) -> list[TrackedArtistRead]:
    return [tracked_artist_to_read(artist) for artist in list_tracked_artists(session)]


@app.get("/digests")
def digest_history(session: Annotated[Session, Depends(get_session)]) -> list[dict[str, object]]:
    publications = session.scalars(
        select(DigestPublication)
        .where(DigestPublication.undone_at.is_(None))
        .order_by(DigestPublication.snapshot_date.desc())
        .limit(30)
    )
    return [
        {
            "snapshot_date": publication.snapshot_date,
            "published_at": publication.published_at,
            "draft_hash": publication.draft_hash,
            "digest": publication.draft,
        }
        for publication in publications
    ]


@app.get("/metrics/collection-status")
def collection_status(session: Annotated[Session, Depends(get_session)]) -> dict[str, object]:
    latest = session.scalar(
        select(CollectionRun).order_by(CollectionRun.snapshot_date.desc()).limit(1)
    )
    successful = session.scalar(
        select(CollectionRun.completed_at)
        .where(CollectionRun.failed == 0)
        .order_by(CollectionRun.snapshot_date.desc())
        .limit(1)
    )
    failures = {
        result["artist_id"]: result["error"]
        for result in (latest.results if latest else [])
        if "error" in result
    }
    # Both hosted schedules run shortly after 02:00 UTC. Allow until 03:00 for retries.
    now = utc_now()
    expected_day = (now - timedelta(hours=3)).date()
    artists = [tracked_artist_to_read(artist) for artist in list_tracked_artists(session)]
    return {
        "last_successful_collection": successful,
        "latest_collection_date": latest.snapshot_date if latest else None,
        "expected_snapshot_date": expected_day,
        "artists": [
            {
                "artist_id": artist.artist.id,
                "artist_name": artist.artist.name,
                "last_snapshot_date": (
                    artist.last_real_snapshot.snapshot_date if artist.last_real_snapshot else None
                ),
                "stale": (
                    artist.last_real_snapshot is None
                    or artist.last_real_snapshot.snapshot_date < expected_day
                ),
                "last_run_error": failures.get(str(artist.artist.id)),
            }
            for artist in artists
        ],
    }


@app.post("/watchlist/{artist_id}", response_model=TrackedArtistRead)
def add_artist_to_watchlist(
    artist_id: uuid.UUID, session: Annotated[Session, Depends(get_session)]
) -> TrackedArtistRead:
    try:
        artist = get_artist(session, artist_id)
    except ArtistNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc
    track_artist(session, artist)
    return tracked_artist_to_read(get_artist(session, artist_id))


@app.delete("/watchlist/{artist_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_artist_from_watchlist(
    artist_id: uuid.UUID, session: Annotated[Session, Depends(get_session)]
) -> Response:
    if not untrack_artist(session, artist_id):
        raise HTTPException(status_code=404, detail="Artist is not on the watchlist")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/artists/{artist_id}/metrics/refresh", response_model=MetricSnapshotRead)
def refresh_artist_listening_metrics(
    artist_id: uuid.UUID,
    session: Annotated[Session, Depends(get_session)],
    provider: Annotated[ListenBrainzProvider, Depends(get_listenbrainz_provider)],
) -> MetricSnapshotRead:
    try:
        artist = get_artist(session, artist_id)
        snapshot = refresh_artist_metrics(session, artist=artist, provider=provider)
    except ArtistNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc
    except MissingArtistExternalIdError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return snapshot_to_read(snapshot)


@app.post("/metrics/refresh-watchlist", response_model=WatchlistRefreshRead)
def refresh_watchlist_metrics(
    session: Annotated[Session, Depends(get_session)],
    provider: Annotated[ListenBrainzProvider, Depends(get_listenbrainz_provider)],
) -> WatchlistRefreshRead:
    results: list[RefreshResultRead] = []
    for artist in list_tracked_artists(session):
        try:
            snapshot = refresh_artist_metrics(session, artist=artist, provider=provider)
            results.append(
                RefreshResultRead(
                    artist_id=str(artist.id),
                    artist_name=artist.name,
                    snapshot=snapshot_to_read(snapshot),
                )
            )
        except (MissingArtistExternalIdError, ProviderError) as exc:
            session.rollback()
            results.append(
                RefreshResultRead(artist_id=str(artist.id), artist_name=artist.name, error=str(exc))
            )
    failed = sum(result.error is not None for result in results)
    return WatchlistRefreshRead(updated=len(results) - failed, failed=failed, results=results)


@app.post("/query", response_model=QueryResponse)
def query_signal(
    payload: QueryRequest,
    session: Annotated[Session, Depends(get_session)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> QueryResponse:
    try:
        artist = get_artist(session, payload.artist_id)
    except ArtistNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Artist not found") from exc
    interpreter = (
        OpenAIQuestionInterpreter(model=settings.openai_model, api_key=settings.openai_api_key)
        if settings.openai_api_key
        else RuleBasedQuestionInterpreter()
    )
    agent = GrowthAgent(session=session, interpreter=interpreter)
    return agent.run(
        question=payload.question,
        artist_id=artist.id,
        artist_name=artist.name,
        end_date=payload.end_date,
        source=payload.source,
    )
