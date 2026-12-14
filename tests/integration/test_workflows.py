"""Workflow evaluations using explicitly labeled synthetic inputs."""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, create_engine, event, func, select, text
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.orm import Session

from signal_app import review_api, workflows
from signal_app.api import app, collection_status, digest_history
from signal_app.collect_metrics import collect
from signal_app.config import Settings, get_settings
from signal_app.db import Base, get_session
from signal_app.digest_publisher import publish, undo
from signal_app.digest_review import approve
from signal_app.domain import ArtistListeningMetrics
from signal_app.models import (
    Artist,
    ArtistExternalId,
    ArtistMetricSnapshot,
    DigestPublication,
    WorkflowRun,
    utc_now,
)
from signal_app.providers.errors import ProviderError
from signal_app.tracking import track_artist
from signal_app.workflows import FRESHNESS, GROWTH, draft_hash, draft_next


class SyntheticProvider:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[str] = []

    def get_artist_metrics(self, artist_external_id: str) -> ArtistListeningMetrics:
        self.calls.append(artist_external_id)
        if self.fail and artist_external_id == "synthetic-bad":
            raise ProviderError("Synthetic provider outage")
        return ArtistListeningMetrics(
            source="listenbrainz",
            external_id=artist_external_id,
            listen_count=300,
            listener_count=150,
            metadata={"fixture": "synthetic, simulates a successful provider observation"},
        )


@pytest.fixture
def workflow_db(tmp_path: Path) -> Iterator[Engine]:
    postgres_url = os.getenv("SIGNAL_TEST_POSTGRES_URL")
    if not postgres_url:
        engine = create_engine(f"sqlite+pysqlite:///{tmp_path / 'workflow.db'}")

        @event.listens_for(engine, "connect")
        def foreign_keys(connection, _) -> None:
            connection.execute("PRAGMA foreign_keys = ON")

        Base.metadata.create_all(engine)
        yield engine
        engine.dispose()
        return

    schema = f"test_workflow_{uuid.uuid4().hex}"
    admin = create_engine(postgres_url)
    with admin.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(postgres_url, connect_args={"options": f"-c search_path={schema}"})
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


def seed_artist(
    session: Session,
    suffix: str,
    history_source: str | None = None,
    *,
    synthetic_marker: bool = False,
) -> Artist:
    artist = Artist(name=f"Synthetic {suffix}")
    artist.external_ids.append(
        ArtistExternalId(provider="musicbrainz", external_id=f"synthetic-{suffix}")
    )
    session.add(artist)
    session.flush()
    track_artist(session, artist)
    if history_source:
        session.add(
            ArtistMetricSnapshot(
                artist_id=artist.id,
                source=history_source,
                snapshot_date=utc_now().date() - timedelta(days=30),
                listener_count=100,
                listen_count=200,
                provider_metadata={"fixture": "synthetic history", "synthetic": synthetic_marker},
            )
        )
        session.commit()
    return artist


def test_collection_restart_then_exact_approval_publish_retry_and_undo(workflow_db: Engine) -> None:
    provider = SyntheticProvider()
    with Session(workflow_db) as session:
        artist = seed_artist(session, "artist", "listenbrainz")
        day = collect(session, provider, "synthetic-execution").snapshot_date
        artist_id = artist.id
    with Session(workflow_db) as restarted_worker:
        result = collect(restarted_worker, provider, "synthetic-same-day-retry")
        assert provider.calls == ["synthetic-artist"]
        assert (
            restarted_worker.scalar(
                select(ArtistMetricSnapshot).where(
                    ArtistMetricSnapshot.snapshot_date == day - timedelta(days=1)
                )
            )
            is None
        )
        assert (
            restarted_worker.scalar(
                select(func.count())
                .select_from(ArtistMetricSnapshot)
                .where(ArtistMetricSnapshot.snapshot_date == day)
            )
            == 1
        )
        growth = draft_next(restarted_worker)
        assert growth is not None and growth.workflow == GROWTH and growth.draft is not None
        assert growth.draft["trigger"]["execution"] == "synthetic-execution"
        evidence = growth.draft["results"][0]["evidence"]
        assert evidence["artist_id"] == str(artist_id)
        assert evidence["percentage_change"] == 50
        assert evidence["absolute_change"] == 50
        assert evidence["start"]["actual_date"] == (day - timedelta(days=30)).isoformat()
        assert evidence["start"]["value"] == 100
        assert evidence["end"]["actual_date"] == day.isoformat()
        assert evidence["end"]["value"] == 150
        assert evidence["end"]["snapshot_id"] == result.results[0]["snapshot_id"]
        version = draft_hash(growth.draft)
    with Session(workflow_db) as restarted_worker:
        freshness = draft_next(restarted_worker)
        assert freshness is not None and freshness.workflow == FRESHNESS
        assert freshness.draft is not None and freshness.draft["results"][0]["stale"] is False
        assert draft_next(restarted_worker) is None
    with Session(workflow_db) as publisher, pytest.raises(ValueError, match="Human approval"):
        publish(publisher, day, "publisher")
    with Session(workflow_db) as publisher:
        publisher.add(
            DigestPublication(
                workflow=GROWTH,
                snapshot_date=day,
                draft_hash=version,
                draft={},
                published_by="unapproved test",
            )
        )
        with pytest.raises(IntegrityError):
            publisher.commit()
    with Session(workflow_db) as reviewer:
        with pytest.raises(ValueError, match="current draft hash"):
            approve(reviewer, day, "wrong hash", "reviewer")
        approve(reviewer, day, version, "reviewer")
    with Session(workflow_db) as publisher:
        first = publish(publisher, day, "publisher").published_at
        assert digest_history(publisher)[0]["draft_hash"] == version
    with Session(workflow_db) as restarted_publisher:
        assert publish(restarted_publisher, day, "publisher").published_at == first
        assert restarted_publisher.scalar(select(func.count()).select_from(DigestPublication)) == 1
        undone = undo(restarted_publisher, day, "publisher")
        assert undone.undone_at is not None
        assert digest_history(restarted_publisher) == []
        assert undone.draft_hash == version
        assert publish(restarted_publisher, day, "publisher").undone_at == undone.undone_at


@pytest.mark.parametrize(
    ("history_source", "synthetic_marker"), [(None, False), ("demo", True), ("listenbrainz", True)]
)
def test_histories_without_eligible_evidence(
    workflow_db: Engine, history_source: str | None, synthetic_marker: bool
) -> None:
    with Session(workflow_db) as session:
        seed_artist(session, "artist", history_source, synthetic_marker=synthetic_marker)
        collect(session, SyntheticProvider(), "synthetic-execution")
        run = draft_next(session)
        assert run and run.draft
        result = run.draft["results"][0]
        assert result["evidence"]["status"] == "insufficient_data"
        assert result["evidence"]["start"]["snapshot_id"] is None
        assert result["evidence"]["percentage_change"] is None


def test_partial_failure_then_same_day_retry(workflow_db: Engine) -> None:
    with Session(workflow_db) as session:
        seed_artist(session, "good")
        seed_artist(session, "bad")
        failed = collect(session, SyntheticProvider(fail=True), "synthetic-partial")
        day = failed.snapshot_date
        assert failed.failed == 1
        status = collection_status(session)
        assert status["last_successful_collection"] is None
        by_name = {row["artist_name"]: row for row in status["artists"]}
        assert by_name["Synthetic bad"]["stale"] is True
        assert by_name["Synthetic bad"]["last_run_error"] == "Synthetic provider outage"
        assert by_name["Synthetic good"]["stale"] is False
        assert session.get(WorkflowRun, (GROWTH, day)) is None
    with Session(workflow_db) as session:
        provider = SyntheticProvider()
        recovered = collect(session, provider, "synthetic-retry")
        assert recovered.failed == 0
        assert collection_status(session)["last_successful_collection"] is not None
        assert provider.calls == ["synthetic-bad"]
        assert session.get(WorkflowRun, (GROWTH, day)) is not None
        freshness = session.get_one(WorkflowRun, (FRESHNESS, day))
        assert freshness.trigger_input["execution"] == "synthetic-partial"
        assert any("error" in result for result in freshness.trigger_input["results"])


def test_publication_rejects_a_changed_draft(workflow_db: Engine) -> None:
    with Session(workflow_db) as session:
        seed_artist(session, "artist")
        run = collect(session, SyntheticProvider(), "synthetic-execution")
        draft = draft_next(session)
        assert draft and draft.draft
        approve(session, run.snapshot_date, draft_hash(draft.draft), "reviewer")
        draft.draft = {**draft.draft, "results": []}
        session.commit()
        with pytest.raises(ValueError, match="differs from the approved version"):
            publish(session, run.snapshot_date, "publisher")


def test_postgres_roles_keep_approval_and_publication_separate(workflow_db: Engine) -> None:
    if workflow_db.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL role enforcement")

    token = uuid.uuid4().hex[:10]
    role_names = {
        f"signal_{role}": f"test_{role}_{token}"
        for role in ("collector", "drafter", "reviewer", "publisher", "api")
    }
    grants_file = (
        Path(__file__).resolve().parents[2] / "infrastructure/cloud-run/workflow-grants.sql"
    )
    with workflow_db.connect() as connection:
        grants = grants_file.read_text().replace(
            "SCHEMA public", f"SCHEMA {connection.scalar(text('SELECT current_schema()'))}"
        )
        for original, temporary in role_names.items():
            connection.exec_driver_sql(f"CREATE ROLE {temporary}")
            grants = grants.replace(original, temporary)
        for statement in grants.split(";"):
            if statement.strip():
                connection.exec_driver_sql(statement)
        connection.commit()

        try:
            with Session(workflow_db) as session:
                seed_artist(session, "roles")
            with connection.begin(), Session(bind=connection) as session:
                collector = role_names["signal_collector"]
                connection.exec_driver_sql(f"SET LOCAL ROLE {collector}")
                collection = collect(session, SyntheticProvider(), "synthetic-restricted-collector")
                assert collection.failed == 0

            drafter = role_names["signal_drafter"]
            reviewer = role_names["signal_reviewer"]
            publisher = role_names["signal_publisher"]
            for role, forbidden in (
                (drafter, "DELETE FROM digest_publications"),
                (drafter, "INSERT INTO digest_approvals DEFAULT VALUES"),
                (reviewer, "INSERT INTO digest_publications DEFAULT VALUES"),
                (publisher, "UPDATE workflow_runs SET draft = NULL"),
            ):
                with pytest.raises(ProgrammingError, match="permission denied"), connection.begin():
                    connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
                    connection.exec_driver_sql(forbidden)
        finally:
            for role in role_names.values():
                connection.exec_driver_sql(f"DROP OWNED BY {role}")
                connection.exec_driver_sql(f"DROP ROLE {role}")
            connection.commit()


def test_review_api_requires_auth_and_approves_exact_draft(
    workflow_db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(workflow_db, expire_on_commit=False) as session:
        seed_artist(session, "review")
        collection = collect(session, SyntheticProvider(), "synthetic-review")
        run = draft_next(session)
        assert run is not None
        approval_path = f"/review/digests/{collection.snapshot_date}/approval"

        def override_session() -> Iterator[Session]:
            yield session

        def settings() -> Settings:
            return Settings(
                digest_review_token=SecretStr("review-test-token"),
                digest_review_database_url=SecretStr("sqlite://"),
            )

        app.dependency_overrides[get_session] = override_session
        app.dependency_overrides[get_settings] = settings
        monkeypatch.setattr(
            review_api, "reviewer_session_factory", lambda _: lambda: Session(workflow_db)
        )
        monkeypatch.setattr(review_api, "database_actor", lambda _: "test-reviewer")
        headers = {"Authorization": "Bearer review-test-token"}
        try:
            with TestClient(app) as client:
                assert client.get("/review/digests").status_code == 401
                assert client.post(approval_path, json={"draft_hash": "0" * 64}).status_code == 401
                draft = client.get("/review/digests", headers=headers)
                assert draft.status_code == 200
                assert draft.headers["Cache-Control"] == "no-store"
                body = draft.json()
                assert body["status"] == "draft"
                assert body["draft"]["results"][0]["evidence"]["status"] == "insufficient_data"
                stale = client.post(approval_path, json={"draft_hash": "0" * 64}, headers=headers)
                assert stale.status_code == 409
                approved = client.post(
                    approval_path, json={"draft_hash": body["draft_hash"]}, headers=headers
                )
                assert approved.status_code == 200
                assert approved.json()["approved_by"] == "test-reviewer"
                assert client.get("/review/digests", headers=headers).json()["status"] == "approved"
                with Session(workflow_db) as publisher:
                    publish(publisher, collection.snapshot_date, "test-publisher")
                session.expire_all()
                published = client.get("/review/digests", headers=headers)
                assert published.json()["status"] == "published"
                with Session(workflow_db) as publisher:
                    undo(publisher, collection.snapshot_date, "test-publisher")
                session.expire_all()
                assert client.get("/review/digests", headers=headers).json()["status"] == "undone"
        finally:
            app.dependency_overrides.clear()


def test_interrupted_draft_write_can_be_retried(
    workflow_db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(workflow_db) as collector:
        seed_artist(collector, "interrupted")
        day = collect(collector, SyntheticProvider(), "synthetic-interruption").snapshot_date

    # Lose the worker after sending the draft to the database, before committing it.
    def interrupt_commit(worker: Session) -> None:
        if any(isinstance(run, WorkflowRun) and run.draft for run in worker.dirty):
            worker.flush()
            raise ConnectionAbortedError("Simulated worker interruption")

    now = utc_now()
    monkeypatch.setattr(workflows, "utc_now", lambda: now)
    with Session(workflow_db) as worker:
        event.listen(worker, "before_commit", interrupt_commit)
        with pytest.raises(ConnectionAbortedError, match="Simulated worker interruption"):
            draft_next(worker)

    with Session(workflow_db) as replacement:
        queued = replacement.get_one(WorkflowRun, (GROWTH, day))
        assert queued.draft is None and queued.drafted_at is None
        assert queued.claim_token is not None and queued.attempt_count == 1
        remaining = draft_next(replacement)
        assert remaining is not None and remaining.workflow == FRESHNESS
        assert draft_next(replacement) is None

        now += workflows.CLAIM_DURATION
        assert draft_next(replacement) is None
        assert queued.failure_count == 1 and queued.last_error == "WorkerClaimExpired"

        now += workflows.RETRY_DELAYS[0]
        recovered = draft_next(replacement)
        assert recovered is queued and recovered.draft is not None
        assert recovered.draft["trigger"]["execution"] == "synthetic-interruption"
        assert recovered.attempt_count == 2
        expired, completed = recovered.attempts
        assert expired["execution_ms"] is None and expired["next_retry_at"]
        assert completed["queue_wait_ms"] == 0 and completed["execution_ms"] >= 0
        assert draft_next(replacement) is None


def test_postgres_recovery_fences_stale_worker_and_publishes_once(
    workflow_db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    if workflow_db.dialect.name != "postgresql":
        pytest.skip("Requires PostgreSQL row locking")
    with Session(workflow_db) as collector:
        seed_artist(collector, "contention", history_source="listenbrainz")
        day = collect(collector, SyntheticProvider(), "synthetic-portfolio-recovery").snapshot_date

    with Session(workflow_db) as locked, Session(workflow_db) as worker:
        locked.scalar(select(WorkflowRun).where(WorkflowRun.workflow == GROWTH).with_for_update())
        skipped = workflows.claim_next(worker)
        assert skipped is not None and skipped.workflow == FRESHNESS
        workflows.finish_attempt(worker, skipped, time.monotonic(), draft={"finished": True})

    with Session(workflow_db) as worker, Session(workflow_db) as replacement:
        now = utc_now()
        monkeypatch.setattr(workflows, "utc_now", lambda: now)

        def replace_during_model(rows, *, model, api_key):
            nonlocal now
            assert not worker.in_transaction()
            assert workflows.claim_next(replacement) is None
            active = replacement.get_one(WorkflowRun, (GROWTH, day))
            assert active.claim_token is not None
            original_claim = workflows.DraftClaim(
                active.workflow, active.snapshot_date, active.trigger_input, active.claim_token
            )
            now += workflows.CLAIM_DURATION
            assert workflows.finish_attempt(
                replacement, original_claim, time.monotonic(), draft={"stale": True}
            ) is None
            assert draft_next(replacement) is None

            now += workflows.RETRY_DELAYS[0]
            recovered = draft_next(replacement)
            assert recovered is not None and recovered.workflow == GROWTH
            assert recovered.draft and recovered.draft["trigger"]["execution"] == (
                "synthetic-portfolio-recovery"
            )
            return {"highlight": 0, "stale": True}

        monkeypatch.setattr(workflows, "choose_highlight", replace_during_model)
        assert draft_next(worker, api_key="unused") is None
        run = replacement.get_one(WorkflowRun, (GROWTH, day))
        assert run.draft and "stale" not in run.draft
        assert run.draft["results"][0]["evidence"]["percentage_change"] == 50
        assert run.attempt_count == 2 and run.failure_count == 1
        assert [attempt["error"] for attempt in run.attempts] == ["WorkerClaimExpired", None]
        assert run.claim_token is None and run.next_retry_at is None
        assert replacement.scalar(
            select(func.count()).select_from(WorkflowRun).where(WorkflowRun.workflow == GROWTH)
        ) == 1
        draft_version = draft_hash(run.draft)
        assert draft_next(worker) is None

    with Session(workflow_db) as publisher, pytest.raises(ValueError, match="Human approval"):
        publish(publisher, day, "synthetic-publisher")
    with Session(workflow_db) as reviewer:
        approve(reviewer, day, draft_version, "synthetic-reviewer")
    with Session(workflow_db) as publisher:
        publication = publish(publisher, day, "synthetic-publisher")
        assert publication.draft_hash == draft_version
        published_at = publication.published_at
    with Session(workflow_db) as replay:
        assert publish(replay, day, "synthetic-publisher").published_at == published_at
        assert replay.scalar(select(func.count()).select_from(DigestPublication)) == 1
        undo(replay, day, "synthetic-publisher")
        assert digest_history(replay) == []
        assert publish(replay, day, "synthetic-publisher").undone_at is not None

    print("Synthetic recovery: expired claim -> rejected stale writes -> recovered draft")
    print("Synthetic result: 2 attempts, 1 growth draft, 1 approved publication, undo verified")


def test_failed_draft_is_visible_across_worker_restarts(workflow_db, monkeypatch):
    from dataclasses import replace

    with Session(workflow_db) as session:
        seed_artist(session, "retry")
        day = collect(session, SyntheticProvider(), "synthetic-retry").snapshot_date

    def broken_tool(session, run):
        raise ValueError("sensitive input")

    monkeypatch.setitem(
        workflows.WORKFLOWS, GROWTH, replace(workflows.WORKFLOWS[GROWTH], tool=broken_tool)
    )
    now = utc_now()
    for attempt, delay in enumerate([1, 5, None], start=1):
        monkeypatch.setattr(workflows, "utc_now", lambda now=now: now)
        with Session(workflow_db) as worker, pytest.raises(workflows.DraftAttemptFailed):
            draft_next(worker)
        with Session(workflow_db) as operator:
            [failure] = collection_status(operator)["workflow_failures"]
            assert failure["workflow"] == GROWTH and failure["snapshot_date"] == day
            assert failure["failure_count"] == attempt
            assert failure["last_error"] == "ValueError"
            run = operator.get_one(WorkflowRun, (GROWTH, day))
            assert run.attempt_count == attempt
            assert run.attempts[-1]["number"] == attempt
            assert run.attempts[-1]["execution_ms"] >= 0
            retry = failure["next_retry_at"]
            if delay:
                assert retry - failure["last_failed_at"] == timedelta(minutes=delay)
            else:
                assert retry is None
            if attempt == 1:
                assert draft_next(operator).workflow == FRESHNESS
            assert draft_next(operator) is None
        now += timedelta(days=1)
    with Session(workflow_db) as worker:
        assert draft_next(worker) is None


def test_public_dashboard_shows_only_real_observations_and_published_digests(workflow_db) -> None:
    from signal_app.public_dashboard import render_dashboard

    with Session(workflow_db) as session:
        seed_artist(session, "<fixture>", "listenbrainz", synthetic_marker=True)
        seed_artist(session, "history", "listenbrainz")
        day = collect(session, SyntheticProvider(), "private-execution-token").snapshot_date
        run = draft_next(session)
        assert run is not None and run.draft
        page = render_dashboard(session)
        assert "&lt;fixture&gt;" in page and "<fixture>" not in page
        assert "+50.00%" in page and "Insufficient history" in page
        assert "private-execution-token" not in page and "<details>" not in page
        approve(session, day, draft_hash(run.draft), "reviewer")
        publish(session, day, "publisher")
        assert "<details>" in render_dashboard(session)
        undo(session, day, "publisher")
        assert "<details>" not in render_dashboard(session)
