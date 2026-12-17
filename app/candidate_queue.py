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


class ScanCheckpoint(Base):
    __tablename__ = "public_scan_checkpoints"
    name: Mapped[str] = mapped_column(String(100), primary_key=True)
    completed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


def job_board_due(stamp=None):
    """Catch up on the first suitable daily scan, not a fragile hour window."""
    from zoneinfo import ZoneInfo
    stamp = stamp or now()
    local = stamp.astimezone(ZoneInfo("Africa/Kigali"))
    with SessionLocal() as db:
        row = db.get(ScanCheckpoint, "job-in-rwanda")
        if row is None:
            return True
        last = row.completed_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last.astimezone(ZoneInfo("Africa/Kigali")).date() == local.date():
        return False
    return local.hour >= 6 or stamp - last >= timedelta(hours=24)


def complete_job_board(stamp=None):
    with SessionLocal() as db:
        row = db.get(ScanCheckpoint, "job-in-rwanda")
        if row is None:
            db.add(ScanCheckpoint(name="job-in-rwanda", completed_at=stamp or now()))
        else:
            row.completed_at = stamp or now()
        db.commit()


def record_checkpoint(name, stamp=None):
    """Idempotent public scan bookkeeping; never write an opportunity decision."""
    stamp = stamp or now()
    with SessionLocal() as db:
        row = db.get(ScanCheckpoint, name)
        if row is None:
            db.add(ScanCheckpoint(name=name, completed_at=stamp))
        else:
            row.completed_at = stamp
        db.commit()


def now():
    return datetime.now(timezone.utc)


def ensure_queue():
    CandidateQueue.__table__.create(bind=engine, checkfirst=True)
    ScanCheckpoint.__table__.create(bind=engine, checkfirst=True)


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


def priority_for(raw, profiles=(), today=None):
    """Ordering only: never assert eligibility or discard a candidate."""
    title = raw.title.casefold()
    today = today or now().date()
    score = 0
    procurement = bool(re.search(r"\b(tender|rfp|eoi|request for proposals?|expression of interest|consultanc(?:y|ies)|procurement|appel d.offres|consultation)\b", title))
    services = bool(re.search(r"\b(audit|accounting|taxation|tax|financial|advisory|strategy|feasibility|evaluation|consultancy|consulting|assessment|training|research)\b", title))
    vacancy = bool(re.search(r"\b(officer|manager|assistant|driver|vacancy|recruitment|internship|clerk|receptionist)\b", title))
    if procurement:
        score += 35
    if services:
        score += 25
    if procurement and services:
        score += 20
    if vacancy and not procurement:
        score -= 20
    if raw.deadline:
        remaining = (raw.deadline - today).days
        if remaining < 0:
            score -= 100  # still retained; a crawler date can be wrong
        elif remaining <= 7:
            score += 15
        elif remaining <= 30:
            score += 8
    # Each company can contribute at most 15 points, total capped at 20.
    profile_bonus = 0
    for profile in profiles:
        data = profile.profile
        terms = (data.get("services") or []) + (data.get("capabilities") or [])
        profile_bonus += min(15, 3 * sum(
            1 for term in terms if isinstance(term, str)
            and len(term.strip()) >= 4 and term.casefold().strip() in title
        ))
    return max(-100, min(100, score + min(20, profile_bonus)))


def reprioritize_pending(profiles=()):
    """Refresh old queued priorities, including deadline urgency, without touching leases."""
    stamp = now()
    changed = 0
    with SessionLocal() as db:
        # Bound work per invocation; prioritize the oldest pending entries first.
        rows = list(db.scalars(select(CandidateQueue).where(
            CandidateQueue.state == "PENDING"
        ).order_by(CandidateQueue.created_at.asc()).limit(2000).with_for_update(skip_locked=True)))
        for row in rows:
            priority = priority_for(unpack(row.payload), profiles, today=stamp.date())
            if priority != row.priority:
                row.priority = priority
                changed += 1
        db.commit()
    return changed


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


def claim(*, oldest_first=False):
    stamp = now()
    with SessionLocal() as db:
        ready = or_(
            and_(CandidateQueue.state == "PENDING", CandidateQueue.next_attempt_at <= stamp),
            and_(CandidateQueue.state == "RUNNING", CandidateQueue.lease_until <= stamp),
        )
        # Select urgent relevant notices first. The worker periodically reserves
        # a FIFO slot to prevent indefinite starvation of lower priorities.
        ordering = (CandidateQueue.created_at.asc(), CandidateQueue.key.asc()) if oldest_first else (
            CandidateQueue.priority.desc(), CandidateQueue.created_at.asc(), CandidateQueue.key.asc()
        )
        row = db.scalar(select(CandidateQueue).where(ready).order_by(
            *ordering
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


def finish(key, token, *, error=None, attempts=1, screened=False, progress=False):
    stamp = now()
    values = dict(lease_token=None, lease_until=None, last_error=error)
    if error:
        # Preserve all failures indefinitely; repeated failures become less frequent.
        from app.intelligence.retry_policy import retry_minutes
        values.update(state="PENDING", next_attempt_at=stamp + timedelta(minutes=retry_minutes(error, attempts, progress=progress)))
    else:
        values.update(state="SCREENED" if screened else "DONE", completed_at=stamp)
    with SessionLocal() as db:
        result = db.execute(update(CandidateQueue).where(
            CandidateQueue.key == key, CandidateQueue.lease_token == token,
            CandidateQueue.state == "RUNNING",
        ).values(**values))
        if result.rowcount != 1:
            raise RuntimeError("Candidate lease lost")
        db.commit()


def pending_diagnostics(stamp=None):
    """Only aggregated public queue state; no raw descriptions or URLs."""
    stamp = stamp or now()
    with SessionLocal() as db:
        rows = db.execute(select(CandidateQueue.last_error, func.count(),
            func.min(CandidateQueue.next_attempt_at)).where(
                CandidateQueue.state == "PENDING").group_by(CandidateQueue.last_error)).all()
        ready = db.scalar(select(func.count()).select_from(CandidateQueue).where(
            CandidateQueue.state == "PENDING", CandidateQueue.next_attempt_at <= stamp))
    from app.intelligence.retry_policy import DELAYS
    reasons = {}
    next_due = None
    for reason, count, earliest in rows:
        key = reason if reason in DELAYS else "other_or_new"
        reasons[key] = reasons.get(key, 0) + count
        if earliest is not None:
            if earliest.tzinfo is None:
                earliest = earliest.replace(tzinfo=timezone.utc)
            if next_due is None or earliest < next_due:
                next_due = earliest
    return {"ready": ready or 0, "reasons": reasons,
            "next_due": next_due.isoformat() if next_due else None}


def recover_indexed_deferrals(*, limit=24):
    """Revisit only pending documents affected by each extraction upgrade once."""
    old = _resume_evidence("retry-policy-v3-indexed-evidence", "unsupported_quote", limit)
    if old >= min(24, limit):
        return old
    return old + _resume_evidence("retry-policy-v5-bounded-assembly", "document_oversize", min(24, limit) - old)


def _resume_evidence(marker, reason, limit):
    stamp = now()
    with SessionLocal() as db:
        if db.get(ScanCheckpoint, marker) is not None:
            return 0
        rows = list(db.scalars(select(CandidateQueue).where(
            CandidateQueue.state == "PENDING",
            CandidateQueue.last_error == reason,
            CandidateQueue.next_attempt_at > stamp,
        ).order_by(CandidateQueue.priority.desc(), CandidateQueue.created_at.asc())
        .limit(max(0,min(24,limit))).with_for_update(skip_locked=True)))
        for row in rows:
            row.next_attempt_at = stamp
        db.add(ScanCheckpoint(name=marker, completed_at=stamp))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return 0
        return len(rows)


def recover_legacy_deferrals(*, limit=15):
    """One bounded migration pass for previously untyped failures.

    Do not reset attempts, remove evidence, touch leases, or bypass API budgets.
    Rows with new explicit cooldown categories are left alone.
    """
    stamp = now()
    marker = "retry-policy-v2-legacy-recovery"
    with SessionLocal() as db:
        if db.get(ScanCheckpoint, marker) is not None:
            return 0
        # One primary worker is scheduled at a time. On Postgres the row
        # selection also locks each claimed row against concurrent workers.
        rows = list(db.scalars(select(CandidateQueue).where(
            CandidateQueue.state == "PENDING",
            CandidateQueue.last_error == "classification_unavailable",
            CandidateQueue.next_attempt_at > stamp + timedelta(minutes=15),
        ).order_by(CandidateQueue.priority.desc(), CandidateQueue.created_at.asc())
        .limit(max(0, min(15, limit))).with_for_update(skip_locked=True)))
        for row in rows:
            row.next_attempt_at = stamp
        db.add(ScanCheckpoint(name=marker, completed_at=stamp))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            return 0
        return len(rows)


def counts():
    with SessionLocal() as db:
        return dict(db.execute(select(CandidateQueue.state, func.count()).group_by(CandidateQueue.state)).all())


def limit():
    try:
        return max(1, min(100, int(os.getenv("CANDIDATE_BATCH_LIMIT", "12"))))
    except ValueError:
        return 12
