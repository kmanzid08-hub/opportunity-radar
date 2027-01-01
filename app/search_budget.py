"""Reserve search requests across workers before sending them. No secrets or queries stored."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from email.utils import parsedate_to_datetime
from sqlalchemy import select, text, delete
from app.models import AutomationJobState as State
from app.database import SessionLocal


class SearchPaused(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc)


def next_month(at):
    return (at.replace(day=28) + timedelta(days=4)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0)


def cooldown(status, retry, at):
    seconds = {403: 86400, 404: 604800, 410: 604800, 429: 3600}.get(status, 900)
    until = at + timedelta(seconds=seconds)
    if retry:
        try:
            when = at + timedelta(seconds=int(retry))
        except (ValueError, OverflowError):
            try:
                when = parsedate_to_datetime(retry)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                return until
        return max(until, when)
    return until


def key_for(value):
    return "radar:block:" + sha256(value.encode()).hexdigest()[:40]


def lock(db):
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(482031726)"))


def block(value, until):
    with SessionLocal() as db:
        lock(db)
        key = key_for(value)
        row = db.get(State, key)
        if row is None:
            db.add(State(job_name=key, last_success_at=until))
        elif row.last_success_at is None or row.last_success_at.replace(tzinfo=timezone.utc) < until:
            row.last_success_at = until
        db.commit()


def blocked_keys():
    with SessionLocal() as db:
        return set(db.scalars(select(State.job_name).where(
            State.job_name.like("radar:block:%"), State.last_success_at > now())))


def allowance(channel, at):
    """Release the existing daily limits gradually across eight UTC slots."""
    limit = {"direct": 8, "publisher": 18}[channel]
    return limit * (at.astimezone(timezone.utc).hour // 3 + 1) // 8


def reserve(channel):
    # 26 requests/day across both workflows, at most 806 in a 31-day month.
    at = now()
    prefix = f"radar:search:{at.date()}:{channel}:"
    with SessionLocal() as db:
        lock(db)
        row = db.get(State, key_for("brave"))
        if row and row.last_success_at and row.last_success_at.replace(tzinfo=timezone.utc) > at:
            raise SearchPaused("provider cooldown active")
        spent = len(list(db.scalars(select(State.job_name).where(State.job_name.like(prefix + "%")))))
        if spent >= allowance(channel, at):
            raise SearchPaused(f"{channel} three-hour allocation reached; remaining daily quota reserved for later slots")
        db.execute(delete(State).where(
            (State.job_name.like("radar:search:%") | State.job_name.like("radar:block:%")),
            State.last_success_at < at - timedelta(days=2)))
        db.add(State(job_name=prefix + str(spent), last_success_at=at))
        db.commit()
