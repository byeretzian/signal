from __future__ import annotations

import argparse
from datetime import date

from sqlalchemy.orm import Session

from signal_app.db import SessionLocal
from signal_app.digest_review import database_actor, lock_digest
from signal_app.models import DigestApproval, DigestPublication, WorkflowRun, utc_now
from signal_app.workflows import GROWTH, WORKFLOWS, draft_hash


def publish(session: Session, day: date, actor: str) -> DigestPublication:
    lock_digest(session, day)
    key = (GROWTH, day)
    existing = session.get(DigestPublication, key)
    if existing is not None:
        session.commit()
        return existing
    approval = session.get(DigestApproval, key)
    if not WORKFLOWS[GROWTH].requires_approval or approval is None:
        raise ValueError("Human approval is required")
    draft = session.get_one(WorkflowRun, key).draft
    if draft is None or draft_hash(draft) != approval.draft_hash:
        raise ValueError("The draft differs from the approved version")
    publication = DigestPublication(
        workflow=GROWTH,
        snapshot_date=day,
        draft_hash=approval.draft_hash,
        draft=draft,
        published_by=actor,
    )
    session.add(publication)
    session.commit()
    return publication


def undo(session: Session, day: date, actor: str) -> DigestPublication:
    lock_digest(session, day)
    publication = session.get_one(DigestPublication, (GROWTH, day))
    if publication.undone_at is None:
        publication.undone_at = utc_now()
        publication.undone_by = actor
    session.commit()
    return publication


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("publish", "undo"))
    parser.add_argument("date", type=date.fromisoformat)
    args = parser.parse_args()
    with SessionLocal() as session:
        action = publish if args.action == "publish" else undo
        result = action(session, args.date, database_actor(session))
        print(f"{'undone' if result.undone_at else 'published'} {result.draft_hash}")


if __name__ == "__main__":
    main()
