from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime
from functools import lru_cache
from secrets import compare_digest
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from signal_app.config import Settings, get_settings
from signal_app.db import create_database_engine, get_session
from signal_app.digest_review import approve, database_actor
from signal_app.models import DigestApproval, DigestPublication, WorkflowRun
from signal_app.workflows import GROWTH, draft_hash

router = APIRouter(prefix="/review/digests", tags=["Digest review"])
bearer = HTTPBearer(auto_error=False)


@lru_cache(maxsize=1)
def reviewer_session_factory(url: str) -> sessionmaker[Session]:
    return sessionmaker(bind=create_database_engine(url))


def get_review_session(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> Iterator[Session]:
    token = settings.digest_review_token
    url = settings.digest_review_database_url
    if not token or not token.get_secret_value() or not url:
        raise HTTPException(status_code=404, detail="Digest review is disabled")
    if credentials is None or not compare_digest(
        credentials.credentials.encode(), token.get_secret_value().encode()
    ):
        raise HTTPException(
            status_code=401,
            detail="Reviewer sign-in required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    with reviewer_session_factory(url.get_secret_value())() as session:
        yield session


class ReviewDraft(BaseModel):
    snapshot_date: date
    draft_hash: str
    draft: dict[str, Any]
    status: Literal["draft", "approved", "published", "undone"]
    approved_at: datetime | None = None
    published_at: datetime | None = None
    undone_at: datetime | None = None


class ApproveDraft(BaseModel):
    draft_hash: str = Field(pattern=r"^[a-f0-9]{64}$")


@router.get("", response_model=ReviewDraft)
def read_review_draft(
    response: Response,
    reviewer: Annotated[Session, Depends(get_review_session)],
    public: Annotated[Session, Depends(get_session)],
    snapshot_date: date | None = None,
) -> ReviewDraft:
    query = select(WorkflowRun).where(
        WorkflowRun.workflow == GROWTH, WorkflowRun.draft.is_not(None)
    )
    if snapshot_date is not None:
        query = query.where(WorkflowRun.snapshot_date == snapshot_date)
    run = reviewer.scalar(query.order_by(WorkflowRun.snapshot_date.desc()).limit(1))
    if run is None or run.draft is None:
        raise HTTPException(status_code=404, detail="No completed growth draft found")
    approval = reviewer.get(DigestApproval, (GROWTH, run.snapshot_date))
    publication = public.get(DigestPublication, (GROWTH, run.snapshot_date))
    state: Literal["draft", "approved", "published", "undone"] = "draft"
    if publication is not None:
        state = "undone" if publication.undone_at else "published"
    elif approval is not None:
        state = "approved"
    response.headers["Cache-Control"] = "no-store"
    return ReviewDraft(
        snapshot_date=run.snapshot_date,
        draft_hash=draft_hash(run.draft),
        draft=run.draft,
        status=state,
        approved_at=approval.approved_at if approval else None,
        published_at=publication.published_at if publication else None,
        undone_at=publication.undone_at if publication else None,
    )


@router.post("/{snapshot_date}/approval")
def approve_review_draft(
    snapshot_date: date,
    payload: ApproveDraft,
    reviewer: Annotated[Session, Depends(get_review_session)],
) -> dict[str, str]:
    run = reviewer.get(WorkflowRun, (GROWTH, snapshot_date))
    if run is None or run.draft is None:
        raise HTTPException(status_code=404, detail="No completed growth draft found")
    try:
        approval = approve(reviewer, snapshot_date, payload.draft_hash, database_actor(reviewer))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"draft_hash": approval.draft_hash, "approved_by": approval.approved_by}
