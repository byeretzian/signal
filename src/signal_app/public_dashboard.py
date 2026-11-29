"""Build the public, static watchlist from provider observations and published digests."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from signal_app.analytics import calculate_growth
from signal_app.models import (
    Artist,
    ArtistMetricSnapshot,
    ArtistTracking,
    CollectionRun,
    DigestPublication,
    WorkflowRun,
    utc_now,
)

ASSETS = Path(__file__).with_name("public_site")


def render_dashboard(session: Session) -> str:
    artists = session.execute(
        select(Artist.id, Artist.name)
        .join(ArtistTracking)
        .where(ArtistTracking.status == "watched")
        .order_by(Artist.name, Artist.id)
    )
    rows = []
    for artist_id, name in artists:
        latest = session.scalar(
            select(ArtistMetricSnapshot)
            .where(
                ArtistMetricSnapshot.artist_id == artist_id,
                ArtistMetricSnapshot.source == "listenbrainz",
                ArtistMetricSnapshot.provider_metadata["synthetic"].as_boolean().is_not(True),
            )
            .order_by(ArtistMetricSnapshot.snapshot_date.desc())
            .limit(1)
        )
        growth = None
        if latest:
            growth = calculate_growth(
                session,
                artist_id=artist_id,
                source="listenbrainz",
                start_date=latest.snapshot_date - timedelta(days=30),
                end_date=latest.snapshot_date,
                tolerance_days=0,
            )
        rows.append((name, latest, growth))

    published = session.execute(
        select(DigestPublication.snapshot_date, DigestPublication.draft)
        .where(DigestPublication.undone_at.is_(None))
        .order_by(DigestPublication.snapshot_date.desc())
        .limit(30)
    ).all()
    last_success = session.scalar(
        select(func.max(CollectionRun.completed_at)).where(CollectionRun.failed == 0)
    )
    failures = session.execute(
        select(
            WorkflowRun.workflow,
            WorkflowRun.snapshot_date,
            WorkflowRun.failure_count,
            WorkflowRun.last_error,
            WorkflowRun.next_retry_at,
        )
        .where(WorkflowRun.failure_count > 0, WorkflowRun.drafted_at.is_(None))
        .order_by(WorkflowRun.snapshot_date.desc(), WorkflowRun.workflow)
    ).all()
    template = Environment(loader=FileSystemLoader(ASSETS), autoescape=True).get_template(
        "index.html"
    )
    return template.render(
        rows=rows,
        published=published,
        last_success=last_success,
        failures=failures,
        generated=utc_now(),
        css=(ASSETS / "dashboard.css").read_text(),
    )


def main() -> None:
    from signal_app.db import SessionLocal

    output = Path("public-dashboard")
    output.mkdir(exist_ok=True)
    with SessionLocal() as session:
        (output / "index.html").write_text(render_dashboard(session), encoding="utf-8")


if __name__ == "__main__":
    main()
