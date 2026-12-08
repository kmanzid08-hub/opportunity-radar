"""Durable public-notice ingestion queue; no external API calls in transactions."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import logging
import os
import re
import uuid

from sqlalchemy import Integer, String, JSON, DateTime, Text, select, func, update, or_, and_
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.exc import IntegrityError
from app.database import Base, SessionLocal, engine
from app.schemas import RawOpportunity

log = logging.getLogger(__name__)


class CandidateQueue(Base):
    __tablename__ = "public_candidate_queue"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    state: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True, nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[str | None] = mapped_column(String(36))
    last_error: Mapped[str | None] = mapped_column(Text)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def now():
    return datetime.now(timezone.utc)


def ensure_queue():
    CandidateQueue.__table__.create(bind=engine, checkfirst=True)


def pack(raw):
    payload = asdict(raw)
    if raw.deadline is not None:
        payload["deadline"] = raw.deadline.isoformat()
    return payload


def unpack(payload):
    values = dict(payload)
    if values.get("deadline"):
        values["deadline"] = date.fromisoformat(values["deadline"])
    return RawOpportunity(**values)


def key_for(payload):
    # Distinct versions of a URL must be reconsidered; normalize only whitespace.
    # Exclude changing navigation links from identity, but retain them in payload.
    identity = {k: v for k, v in payload.items() if k != "outgoing_links"}
    identity = {k: " ".join(v.split()) if isinstance(v, str) else v for k, v in identity.items()}
    return hashlib.sha256(json.dumps(identity, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def priority_for(raw, profiles=()):
    title = raw.title.casefold()
    score = 0
    if re.search(r"\b(tender|rfp|eoi|consultancy|consultant|procurement|audit|appel d.offres|consultation)\b", title):
        score += 30
    if re.search(r"\b(audit|accounting|taxation|tax|financial|advisory|strategy|feasibility|evaluation|consultancy)\b", title):
        score += 25
    # Profile terms influence order only; never exclude any listing.
    for profile in profiles:
        terms = profile.profile.get("services", []) + profile.profile.get("capabilities", [])
        score += min(15, 3 * sum(1 for t in terms if isinstance(t, str) and len(t.strip()) >= 4 and t.casefold().strip() in title))
    return min(score, 100)


def enqueue(raw, profiles=()):
    payload = pack(raw)
    key = key_for(payload)
    stamp = now()
    with SessionLocal() as db:
        if db.get(CandidateQueue, key) is not None:
            return False
        db.add(CandidateQueue(key=key, payload=payload, state="PENDING",
                              priority=priority_for(raw, profiles), attempts=0,
                              created_at=stamp, next_attempt_at=stamp))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if db.get(CandidateQueue, key) is None:
                raise
            return False
    return True


def claim():
    stamp = now()
    with SessionLocal() as db:
        ready = or_(
            and_(CandidateQueue.state == "PENDING", CandidateQueue.next_attempt_at <= stamp),
            and_(CandidateQueue.state == "RUNNING", CandidateQueue.lease_until <= stamp),
        )
        # Row locks ensure independent runners cannot claim the same row.
        # Age bonus ensures older low-priority notices eventually get processed.
        older = stamp - timedelta(days=2)
        from sqlalchemy import case
        row = db.scalar(select(CandidateQueue).where(ready).order_by(
            case((CandidateQueue.created_at <= older, 1), else_=0).desc(),
            CandidateQueue.priority.desc(), CandidateQueue.created_at.asc(),
        ).limit(1).with_for_update(skip_locked=True))
        if row is None:
            return None
        token = str(uuid.uuid4())
        row.state = "RUNNING"
        row.attempts += 1
        row.lease_token = token
        row.lease_until = stamp + timedelta(minutes=30)
        result = (row.key, token, unpack(row.payload), row.attempts)
        db.commit()
        return result


def finish(key, token, *, error=None, attempts=1):
    stamp = now()
    values = dict(lease_token=None, lease_until=None, last_error=error)
    if error:
        # Preserve all failures indefinitely; repeated failures become less frequent.
        values.update(state="PENDING", next_attempt_at=stamp + timedelta(minutes=min(1440, 15 * 2 ** min(attempts-1, 7))))
    else:
        values.update(state="DONE", completed_at=stamp)
    with SessionLocal() as db:
        result = db.execute(update(CandidateQueue).where(
            CandidateQueue.key == key, CandidateQueue.lease_token == token,
            CandidateQueue.state == "RUNNING",
        ).values(**values))
        if result.rowcount != 1:
            raise RuntimeError("Candidate lease lost")
        db.commit()


def counts():
    with SessionLocal() as db:
        return dict(db.execute(select(CandidateQueue.state, func.count()).group_by(CandidateQueue.state)).all())


def limit():
    try:
        return max(1, min(100, int(os.getenv("CANDIDATE_BATCH_LIMIT", "12"))))
    except ValueError:
        return 12
