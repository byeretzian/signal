from __future__ import annotations

import argparse
import json
from datetime import date

from sqlalchemy import text
from sqlalchemy.orm import Session

from signal_app.db import SessionLocal
from signal_app.models import DigestApproval, WorkflowRun
from signal_app.workflows import GROWTH, draft_hash


def database_actor(session: Session) -> str:
    return str(session.execute(text("SELECT current_user")).scalar_one())


def lock_digest(session: Session, day: date) -> None:
    if session.get_bind().dialect.name == "postgresql":
        session.execute(
            text("SELECT pg_advisory_xact_lock(734913, :day)"), {"day": day.toordinal()}
        )


def approve(session: Session, day: date, version: str, actor: str) -> DigestApproval:
    lock_digest(session, day)
    draft = session.get_one(WorkflowRun, (GROWTH, day), populate_existing=True).draft
    if draft is None or draft_hash(draft) != version:
        raise ValueError("Approval must match the current draft hash")
    approval = session.get(DigestApproval, (GROWTH, day))
    if approval is None:
        approval = DigestApproval(
            workflow=GROWTH, snapshot_date=day, draft_hash=version, approved_by=actor
        )
        session.add(approval)
    elif approval.draft_hash != version:
        raise ValueError("A different draft was already approved")
    session.commit()
    return approval


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("date", type=date.fromisoformat)
    parser.add_argument("--approve", metavar="REVIEWED_DRAFT_HASH")
    args = parser.parse_args()
    with SessionLocal() as session:
        if args.approve:
            approval = approve(session, args.date, args.approve, database_actor(session))
            print(f"Approved {approval.draft_hash}")
        else:
            draft = session.get_one(WorkflowRun, (GROWTH, args.date)).draft
            if draft is None:
                raise SystemExit("Draft pending")
            print(json.dumps({"draft_hash": draft_hash(draft), "draft": draft}, indent=2))


if __name__ == "__main__":
    main()
