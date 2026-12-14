from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from signal_app.api import app, get_listenbrainz_provider, get_musicbrainz_provider
from signal_app.config import Settings, get_settings
from signal_app.db import get_session
from signal_app.domain import ArtistListeningMetrics, NormalizedArtist, NormalizedRelease
from signal_app.models import Artist, ArtistExternalId, ArtistMetricSnapshot, ArtistTracking
from signal_app.providers.listenbrainz import ListenBrainzProvider


class FakeListenBrainzProvider:
    def get_artist_metrics(self, artist_external_id: str) -> ArtistListeningMetrics:
        return ArtistListeningMetrics(
            source="listenbrainz",
            external_id=artist_external_id,
            listen_count=25_000,
            listener_count=1_250,
            metadata={"artist_mbid": artist_external_id, "metric_semantics": "cumulative"},
        )


def test_similar_artists_only_suggests_untracked_artists(session: Session) -> None:
    seed_id, watched_id, candidate_id, recording_id = [str(uuid.uuid4()) for _ in range(4)]
    watched = Artist(name="Already watched", tracking=ArtistTracking(status="watched"))
    watched.external_ids.append(ArtistExternalId(provider="musicbrainz", external_id=watched_id))
    session.add(watched)
    session.commit()

    def artist_recording(artist_id: str, name: str) -> dict[str, str]:
        return {
            "similar_artist_mbid": artist_id,
            "similar_artist_name": name,
            "recording_mbid": recording_id,
        }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/1/lb-radio/artist/{seed_id}"
        return httpx.Response(200, json={
            seed_id: [artist_recording(seed_id, "Seed")],
            watched_id: [artist_recording(watched_id, "Already watched")],
            candidate_id: [artist_recording(candidate_id, "Discovery")],
        })

    with httpx.Client(transport=httpx.MockTransport(handler)) as upstream:
        provider = ListenBrainzProvider(
            base_url="https://listenbrainz.test", user_agent="Signal test", client=upstream
        )
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[get_listenbrainz_provider] = lambda: provider
        try:
            with TestClient(app) as client:
                response = client.get(f"/artists/{seed_id}/similar")
        finally:
            app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.json() == [{
        "musicbrainz_id": candidate_id, "name": "Discovery", "recording_id": recording_id,
    }]
    assert len(session.scalars(select(ArtistTracking)).all()) == 1


def test_health_and_artist_not_found(session: Session) -> None:
    def override_session() -> Iterator[Session]:
        yield session

    app.dependency_overrides[get_session] = override_session
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            missing = client.get("/artists/018f79ad-cbb0-7df9-8bd3-610467f94634")
        assert health.status_code == 200
        assert health.json() == {"status": "ok", "database": "ok"}
        assert missing.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_query_endpoint_returns_tool_trace_and_verified_value(session: Session) -> None:
    artist = Artist(name="Bicep")
    mbid = "018f79ad-cbb0-7df9-8bd3-610467f94634"
    artist.external_ids.append(ArtistExternalId(provider="musicbrainz", external_id=mbid))
    session.add(artist)
    session.flush()
    session.add_all(
        [
            ArtistMetricSnapshot(
                artist_id=artist.id,
                snapshot_date=date(2026, 5, 1),
                source="test",
                listener_count=500,
            ),
            ArtistMetricSnapshot(
                artist_id=artist.id,
                snapshot_date=date(2026, 5, 31),
                source="test",
                listener_count=600,
            ),
        ]
    )
    session.commit()

    def override_session() -> Iterator[Session]:
        yield session

    def override_settings() -> Settings:
        return Settings(openai_api_key=None)

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_settings] = override_settings
    try:
        with TestClient(app) as client:
            for artist_ref in ({"artist_id": str(artist.id)}, {"musicbrainz_id": mbid}):
                response = client.post(
                    "/query",
                    json={
                        "question": "How much has this artist grown over the last 30 days?",
                        **artist_ref,
                        "end_date": "2026-05-31",
                        "source": "test",
                    },
                )
                assert response.status_code == 200
                body = response.json()
                assert body["supporting_data"]["percentage_change"] == 20.0
                assert body["tools"][0]["tool"] == "calculate_growth"
                assert body["sources"] == ["test"]
    finally:
        app.dependency_overrides.clear()


def test_refresh_metrics_endpoint_persists_real_source_idempotently(session: Session) -> None:
    artist = Artist(name="Floating Points")
    artist.external_ids.append(ArtistExternalId(provider="musicbrainz", external_id="artist-mbid"))
    session.add(artist)
    session.commit()

    def override_session() -> Iterator[Session]:
        yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_listenbrainz_provider] = FakeListenBrainzProvider
    try:
        with TestClient(app) as client:
            first = client.post(f"/artists/{artist.id}/metrics/refresh")
            second = client.post(f"/artists/{artist.id}/metrics/refresh")
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["id"] == second.json()["id"]
        assert second.json()["source"] == "listenbrainz"
        assert second.json()["listen_count"] == 25_000
        assert second.json()["listener_count"] == 1_250
        snapshots = session.scalars(
            select(ArtistMetricSnapshot).where(
                ArtistMetricSnapshot.artist_id == artist.id,
                ArtistMetricSnapshot.source == "listenbrainz",
            )
        ).all()
        assert len(snapshots) == 1
    finally:
        app.dependency_overrides.clear()


def test_watchlist_lists_refreshes_and_removes_artists(session: Session) -> None:
    artist = Artist(name="Overmono")
    artist.external_ids.append(
        ArtistExternalId(provider="musicbrainz", external_id="overmono-mbid")
    )
    artist.tracking = ArtistTracking(status="watched")
    session.add(artist)
    session.commit()

    def override_session() -> Iterator[Session]:
        yield session

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_listenbrainz_provider] = FakeListenBrainzProvider
    try:
        with TestClient(app) as client:
            before = client.get("/watchlist")
            refreshed = client.post("/metrics/refresh-watchlist")
            after = client.get("/watchlist")
            removed = client.delete(f"/watchlist/{artist.id}")
            final = client.get("/watchlist")
        assert before.status_code == 200
        assert before.json()[0]["real_snapshot_count"] == 0
        assert refreshed.status_code == 200
        assert refreshed.json()["updated"] == 1
        assert refreshed.json()["failed"] == 0
        assert after.json()[0]["real_snapshot_count"] == 1
        assert after.json()[0]["last_real_snapshot"]["listen_count"] == 25_000
        assert removed.status_code == 204
        assert final.json() == []
    finally:
        app.dependency_overrides.clear()


def test_untracked_artist_lookups_do_not_import_or_track_artist(session: Session) -> None:
    def override_session() -> Iterator[Session]:
        yield session

    class FakeMusicBrainzProvider:
        def get_artist(self, external_id: str) -> NormalizedArtist:
            return NormalizedArtist(external_id=external_id, name="Example Artist", country="GB")

        def get_artist_releases(self, external_id: str) -> list[NormalizedRelease]:
            return [NormalizedRelease(external_id=external_id, title="Example Album")]

    app.dependency_overrides[get_session] = override_session
    app.dependency_overrides[get_musicbrainz_provider] = FakeMusicBrainzProvider
    app.dependency_overrides[get_listenbrainz_provider] = FakeListenBrainzProvider
    mbid = "018f79ad-cbb0-7df9-8bd3-610467f94634"
    try:
        with TestClient(app) as client:
            for question, expected, tool, source in (
                ("Who is this artist?", "Example Artist", "get_artist", "musicbrainz"),
                (
                    "What albums have they released?",
                    "Example Album",
                    "get_artist_releases",
                    "musicbrainz",
                ),
                (
                    "How many listeners do they have?",
                    "1,250 unique listeners",
                    "get_artist_metrics",
                    "listenbrainz",
                ),
            ):
                response = client.post(
                    "/query", json={"question": question, "musicbrainz_id": mbid}
                )
                assert response.status_code == 200
                body = response.json()
                assert expected in body["answer"]
                assert body["tools"][0]["tool"] == tool
                assert body["source_urls"] == [f"https://{source}.org/artist/{mbid}"]
            response = client.post(
                "/query",
                json={
                    "question": "How much did their listenership grow last month?",
                    "musicbrainz_id": mbid,
                },
            )
            assert response.status_code == 200
            assert response.json()["status"] == "insufficient_data"
            assert "Add them to the watchlist" in response.json()["answer"]
            assert client.get("/watchlist").json() == []
            assert session.scalar(select(Artist)) is None
            assert session.scalar(select(ArtistMetricSnapshot)) is None
    finally:
        app.dependency_overrides.clear()
