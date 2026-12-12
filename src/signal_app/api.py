from __future__ import annotations

import re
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
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from signal_app.agent import (
    LISTENING_TERMS,
    GrowthAgent,
    OpenAIQuestionInterpreter,
    QueryResponse,
    RuleBasedQuestionInterpreter,
    ToolExecution,
    is_growth_question,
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
    SimilarArtist,
    TrackedArtistRead,
    WatchlistRefreshRead,
)
from signal_app.ingestion import MissingArtistExternalIdError, refresh_artist_metrics
from signal_app.logging import configure_logging
from signal_app.models import (
    Artist,
    ArtistExternalId,
    ArtistMetricSnapshot,
    ArtistTracking,
    CollectionRun,
    DigestPublication,
    Release,
    WorkflowRun,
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
    artist_id: uuid.UUID | None = None
    musicbrainz_id: uuid.UUID | None = None
    end_date: date = Field(default_factory=lambda: utc_now().date())
    source: str = Field(default="demo", min_length=1, max_length=50)

    @model_validator(mode="after")
    def require_one_artist(self) -> QueryRequest:
        if (self.artist_id is None) == (self.musicbrainz_id is None):
            raise ValueError("Supply exactly one artist_id or musicbrainz_id")
        return self


def query_catalog(
    question: str,
    mbid: str,
    catalog: MusicBrainzProvider,
    metrics: ListenBrainzProvider,
) -> QueryResponse | None:
    lowered = question.casefold()
    if is_growth_question(lowered):
        return None
    started = time.monotonic()
    if re.search(r"\b(releases?|released|albums?|discography|singles?|eps?)\b", lowered):
        releases = catalog.get_artist_releases(mbid)
        answer = (
            "MusicBrainz releases include "
            + ", ".join(dict.fromkeys(release.title for release in releases))
            + "."
            if releases
            else "MusicBrainz returned no releases for this artist."
        )
        source, tool = "musicbrainz", "get_artist_releases"
    elif LISTENING_TERMS.search(lowered):
        totals = metrics.get_artist_metrics(mbid)
        values = [
            f"{value:,} {label}"
            for value, label in (
                (totals.listen_count, "listens"),
                (totals.listener_count, "unique listeners"),
            )
            if value is not None
        ]
        answer = (
            "ListenBrainz currently reports " + " and ".join(values) + "."
            if values
            else "ListenBrainz has no totals for this artist."
        )
        source, tool = "listenbrainz", "get_artist_metrics"
    elif re.search(r"\b(who|about|where|country|artist profile)\b", lowered):
        artist = catalog.get_artist(mbid)
        details = [item for item in (artist.disambiguation, artist.country) if item]
        answer = (
            f"MusicBrainz lists {artist.name}"
            + (f" ({', '.join(details)})" if details else "")
            + "."
        )
        source, tool = "musicbrainz", "get_artist"
    else:
        return None
    return QueryResponse(
        run_id=uuid.uuid4(),
        answer=answer,
        supporting_data=None,
        sources=[source],
        source_urls=[f"https://{source}.org/artist/{mbid}"],
        tools=[
            ToolExecution(
                tool=tool,
                arguments={"musicbrainz_id": mbid},
                duration_ms=round((time.monotonic() - started) * 1000, 2),
                success=True,
            )
        ],
        caveats=["Counts reflect the ListenBrainz community."] if source == "listenbrainz" else [],
    )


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


@app.get("/artists/{musicbrainz_id}/similar", response_model=list[SimilarArtist])
def similar_artists(
    musicbrainz_id: uuid.UUID,
    session: Annotated[Session, Depends(get_session)],
    provider: Annotated[ListenBrainzProvider, Depends(get_listenbrainz_provider)],
) -> list[SimilarArtist]:
    try:
        suggestions = provider.get_similar_artists(musicbrainz_id)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    watched = set(
        session.scalars(
            select(ArtistExternalId.external_id)
            .join(ArtistTracking, ArtistTracking.artist_id == ArtistExternalId.artist_id)
            .where(
                ArtistTracking.status == "watched",
                ArtistExternalId.provider == "musicbrainz",
                ArtistExternalId.external_id.in_([artist.musicbrainz_id for artist in suggestions]),
            )
        )
    )
    return [artist for artist in suggestions if artist.musicbrainz_id not in watched]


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
        "workflow_failures": [
            dict(row)
            for row in session.execute(
                select(
                    WorkflowRun.workflow,
                    WorkflowRun.snapshot_date,
                    WorkflowRun.failure_count,
                    WorkflowRun.last_error,
                    WorkflowRun.last_failed_at,
                    WorkflowRun.next_retry_at,
                )
                .where(WorkflowRun.failure_count > 0, WorkflowRun.drafted_at.is_(None))
                .order_by(WorkflowRun.last_failed_at.desc())
            ).mappings()
        ],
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
    catalog: Annotated[MusicBrainzProvider, Depends(get_musicbrainz_provider)],
    metrics: Annotated[ListenBrainzProvider, Depends(get_listenbrainz_provider)],
) -> QueryResponse:
    artist: Artist | None
    if payload.artist_id is not None:
        try:
            artist = get_artist(session, payload.artist_id)
        except ArtistNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Artist not found") from exc
        mbid = next(
            (ext.external_id for ext in artist.external_ids if ext.provider == "musicbrainz"), None
        )
    else:
        mbid = str(payload.musicbrainz_id)
        artist = session.scalar(
            select(Artist)
            .join(ArtistExternalId)
            .where(ArtistExternalId.provider == "musicbrainz", ArtistExternalId.external_id == mbid)
        )
    if mbid:
        try:
            live = query_catalog(payload.question, mbid, catalog, metrics)
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        if live is not None:
            return live
    if artist is None:
        is_growth = is_growth_question(payload.question)
        return QueryResponse(
            run_id=uuid.uuid4(),
            answer=(
                "Signal has insufficient snapshot history for this artist. "
                "Add them to the watchlist to start collecting daily observations."
                if is_growth
                else "Ask about the artist, their releases, current ListenBrainz totals, or growth."
            ),
            status="insufficient_data" if is_growth else "unsupported",
            supporting_data=None,
            tools=[],
            sources=[],
            caveats=[],
        )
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
        source=(
            "listenbrainz"
            if payload.musicbrainz_id is not None and "source" not in payload.model_fields_set
            else payload.source
        ),
    )
