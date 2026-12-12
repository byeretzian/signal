from __future__ import annotations

import hashlib
import json
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from openai import OpenAIError
from pydantic import BaseModel
from sqlalchemy import func, insert, select
from sqlalchemy.orm import Session

from signal_app.agent import format_growth_answer
from signal_app.analytics import calculate_growth
from signal_app.models import ArtistMetricSnapshot, CollectionRun, WorkflowRun, utc_now

GROWTH = "artist-growth"
FRESHNESS = "watchlist-freshness"


@dataclass(frozen=True)
class DraftClaim:
    workflow: str
    snapshot_date: date
    trigger_input: dict[str, Any]
    token: uuid.UUID


@dataclass(frozen=True)
class Workflow:
    owner: str
    trigger: str
    allowed_tools: tuple[str, ...]
    requires_approval: bool
    evaluation_suite: str
    prompt_version: str
    tool: Callable[[Session, DraftClaim], list[dict[str, Any]]]


def growth_tool(session: Session, run: DraftClaim) -> list[dict[str, Any]]:
    rows = []
    for artist in run.trigger_input["results"]:
        growth = calculate_growth(
            session,
            artist_id=uuid.UUID(artist["artist_id"]),
            start_date=run.snapshot_date - timedelta(days=30),
            end_date=run.snapshot_date,
            source="listenbrainz",
            tolerance_days=0,
        )
        rows.append(
            {
                "artist_name": artist["artist_name"],
                "answer": format_growth_answer(artist["artist_name"], growth),
                "evidence": growth.model_dump(mode="json"),
            }
        )
    return rows


def freshness_tool(session: Session, run: DraftClaim) -> list[dict[str, Any]]:
    rows = []
    for artist in run.trigger_input["results"]:
        last_day = session.scalar(
            select(func.max(ArtistMetricSnapshot.snapshot_date)).where(
                ArtistMetricSnapshot.artist_id == uuid.UUID(artist["artist_id"]),
                ArtistMetricSnapshot.source == "listenbrainz",
                ArtistMetricSnapshot.provider_metadata["synthetic"].as_boolean().is_not(True),
                ArtistMetricSnapshot.snapshot_date
                < run.snapshot_date + timedelta(days=int("snapshot_id" in artist)),
            )
        )
        rows.append(
            {
                **artist,
                "last_snapshot_date": last_day.isoformat() if last_day else None,
                "stale": last_day != run.snapshot_date,
            }
        )
    return rows


WORKFLOWS = {
    GROWTH: Workflow(
        "Signal",
        "collection_completed",
        ("calculate_growth",),
        True,
        "tests/integration/test_workflows.py",
        "growth-template-v1",
        growth_tool,
    ),
    FRESHNESS: Workflow(
        "Signal",
        "collection_completed",
        ("read_watchlist_freshness",),
        False,
        "tests/integration/test_workflows.py",
        "freshness-template-v1",
        freshness_tool,
    ),
}


def queue_workflows(session: Session, collection: CollectionRun) -> None:
    for name, workflow in WORKFLOWS.items():
        if workflow.trigger != "collection_completed":
            continue
        if workflow.requires_approval and collection.failed:
            continue
        key = (name, collection.snapshot_date)
        if session.get(WorkflowRun, key) is None:
            # The collector can populate queue inputs. Draft columns belong to the drafter.
            session.execute(
                insert(WorkflowRun).values(
                    workflow=name,
                    snapshot_date=collection.snapshot_date,
                    trigger_input={"execution": collection.trigger, "results": collection.results},
                )
            )


class HighlightChoice(BaseModel):
    artist_index: int | None


def choose_highlight(rows: list[dict[str, Any]], *, model: str, api_key: str) -> dict[str, Any]:
    from langchain_openai import ChatOpenAI

    candidates = {
        index: row["evidence"]["percentage_change"]
        for index, row in enumerate(rows)
        if row["evidence"]["percentage_change"] is not None
    }
    if not candidates:
        return {"highlight": None, "model": None, "model_spend": 0}
    planner = ChatOpenAI(
        model=model, api_key=api_key, temperature=0, timeout=30, max_retries=0
    ).with_structured_output(HighlightChoice, include_raw=True)
    response = planner.invoke(
        "Choose the index of a noteworthy artist from these verified 30-day listener "
        "percentage changes, or return null. Return only the structured choice.\n"
        + json.dumps(candidates)
    )
    parsed = HighlightChoice.model_validate(response["parsed"])
    if parsed.artist_index is not None and parsed.artist_index not in candidates:
        raise ValueError("Model selected an artist without eligible growth evidence")
    message = response["raw"]
    return {
        "highlight": parsed.artist_index,
        "model": message.response_metadata.get("model_name", model),
        "model_usage": message.usage_metadata,
        "model_spend": None,
        "prompt_version": "growth-highlight-v1",
    }


RETRY_DELAYS = (timedelta(minutes=1), timedelta(minutes=5))
CLAIM_DURATION = timedelta(minutes=2)


class DraftAttemptFailed(Exception):
    pass


def _as_utc(value: datetime) -> datetime:
    # SQLite returns naive timestamps even for columns declared with a timezone.
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def record_attempt(
    run: WorkflowRun,
    *,
    ended_at: datetime,
    execution_ms: int | None,
    error: str | None,
) -> None:
    run.claim_token = None
    run.claim_expires_at = None
    run.next_retry_at = None
    if error is not None:
        run.failure_count += 1
        run.last_error = error
        run.last_failed_at = ended_at
        if run.failure_count <= len(RETRY_DELAYS):
            run.next_retry_at = ended_at + RETRY_DELAYS[run.failure_count - 1]
    run.attempts = [
        *run.attempts[:-1],
        {
            **run.attempts[-1],
            "ended_at": ended_at.isoformat(),
            "execution_ms": execution_ms,
            "error": error,
            "next_retry_at": run.next_retry_at.isoformat() if run.next_retry_at else None,
        },
    ]


def claim_next(session: Session) -> DraftClaim | None:
    while True:
        now = utc_now()
        run = session.scalar(
            select(WorkflowRun)
            .where(
                WorkflowRun.draft.is_(None),
                (WorkflowRun.claim_expires_at <= now)
                | (
                    WorkflowRun.claim_token.is_(None)
                    & ((WorkflowRun.failure_count == 0) | (WorkflowRun.next_retry_at <= now))
                ),
            )
            .order_by(WorkflowRun.snapshot_date, WorkflowRun.workflow)
            .limit(1)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        if run is None:
            session.commit()
            return None
        if run.claim_expires_at is not None:
            record_attempt(
                run,
                ended_at=_as_utc(run.claim_expires_at),
                execution_ms=None,
                error="WorkerClaimExpired",
            )
            session.commit()
            continue

        token = uuid.uuid4()
        ready_at = _as_utc(run.next_retry_at or run.queued_at)
        run.attempt_count += 1
        run.attempts = [
            *run.attempts,
            {
                "number": run.attempt_count,
                "started_at": now.isoformat(),
                "queue_wait_ms": max(0, round((now - ready_at).total_seconds() * 1000)),
            },
        ]
        run.claim_token = token
        run.claim_expires_at = now + CLAIM_DURATION
        claim = DraftClaim(run.workflow, run.snapshot_date, run.trigger_input, token)
        session.commit()
        return claim


def finish_attempt(
    session: Session,
    claim: DraftClaim,
    started: float,
    *,
    draft: dict[str, Any] | None = None,
    error: str | None = None,
) -> WorkflowRun | None:
    elapsed_ms = round((time.monotonic() - started) * 1000)
    run = session.scalar(
        select(WorkflowRun)
        .where(
            WorkflowRun.workflow == claim.workflow,
            WorkflowRun.snapshot_date == claim.snapshot_date,
            WorkflowRun.claim_token == claim.token,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    now = utc_now()
    if run is None or run.claim_expires_at is None or _as_utc(run.claim_expires_at) <= now:
        session.commit()
        return None

    record_attempt(run, ended_at=now, execution_ms=elapsed_ms, error=error)
    if draft is not None:
        run.draft = draft
        run.drafted_at = now
    session.commit()
    return run


def draft_next(
    session: Session, *, model: str = "", api_key: str | None = None
) -> WorkflowRun | None:
    while (claim := claim_next(session)) is not None:
        started = time.monotonic()
        try:
            draft = build_draft(session, claim, model=model, api_key=api_key)
        except Exception as exc:
            session.rollback()
            run = finish_attempt(session, claim, started, error=type(exc).__name__[:128])
            if run is not None:
                retry = (
                    f"retry eligible at {run.next_retry_at}"
                    if run.next_retry_at else "terminal failure"
                )
                raise DraftAttemptFailed(
                    f"{run.workflow} {run.snapshot_date} attempt {run.attempt_count}: "
                    f"{run.last_error}; {retry}"
                ) from exc
        else:
            run = finish_attempt(session, claim, started, draft=draft)
            if run is not None:
                return run
    return None


def build_draft(
    session: Session, run: DraftClaim, *, model: str, api_key: str | None
) -> dict[str, Any]:
    config = WORKFLOWS[run.workflow]
    started = time.monotonic()
    rows = config.tool(session, run)
    tool_ms = round((time.monotonic() - started) * 1000, 2)
    session.commit()
    plan: dict[str, Any] = {}
    if run.workflow == GROWTH and api_key:
        model_started = time.monotonic()
        try:
            plan = choose_highlight(rows, model=model, api_key=api_key)
        except (OpenAIError, ValueError) as exc:
            plan = {
                "highlight": None,
                "model": model,
                "model_spend": None,
                "prompt_version": "growth-highlight-v1",
                "model_error": type(exc).__name__,
            }
        plan["model_duration_ms"] = round((time.monotonic() - model_started) * 1000, 2)
    return {
        "workflow": run.workflow,
        "snapshot_date": run.snapshot_date.isoformat(),
        "trigger": {"event": config.trigger, "execution": run.trigger_input["execution"]},
        "owner": config.owner,
        "model": None,
        "model_spend": 0,
        "prompt_version": config.prompt_version,
        "tools": [
            {
                "name": config.allowed_tools[0],
                "arguments": {
                    "snapshot_date": run.snapshot_date.isoformat(),
                    **(
                        {
                            "start_date": (run.snapshot_date - timedelta(days=30)).isoformat(),
                            "source": "listenbrainz",
                            "metric": "listener_count",
                            "tolerance_days": 0,
                        }
                        if run.workflow == GROWTH
                        else {}
                    ),
                },
                "duration_ms": tool_ms,
                "success": True,
            }
        ],
        "results": rows,
        **plan,
    }


def draft_hash(draft: dict[str, Any]) -> str:
    data = json.dumps(draft, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def main() -> None:
    from signal_app.config import get_settings
    from signal_app.db import SessionLocal

    settings = get_settings()
    with SessionLocal() as session:
        failed = False
        while True:
            try:
                run = draft_next(
                    session, model=settings.openai_model, api_key=settings.openai_api_key
                )
            except DraftAttemptFailed as exc:
                print(exc, file=sys.stderr)
                failed = True
                continue
            if run is None:
                break
            print(json.dumps(run.draft))
        if failed:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
